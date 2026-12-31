"""Due-item loop, per-item check logic and notification diffing (see PLAN.md "Scheduler")."""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select

from . import images
from .checkers import CheckResult, run_check
from .checkers.retailers.registry import match_retailer, retailer_by_key
from .checkers.util import parse_amount
from .config import get_settings
from .db import SessionLocal
from .models import CheckEvent, Item, Notification, UserSettings, utcnow
from .notifier import send_ntfy

log = logging.getLogger("stockwatcher.scheduler")

TICK_SECONDS = 10
CHECK_TIMEOUT_SECONDS = 120
KEEP_EVENTS_PER_ITEM = 500
# Status-change events (changed=True) are kept longer than routine checks, so the restock
# history (GET /items/{id}/restocks) spans more than the last ~500 checks.
KEEP_CHANGED_EVENTS_PER_ITEM = 200
KEEP_NOTIFICATIONS_PER_USER = 1000
VALID_STATUSES = {"in_stock", "out_of_stock", "unknown", "error"}
MAX_LABELS_IN_MESSAGE = 8
# A check that keeps failing looks exactly like "never in stock" to the user, so say so once
# per run of errors, and stop asking a store that keeps refusing at the full pace.
FAILING_ALERT_AFTER = 12
FAILING_SLOWDOWN_AFTER = 48
FAILING_INTERVAL_SECONDS = 3600

# Per-item mutual exclusion: item_id -> Event that is set when the running check finishes.
_inflight: dict[int, asyncio.Event] = {}
_queued: set[int] = set()  # scheduled by the loop, waiting on the semaphore
_background: set[asyncio.Task] = set()
_loop_task: asyncio.Task | None = None
_stop_event: asyncio.Event | None = None
_semaphore: asyncio.Semaphore | None = None


def spawn(coro) -> asyncio.Task:
    """Run a coroutine in the background, keeping a strong reference until done."""
    task = asyncio.get_running_loop().create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


# --------------------------------------------------------------------- helpers
@dataclass
class _Snapshot:
    kind: str
    url: str
    generic_config: dict | None
    apple_config: dict | None
    retailer_config: dict | None = None


@dataclass
class _NtfyTarget:
    ntfy_server: str
    ntfy_topic: str | None
    ntfy_token: str | None
    ntfy_priority: int


@dataclass
class _Outcome:
    notification_id: int | None = None
    title: str = ""
    message: str = ""
    click_url: str | None = None
    tags: tuple[str, ...] = ()
    target: _NtfyTarget | None = None
    send: bool = False
    fetch_image_url: str | None = None
    actions: tuple[dict, ...] = ()


def _snapshot_of(item: Item) -> _Snapshot:
    return _Snapshot(item.kind, item.url, item.generic_config, item.apple_config, item.retailer_config)


def _load_snapshot(item_id: int) -> _Snapshot | None:
    with SessionLocal() as db:
        item = db.get(Item, item_id)
        if item is None:
            return None
        return _snapshot_of(item)


def _normalize(result: Any) -> CheckResult:
    if not isinstance(result, CheckResult):
        return CheckResult(status="error", status_text="Checker returned no result", error="Checker returned no result")
    if result.status not in VALID_STATUSES:
        result.status = "unknown"
    result.available = list(result.available or [])
    return result


def _summarize(labels: list[str]) -> str:
    shown = labels[:MAX_LABELS_IN_MESSAGE]
    text = "; ".join(shown)
    if len(labels) > len(shown):
        text += f"; +{len(labels) - len(shown)} more"
    return text


def format_limit(value: float) -> str:
    """$50 / $49.99"""
    return f"${value:,.0f}" if float(value).is_integer() else f"${value:,.2f}"


_AMOUNT_RE = re.compile(r"\d(?:[\d.,]*\d)?")


def lowest_amount(text: str | None) -> float | None:
    """Parse a display price; for ranges ("$19.99 - $29.99", "$19 to $29") the lowest amount."""
    if text is None:
        return None
    amounts = [a for a in (parse_amount(tok) for tok in _AMOUNT_RE.findall(str(text))) if a is not None]
    return float(min(amounts)) if amounts else None


def _price_value(result: CheckResult) -> float | None:
    """The price seen by THIS check (never a stored price from an earlier check)."""
    v = (result.detail or {}).get("price_value")
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0:
        return float(v)
    return lowest_amount(result.price)


def _retailer_of(item: Item, detail: dict | None):
    key = (detail or {}).get("retailer") or (item.last_result or {}).get("retailer")
    return (retailer_by_key(str(key)) if key else None) or match_retailer(item.url or "")


