"""Synthetic paired users, real OAuth transport, isolated watch storage."""
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest

from stock_copilot.openclaw.admission import digest
from stock_copilot.watch import store
from test_delegated_mcp import call, connect, request
from test_mobile_ledger import CONTACTS, enroll, friend_dm, guided, pilot
from test_openclaw import ORIGIN, RESOURCE, key, login, proof
from test_watch_engine import START, example, quote

pytestmark = pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
TOOL = "copilot_watch_automation"


@pytest.fixture
def linked(pilot, monkeypatch):
    pilot.cid, pilot.grant = connect(pilot)
    pilot.now = START
    monkeypatch.setattr(store, "now", lambda: pilot.now)
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: quote(pilot.now, 9) for s in needs})
    return pilot


def enable(p):
    card = guided(p, "开启盯盘")
    return guided(p, "确认盯盘 " + card["watchAction"])["watchGrant"]


def job(c, token, operation="events", who="alice", **payload):
    return c.post("/weixin/watch", headers={**proof(who), "Authorization": "Bearer " + token},
                  json={"account": "one-bot" if who == "alice" else "bob-bot", "sender": who,
                        "operation": operation, **payload})


def test_two_dms_confirmation_replay_and_workspace_boundary(linked):
    p, c = linked, linked.client
    assert enroll(c).is_success
    _, other = login(c, "bob", friend_dm, bridge="bob-wx", gateway_port=31941, scope="workspace")
    bob = other["access_token"]
    assert request(c, "bob", bob, "copilot_status").is_success

    def reply(text, event=None):
        return c.post("/weixin", headers={"Authorization": "Bearer " + key("bob-wx"),
            "X-Stock-Access-SHA256": digest(bob), "X-Stock-Guided": "1"}, json=dict(
            kind="direct", account="bob-bot", sender="bob", text=text, timestamp=int(time.time()),
            event=event or str(uuid4()))).json()

    assert call(p, TOOL, action="enable")["host_action"] == "watch_enable"
    assert call(p, TOOL)["state"] == "disabled"
    for arg in ["account", "sender", "recipient", "path", "watchGrant", "version", "confirm"]:
        assert request(c, "alice", p.token, TOOL, **{arg:"other"}).json()["result"]["isError"]
    a, b = guided(p, "开启盯盘"), reply("开启盯盘")
    assert all(word in a["text"] for word in ("暂无", "以后", "私聊", "持仓", "关闭", "委托至"))
    assert "失效" in reply("确认盯盘 " + a["watchAction"])["text"]
    assert "已取消" in guided(p, "取消盯盘")["text"]
    assert "watchGrant" not in guided(p, "确认盯盘 " + a["watchAction"])
    event = str(uuid4())
    confirm = "确认盯盘 " + b["watchAction"]
    bkey = reply(confirm, event)["watchGrant"]
    assert "watchGrant" not in reply(confirm, event)
    assert "watchGrant" not in reply(confirm)
    stale = guided(p, "开启盯盘")
    plan = call(p, "copilot_put_watch_plan", request_id="a", plan=example())
    assert "watchGrant" not in guided(p, "确认盯盘 " + stale["watchAction"])
    card = guided(p, "开启盯盘")
    assert plan["plan_id"] in card["text"] and "含复核" in card["text"]
    akey = guided(p, "确认盯盘 " + card["watchAction"])["watchGrant"]
    assert akey != bkey and akey not in str(call(p, TOOL))
    assert request(c, "alice", akey).status_code == 401
    for wrong in (bkey, p.token, key("wx"), key("enroll")):
        assert job(c, wrong).status_code == 403
    assert job(c, akey, who="bob").status_code == 403
    assert job(c, akey, sender="bob").status_code == 403
    assert job(c, akey, "copilot_sync_portfolio").status_code == 400
    assert job(c, akey, after=0).status_code == 400
    assert job(c, akey, "scan").json()["scanned"] == 1
    assert job(c, akey).json()["events"][0]["plan_id"] == plan["plan_id"]
    assert not job(c, bkey, who="bob").json()["events"]
    assert not p.calls


