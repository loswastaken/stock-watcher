"""A check that keeps failing must not stay silent (it looks like "never in stock")."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from app import db, scheduler
from app.checkers import CheckResult
from app.models import Item, Notification, User, UserSettings, utcnow
from tests.conftest import fake_result

NTFY = "https://ntfy.test/"
ERROR = CheckResult(status="error", status_text="Blocked", error="Apple blocked the availability request")


@pytest.fixture
def iid(db_ready):
    with db.SessionLocal() as s:
        u = User(username="u", username_key="u", password_hash="x")
        u.settings = UserSettings(ntfy_server="https://ntfy.test", ntfy_topic="alerts")
        s.add(u)
        s.flush()
        it = Item(user_id=u.id, name="Widget", url="https://shop.test/w", interval_minutes=15, available_keys=[])
        s.add(it)
        s.commit()
        return it.id


def use(monkeypatch, result):
    async def fake(kind, url, gc, ac, retailer_config=None):
        return result

    monkeypatch.setattr("app.scheduler.run_check", fake)


async def check(iid, times):
    for _ in range(times):
        await scheduler.check_item(iid)


def notifs():
    with db.SessionLocal() as s:
        return s.query(Notification).order_by(Notification.id).all()


def update(iid, **values):
    with db.SessionLocal() as s:
        for k, v in values.items():
            setattr(s.get(Item, iid), k, v)
        s.commit()


async def test_alerts_once_per_run_of_errors_and_stays_armed(iid, monkeypatch, respx_mock):
    route = respx_mock.post(NTFY).respond(200, json={})
    n = scheduler.FAILING_ALERT_AFTER
    use(monkeypatch, ERROR)
    await check(iid, n - 1)
    assert notifs() == [] and route.call_count == 0

    await check(iid, 1)
    await check(iid, n)  # still failing: no repeats
    assert len(notifs()) == 1 and route.call_count == 1
    alert = notifs()[0]
    assert alert.title == "Can't check stock: Widget" and "Apple blocked" in alert.message
    assert alert.delivered is True
    assert json.loads(route.calls.last.request.content)["tags"] == ["warning"]

    # not a restock alert: the item is still armed, so the restock itself alerts
    use(monkeypatch, fake_result("in_stock", ("stock",)))
    await check(iid, 1)
    assert [x.title for x in notifs()][1:] == ["Back in stock: Widget"]


async def test_new_run_of_errors_alerts_again(iid, monkeypatch, respx_mock):
    respx_mock.post(NTFY).respond(200, json={})
    use(monkeypatch, ERROR)
    await check(iid, scheduler.FAILING_ALERT_AFTER)
    use(monkeypatch, fake_result("out_of_stock", ()))
    await check(iid, 1)
    use(monkeypatch, ERROR)
    await check(iid, scheduler.FAILING_ALERT_AFTER)
    assert len(notifs()) == 2


async def test_muted_item_does_not_alert(iid, monkeypatch, respx_mock):
    route = respx_mock.post(NTFY).respond(200, json={})
    update(iid, notify_enabled=False)
    use(monkeypatch, ERROR)
    await check(iid, scheduler.FAILING_ALERT_AFTER)
    assert notifs() == [] and route.call_count == 0


async def test_failing_item_is_checked_hourly(iid):
    update(iid, last_checked_at=utcnow() - timedelta(minutes=16),
           consecutive_errors=scheduler.FAILING_SLOWDOWN_AFTER - 1)
    assert scheduler.select_due_items() == [iid]
    update(iid, consecutive_errors=scheduler.FAILING_SLOWDOWN_AFTER)
    assert scheduler.select_due_items() == []
    update(iid, last_checked_at=utcnow() - timedelta(minutes=61))
    assert scheduler.select_due_items() == [iid]