def _apply_result(item_id: int, snap: _Snapshot, result: CheckResult, duration_ms: int) -> _Outcome | None:
    """Persist a check result: item state, CheckEvent, Notification. Returns delivery info."""
    with SessionLocal() as db:
        item = db.get(Item, item_id)
        if item is None:  # deleted while the check was running
            return None
        if _snapshot_of(item) != snap:
            # Edited while the check was running: the result is about the old URL / settings.
            # Drop it and leave last_checked_at alone so the edit's recheck still happens.
            return None
        now = utcnow()
        prev_status = item.status
        prev_keys = list(item.available_keys or [])
        outcome = _Outcome()

        item.last_checked_at = now
        new_labels: list[str] = []
        price_unverified = False
        settings = db.execute(select(UserSettings).where(UserSettings.user_id == item.user_id)).scalar_one_or_none()

        if result.status == "unknown":
            # Inconclusive page (e.g. a bot challenge): record it, but keep the previous
            # available_keys so a later in_stock result doesn't re-alert on the same keys.
            item.consecutive_errors = 0
            item.last_error = None
            item.status = "unknown"
            item.status_text = (result.status_text or "Unknown")[:500]
            if result.detail:
                item.last_result = result.detail
        elif result.status == "error":
            # keep available_keys / last_result (no flapping alerts)
            item.consecutive_errors = (item.consecutive_errors or 0) + 1
            item.last_error = (result.error or result.status_text or "Unknown error")[:2000]
            item.status = "error"
            item.status_text = (result.status_text or result.error or "Error")[:500]
        else:
            item.consecutive_errors = 0
            item.last_error = None
            item.status = result.status
            item.status_text = (result.status_text or "")[:500]
            item.last_result = result.detail or {}
            if result.price is not None:
                item.price = result.price[:64]
            if result.status == "in_stock":
                item.last_in_stock_at = now
            keys = []
            seen = set()
            for a in result.available:
                if a.key not in seen:
                    seen.add(a.key)
                    keys.append(a.key)
            # Price limit: above it counts as "not available" for alerting, so dropping under
            # the limit later is a fresh transition that alerts. Only this check's price counts;
            # an unknown price still alerts (flagged as unverified in the message).
            price_value = _price_value(result)
            price_unverified = item.max_price is not None and price_value is None
            if keys and item.max_price is not None and price_value is not None and price_value > item.max_price:
                keys = []
                item.status_text = (f"{item.status_text or 'In stock'} · above your "
                                    f"{format_limit(item.max_price)} limit")[:500]
            # Alert only on the transition from nothing available -> something available.
            # More stores/options opening up while already available is not a new alert.
            if keys and not prev_keys:
                seen_labels: set[str] = set()
                new_labels = [a.label for a in result.available
                              if not (a.label in seen_labels or seen_labels.add(a.label))]
            item.available_keys = keys
            # Auto re-arm: an item muted by an earlier alert is armed again once nothing is
            # available (sold out / above the price limit), so the next restock alerts.
            if (not keys and item.muted_by_alert and settings is not None and settings.auto_rearm):
                item.notify_enabled = True
                item.muted_by_alert = False
            if not item.image_path and result.image_url and images.should_auto_fetch(item.id):
                outcome.fetch_image_url = result.image_url

        changed = item.status != prev_status or bool(new_labels)
        if item.status != prev_status or new_labels:
            item.last_change_at = now

        db.add(
            CheckEvent(
                item_id=item.id,
                checked_at=now,
                status=item.status,
                status_text=item.status_text or "",
                error=result.error if result.status == "error" else None,
                duration_ms=duration_ms,
                changed=changed,
            )
        )
        db.flush()
        # prune history to the newest KEEP_EVENTS_PER_ITEM events, but keep the newest
        # KEEP_CHANGED_EVENTS_PER_ITEM status changes beyond that (restock history)
        cutoff = db.execute(
            select(CheckEvent.id)
            .where(CheckEvent.item_id == item.id)
            .order_by(CheckEvent.id.desc())
            .offset(KEEP_EVENTS_PER_ITEM)
            .limit(1)
        ).scalar()
        if cutoff is not None:
            changed_cutoff = db.execute(
                select(CheckEvent.id)
                .where(CheckEvent.item_id == item.id, CheckEvent.changed.is_(True))
                .order_by(CheckEvent.id.desc())
                .offset(KEEP_CHANGED_EVENTS_PER_ITEM)
                .limit(1)
            ).scalar()
            drop = CheckEvent.changed.is_not(True)
            if changed_cutoff is not None:
                drop = drop | (CheckEvent.id <= changed_cutoff)
            db.execute(delete(CheckEvent).where(CheckEvent.item_id == item.id, CheckEvent.id <= cutoff, drop))

        notif: Notification | None = None
        tags = ("apple",) if item.kind == "apple" else ("shopping_cart",)
        retailer = _retailer_of(item, result.detail)
        muted = {str(k) for k in ((settings.muted_retailers if settings else None) or [])}
        alerts_on = (bool(item.notify_enabled) and item.purchased_at is None
                     and not (retailer is not None and retailer.key in muted))
        if new_labels and alerts_on:
            where = f" at {retailer.name}" if retailer is not None else ""
            # With a price limit and no price from this check, don't show a stale stored price.
            price = result.price if price_unverified else (result.price or item.price)
            message = _summarize(new_labels)
            if price:
                message = f"{price} · {message}"
            if price_unverified:
                message += " (price unverified)"
            notif = Notification(
                user_id=item.user_id,
                item_id=item.id,
                title=f"Back in stock{where}: {item.name}"[:300],
                message=message,
                url=item.url,
                image_url=item.image_url,
                created_at=now,
            )
            if not (settings and settings.auto_rearm):
                # One alert per restock: mute the item until the user turns alerts back on.
                # (With auto re-arm the item stays armed; alerts only fire on the
                # nothing -> something transition, so it alerts again on the next restock.)
                item.notify_enabled = False
                item.muted_by_alert = True
            cart_url = (result.detail or {}).get("cart_url")
            if isinstance(cart_url, str) and cart_url.startswith(("http://", "https://")):
                outcome.actions = ({"action": "view", "label": "Add to cart", "url": cart_url, "clear": True},)
        elif result.status == "error" and item.consecutive_errors == FAILING_ALERT_AFTER and alerts_on:
            # The item stays armed: this is not a restock alert.
            tags = ("warning",)
            notif = Notification(
                user_id=item.user_id,
                item_id=item.id,
                title=f"Can't check stock: {item.name}"[:300],
                message=(f"The last {FAILING_ALERT_AFTER} checks failed, so a restock would be missed. "
                         f"{item.last_error}")[:500],
                url=item.url,
                image_url=item.image_url,
                created_at=now,
            )

        if notif is not None:
            db.add(notif)
            db.flush()
            outcome.notification_id = notif.id
            outcome.title = notif.title
            outcome.message = notif.message
            outcome.click_url = item.url
            outcome.tags = tags
            if settings and (settings.ntfy_topic or "").strip():
                outcome.send = True
                outcome.target = _NtfyTarget(
                    settings.ntfy_server, settings.ntfy_topic, settings.ntfy_token, settings.ntfy_priority
                )
            # trim old notifications for this user
            cutoff_n = db.execute(
                select(Notification.id)
                .where(Notification.user_id == item.user_id)
                .order_by(Notification.id.desc())
                .offset(KEEP_NOTIFICATIONS_PER_USER)
                .limit(1)
            ).scalar()
            if cutoff_n is not None:
                db.execute(
                    delete(Notification).where(
                        Notification.user_id == item.user_id, Notification.id <= cutoff_n
                    )
                )
        db.commit()
        return outcome