def test_refresh_restart_disconnect_and_expiry(linked):
    p = linked
    token = enable(p)
    payload = {"client_id":p.cid, "grant_type":"refresh_token", "resource":RESOURCE,
               "refresh_token":p.grant["refresh_token"], "scope":"workspace"}
    renewed = p.client.post("/token", data=payload, headers=proof("alice")).json()
    p.token = renewed["access_token"]
    assert call(p, TOOL)["state"] == "enabled"
    # Re-open the actual issuer database, without reusing the running MCP lifespan.
    from stock_copilot.openclaw.investor import Investor
    from stock_copilot.openclaw.watch import WatchHost, Job
    issuer = Investor(p.settings, ORIGIN)
    assert not WatchHost(issuer).execute(p.settings.actor, digest(token),
        Job(account="one-bot", sender="alice", operation="events"))["events"]
    assert job(p.client, token).is_success
    ref = guided(p, "解绑")["unlinkAction"]
    assert "撤销" in guided(p, "确认解绑 " + ref)["text"]
    assert job(p.client, token).status_code == 403
    connect(p)
    assert call(p, TOOL)["state"] == "revoked"
    new = enable(p)
    assert job(p.client, token).status_code == 403
    with sqlite3.connect(p.users.parent / "auth.sqlite3") as db:
        db.execute("UPDATE watch_grants SET expires=0 WHERE revoked IS NULL")
    assert call(p, TOOL)["state"] == "expired"
    assert job(p.client, new).status_code == 403


def test_revoke_during_fetch_prevents_commit(linked, monkeypatch):
    p = linked
    call(p, "copilot_put_watch_plan", request_id="a", plan=example())
    token = enable(p)
    started, release = threading.Event(), threading.Event()

    def blocked(needs):
        started.set()
        assert release.wait(5)
        return {s: quote(p.now, 9) for s in needs}

    monkeypatch.setattr(store.market, "fetch", blocked)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(job, p.client, token, "scan")
        try:
            assert started.wait(5)
            assert call(p, TOOL, action="disable")["host_action"] == "watch_disable"
            close = guided(p, "关闭盯盘")["watchAction"]
            assert "已关闭" in guided(p, "确认盯盘 " + close)["text"]
            assert call(p, TOOL)["state"] == "disabled"
            new = enable(p)
        finally:
            release.set()
        assert future.result().status_code == 403
    assert not call(p, "copilot_list_watch_plans")["scan_stats"]
    assert not job(p.client, new).json()["events"]
    assert job(p.client, token).status_code == 403
    assert job(p.client, new, "scan").json()["scanned"] == 1


def test_expiry_after_final_check_rolls_back_ledger(linked, monkeypatch):
    from stock_copilot.openclaw import watch

    p = linked
    call(p, "copilot_put_watch_plan", request_id="a", plan=example())
    token = enable(p)
    original = store._apply

    def expire(*args):
        result = original(*args)
        assert result[0]["reason"] == "risk"
        monkeypatch.setattr(watch, "current", lambda *_: None)
        return result

    monkeypatch.setattr(store, "_apply", expire)
    assert job(p.client, token, "scan").status_code == 403
    assert not call(p, "copilot_get_watch_events")["events"]
    plan, = call(p, "copilot_list_watch_plans")["plans"]
    assert plan["status"] == "active" and plan["scan_count"] == 0


def test_single_manual_scan_is_not_continuous_and_resume_after_lunch(linked, monkeypatch):
    p = linked
    p.now = START.replace(day=29, hour=11, minute=18, second=35)
    history = []

    def fetch(needs):
        history.append(needs)
        return {s: quote(p.now, 12) for s in needs}

    monkeypatch.setattr(store.market, "fetch", fetch)
    for i in range(4):
        plan = dict(example(), valid_until="2026-12-30T14:57:00+08:00")
        if i >= 2:
            plan["states"] = {"seek":{"transitions":[{"when":{"lt":["quote.price", 8]}, "to":"done",
                                                       "notify":"risk"}]}, "done":{"terminal":True}}
        call(p, "copilot_put_watch_plan", request_id=str(i), plan=plan)
    assert call(p, "copilot_scan_watchlist")["scanned"] == 4
    p.now = p.now.replace(hour=12, minute=36, second=0)
    first = call(p, "copilot_list_watch_plans")
    assert all(r["status"] == "active" and not r["missing"] for r in first["plans"])
    assert first["scan_stats"]["rounds"] == 1 and first["scan_stats"]["missing_checks"] == 0
    assert first["scan_stats"]["last_scan_at"] == "2026-12-29T11:18:35+08:00"
    assert first["automation"]["state"] == "disabled" and first["automation"]["scheduler"] == "offline"
    card = guided(p, "开启盯盘")
    assert card["text"].count("含复核") == 2
    token = guided(p, "确认盯盘 " + card["watchAction"])["watchGrant"]
    assert job(p.client, token, "scan").json()["skipped"] == "LUNCH_BREAK"
    idle = call(p, TOOL)
    assert idle["scheduler"] == "online" and not idle["last_background_scan"] and len(history) == 1
    p.now = p.now.replace(hour=13, minute=0)
    assert call(p, TOOL)["scheduler"] == "offline"
    assert job(p.client, token, "scan").json()["scanned"] == 4
    assert job(p.client, token, "scan").json()["skipped"] == "interval"
    assert call(p, TOOL)["last_background_scan"] == p.now.isoformat()
    assert call(p, "copilot_list_watch_plans")["scan_stats"]["rounds"] == 2
    p.now = p.now.replace(day=30, hour=10)
    assert job(p.client, token, "scan").json()["scanned"] == 4
    assert call(p, "copilot_list_watch_plans")["scan_stats"]["rounds"] == 1
    assert len(history) == 3