def _record_delivery(notification_id: int, ok: bool, error: str | None) -> None:
    with SessionLocal() as db:
        n = db.get(Notification, notification_id)
        if n is None:
            return
        n.delivered = bool(ok)
        n.delivery_error = None if ok else (error or "Delivery failed")[:1000]
        db.commit()


# ------------------------------------------------------------------- the check
async def check_item(item_id: int, *, wait: bool = True) -> bool:
    """Run one check for an item and persist/notify. Shared by the loop and the API.

    If a check for this item is already running, wait for it (wait=True) or return
    immediately; never runs the same item twice concurrently. Returns True if this
    call performed the check.
    """
    running = _inflight.get(item_id)
    if running is not None:
        if wait:
            await running.wait()
        return False

    done = asyncio.Event()
    _inflight[item_id] = done
    try:
        snap = await asyncio.to_thread(_load_snapshot, item_id)
        if snap is None:
            return False
        started = time.monotonic()
        try:
            result = _normalize(
                await asyncio.wait_for(
                    run_check(snap.kind, snap.url, snap.generic_config, snap.apple_config,
                              retailer_config=snap.retailer_config),
                    CHECK_TIMEOUT_SECONDS,
                )
            )
        except asyncio.TimeoutError:
            result = CheckResult(status="error", status_text="Check timed out", error="Check timed out")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - checkers shouldn't raise, but be safe
            log.exception("checker raised for item %s", item_id)
            msg = f"{type(e).__name__}: {e}"[:500]
            result = CheckResult(status="error", status_text=msg, error=msg)
        duration_ms = int((time.monotonic() - started) * 1000)

        outcome = await asyncio.to_thread(_apply_result, item_id, snap, result, duration_ms)
        if outcome is None:
            return True

        if outcome.notification_id is not None and outcome.send and outcome.target is not None:
            ok, err = await send_ntfy(
                outcome.target,
                outcome.title,
                outcome.message,
                outcome.click_url,
                outcome.tags,
                outcome.target.ntfy_priority,
                actions=outcome.actions or None,
            )
            if not ok:
                log.warning("ntfy delivery failed for item %s: %s", item_id, err)
            await asyncio.to_thread(_record_delivery, outcome.notification_id, ok, err)

        if outcome.fetch_image_url:
            # In the background: this check may hold a scheduler slot, and a slow image host
            # must not keep it (or the item's in-flight lock) busy.
            spawn(_auto_fetch_image(item_id, outcome.fetch_image_url))
        return True
    finally:
        _inflight.pop(item_id, None)
        done.set()


async def _auto_fetch_image(item_id: int, url: str) -> None:
    try:
        await images.attach_image_from_url(item_id, url)
    except Exception:  # noqa: BLE001
        log.exception("auto image fetch failed for item %s", item_id)


# ------------------------------------------------------------------------ loop
def _jitter_seconds(item_id: int) -> float:
    return ((item_id * 2654435761) % 5000) / 1000.0  # deterministic 0-5 s


def select_due_items() -> list[int]:
    now = utcnow()
    floor = get_settings().min_interval_seconds
    with SessionLocal() as db:
        rows = db.execute(
            select(Item.id, Item.last_checked_at, Item.interval_minutes, Item.consecutive_errors).where(
                Item.enabled.is_(True), Item.purchased_at.is_(None)
            )
        ).all()
    due: list[int] = []
    for item_id, last, interval, errors in rows:
        if last is None:
            due.append(item_id)
            continue
        seconds = max((interval or 2) * 60, floor)
        if (errors or 0) >= FAILING_SLOWDOWN_AFTER:
            seconds = max(seconds, FAILING_INTERVAL_SECONDS)
        if now >= last + timedelta(seconds=seconds + _jitter_seconds(item_id)):
            due.append(item_id)
    return due


async def _run_limited(item_id: int) -> None:
    try:
        assert _semaphore is not None
        async with _semaphore:
            await check_item(item_id, wait=False)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("check for item %s failed", item_id)
    finally:
        _queued.discard(item_id)


def queue_checks(item_ids: list[int]) -> int:
    """Start checks now for the given items (shares the concurrency limit with the loop).

    Items already queued or running are skipped. Returns how many were started.
    """
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(max(1, get_settings().check_concurrency))
    started = 0
    for item_id in item_ids:
        if item_id in _queued or item_id in _inflight:
            continue
        _queued.add(item_id)
        spawn(_run_limited(item_id))
        started += 1
    return started


async def tick() -> int:
    """One scheduler pass: start checks for all due items. Returns how many were started."""
    due = await asyncio.to_thread(select_due_items)
    started = 0
    for item_id in due:
        if item_id in _queued or item_id in _inflight:
            continue
        _queued.add(item_id)
        spawn(_run_limited(item_id))
        started += 1
    return started


async def _loop(stop: asyncio.Event) -> None:
    from .security import purge_expired_sessions

    last_purge = 0.0
    while not stop.is_set():
        try:
            await tick()
            if time.monotonic() - last_purge > 3600:
                last_purge = time.monotonic()
                await asyncio.to_thread(purge_expired_sessions)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("scheduler tick failed")
        try:
            await asyncio.wait_for(stop.wait(), TICK_SECONDS)
        except asyncio.TimeoutError:
            pass


def start() -> None:
    global _loop_task, _stop_event, _semaphore
    if _loop_task is not None and not _loop_task.done():
        return
    _semaphore = asyncio.Semaphore(max(1, get_settings().check_concurrency))
    _stop_event = asyncio.Event()
    _queued.clear()
    _loop_task = asyncio.get_running_loop().create_task(_loop(_stop_event))
    log.info("scheduler started (concurrency=%s)", get_settings().check_concurrency)


async def stop() -> None:
    global _loop_task, _stop_event
    if _stop_event is not None:
        _stop_event.set()
    loop = asyncio.get_running_loop()
    # (only this loop's tasks: tests run several loops in one process; production has one)
    tasks = [t for t in [_loop_task, *list(_background)] if t is not None and t.get_loop() is loop]
    for t in tasks:
        t.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _loop_task = None
    _stop_event = None
    _queued.clear()
    _inflight.clear()
    _background.clear()


def min_interval_minutes() -> int:
    return max(1, math.ceil(get_settings().min_interval_seconds / 60))