def test_background_hundred_quiet_rounds_no_broker_or_model(linked, monkeypatch):
    from stock_copilot import mcp_server
    p = linked
    token = enable(p)
    assert job(p.client, token, "scan").json()["scanned"] == 0
    for i in range(2):
        call(p, "copilot_put_watch_plan", request_id=str(i), plan=example())
    calls = []

    def fetch(needs):
        calls.append(needs)
        return {s: quote(p.now, 12) for s in needs}

    monkeypatch.setattr(store.market, "fetch", fetch)
    monkeypatch.setattr(mcp_server, "copilot_sync_portfolio", lambda *_: pytest.fail("broker sync"))
    for _ in range(100):
        p.now += timedelta(seconds=15)
        assert job(p.client, token, "scan").json()["events"] == []
    assert calls == [{"600001.SH":{"quote.price"}}] * 100
    assert call(p, "copilot_list_watch_plans")["scan_stats"]["rounds"] == 100
    assert not job(p.client, token).json()["events"] and not p.calls


def test_scan_failures_busy_calendar_and_recovery(linked, monkeypatch):
    p = linked
    plan = call(p, "copilot_put_watch_plan", request_id="first", plan=example())
    token = enable(p)

    def offline(needs):
        assert job(p.client, token, "scan").json()["skipped"] == "busy"
        raise OSError("synthetic failure")

    monkeypatch.setattr(store.market, "fetch", offline)
    assert job(p.client, token, "scan").status_code == 503
    assert call(p, TOOL)["scan_error"] == "scan_failed"
    p.now += timedelta(seconds=15)
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s:{} for s in needs})
    assert job(p.client, token, "scan").json()["missing_plans"] == 1
    data = call(p, "copilot_list_watch_plans")
    assert data["plans"][0]["last_scan"] is None and data["automation"]["scan_error"] == "market_missing"
    seen = []

    def conflict(needs):
        if not seen:
            call(p, "copilot_put_watch_plan", request_id="edit", plan=example(), plan_id=plan["plan_id"], revision=1)
        seen.append(needs)
        return {s:quote(p.now, 12) for s in needs}

    p.now += timedelta(seconds=15)
    monkeypatch.setattr(store.market, "fetch", conflict)
    assert job(p.client, token, "scan").json()["scanned"] == 1
    assert len(seen) == 2 and not call(p, TOOL)["scan_error"]
    p.now = p.now.replace(hour=15)
    assert job(p.client, token, "scan").json()["skipped"] == "CLOSED"
    p.now = p.now.replace(year=2099)
    assert job(p.client, token, "scan").json()["skipped"] == "CALENDAR_UNKNOWN"
    assert call(p, TOOL)["scan_error"] == "calendar_unknown" and len(seen) == 2


def background(p, token, operation, **params):
    if operation == "poll":
        params.setdefault("notifications", True)
    result = job(p.client, token, operation, **params)
    assert result.is_success, (operation, result.status_code)
    return result.json()


def risk(p):
    call(p, "copilot_put_watch_plan", request_id=str(uuid4()), plan=example())
    event, = call(p, "copilot_scan_watchlist")["events"]
    assert event["reason"] == "risk"
    return event["event_id"]


def test_contiguous_cursor_concurrent_claims_and_crash_recovery(linked):
    p = linked
    old = risk(p)
    token = enable(p)
    first, second = risk(p), risk(p)

    def run(op, **args):
        return background(p, token, op, **args)

    expected = [{"kind":"notify.requested", "event_id":e} for e in [first, second]]
    assert run("poll")["jobs"] == expected and run("claim", event_id=old) == {}
    with ThreadPoolExecutor(2) as pool:
        decisions = list(pool.map(lambda _: run("claim", event_id=first), range(2)))
    assert decisions.count({"attempt":1}) == decisions.count({}) == 1
    assert run("dispatch", event_id=first, attempt=1)["event"]["active"]
    assert run("dispatch", event_id=first, attempt=1) == {}
    assert run("receipt", event_id=first, attempt=1, outcome="not_sent")["recorded"]
    assert not run("receipt", event_id=first, attempt=1, outcome="accepted")["recorded"]
    assert run("poll")["jobs"] == expected[1:]
    assert run("claim", event_id=second) == {"attempt":1}
    assert run("dispatch", event_id=second, attempt=1)["event"]["reason"] == "risk"
    assert run("receipt", event_id=second, attempt=1, outcome="accepted")["recorded"]
    assert len(run("events")["events"]) == 2  # Second accepted while first is still pending.
    p.now += timedelta(seconds=15)
    assert run("poll")["jobs"] == expected[:1]
    assert run("claim", event_id=first) == {"attempt":2}
    assert run("dispatch", event_id=first, attempt=2)["event"]["event_id"] == first
    # Lost receipt after a possible send. A new host must not send again.
    assert not run("poll")["jobs"] and not run("claim", event_id=first)
    status = call(p, TOOL)
    assert status["notifications"] == "available"
    assert status["delivery"]["channel_accepted"] == status["delivery"]["unverified"] == 1
    assert status["delivery"]["phone_received"] is status["delivery"]["read"] is None
    p.now += timedelta(seconds=120)
    assert not run("poll")["jobs"] and not run("events")["events"]
    assert call(p, TOOL)["delivery"]["unverified"] == 1


@pytest.mark.parametrize("invalidate", ["pause", "replace", "expire", "revoke"])
def test_delivery_gate_rechecks_plan_and_consent(linked, invalidate):
    p = linked
    token = enable(p)
    plan = example()
    plan["guards"][0]["to"] = "cooldown"
    pid = call(p, "copilot_put_watch_plan", request_id="active", plan=plan)["plan_id"]
    event, = call(p, "copilot_scan_watchlist")["events"]
    event_id = event["event_id"]
    assert background(p, token, "poll")["jobs"]
    if invalidate == "expire":
        p.now += timedelta(seconds=110)
    assert background(p, token, "claim", event_id=event_id) == {"attempt":1}
    if invalidate == "pause":
        call(p, "copilot_control_watch_plan", plan_id=pid, revision=1, action="pause")
    elif invalidate == "replace":
        call(p, "copilot_put_watch_plan", request_id="new", plan_id=pid, revision=1, plan=example())
    elif invalidate == "expire":
        p.now += timedelta(seconds=10)
    else:
        assert job(p.client, token, "revoke").is_success
        assert job(p.client, token, "dispatch", event_id=event_id, attempt=1).status_code == 403
        assert not background(p, enable(p), "poll")["jobs"]
        return
    assert not background(p, token, "dispatch", event_id=event_id, attempt=1)
    counts = call(p, TOOL)["delivery"]
    assert counts["expired" if invalidate == "expire" else "withdrawn"] == 1
    assert not background(p, token, "poll")["jobs"]


def test_inbox_pages_and_external_resolutions(linked):
    p = linked
    token = enable(p)
    call(p, "copilot_put_watch_plan", request_id="review", plan=dict(example(), initial="review"))
    from stock_copilot.openclaw import watch_delivery
    from stock_copilot import mcp_server
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store.market, "fetch", lambda needs: {s:quote(p.now) for s in needs})
        event, = call(p, "copilot_scan_watchlist")["events"]
        result = call(p, "copilot_resolve_watch_review", event_id=event["event_id"], revision=1,
                      result="CONFIRMED", rationale="synthetic")
        alert, = result["events"]
        original = mcp_server.copilot_get_watch_events
        patch.setattr(watch_delivery.tools, "copilot_get_watch_events", lambda after: original(after=after, limit=1))
        assert background(p, token, "poll")["jobs"] == [{"kind":"notify.requested", "event_id":alert["event_id"]}]
    assert background(p, token, "claim", event_id=alert["event_id"]) == {"attempt":1}
    p.now += timedelta(seconds=31)
    assert background(p, token, "poll")["jobs"]
    assert not background(p, token, "dispatch", event_id=alert["event_id"], attempt=1)
    assert background(p, token, "claim", event_id=alert["event_id"]) == {"attempt":2}


def test_channel_outage_and_expiry_remain_visible(linked):
    p = linked
    token = enable(p)
    risk(p)
    assert background(p, token, "poll", notifications=False)["jobs"]
    status = call(p, TOOL)
    assert status["notifications"] == "unavailable" and status["delivery"]["pending"] == 1
    risk(p)
    p.now += timedelta(seconds=120)
    assert background(p, token, "poll")["jobs"] == []
    status = call(p, TOOL)
    assert status["notifications"] == "available" and status["delivery"]["expired"] == 2
    assert status["delivery"]["withdrawn"] == 0
