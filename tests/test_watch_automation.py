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
    assert not background(p, token, "poll", notifications=False)["jobs"]
    status = call(p, TOOL)
    assert status["notifications"] == "unavailable" and status["delivery"]["pending"] == 1
    risk(p)
    p.now += timedelta(seconds=120)
    assert background(p, token, "poll")["jobs"] == []
    status = call(p, TOOL)
    assert status["notifications"] == "available" and status["delivery"]["expired"] == 2
    assert status["delivery"]["withdrawn"] == 0


@pytest.fixture
def reviewing(linked, monkeypatch):
    from stock_copilot import mcp_server
    p = linked
    p.price = 10
    p.market = {"symbol":"600001.SH", **quote(p.now)}
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s:quote(p.now, p.price) for s in needs})
    monkeypatch.setattr(mcp_server, "copilot_get_intraday_pulse",
                        lambda *_a, **_kw: {"instruments":[p.market]})
    monkeypatch.setattr(mcp_server, "copilot_get_flash",
                        lambda keywords: {"items":[{"title":"合成快讯", "text":keywords}]})
    p.key = enable(p)

    def start(question="趋势是否仍成立？", **source):
        plan = dict(example(), initial="review", **source)
        plan["states"]["review"]["question"] = question
        p.pid = call(p, "copilot_put_watch_plan", request_id="review", plan=plan)["plan_id"]
        p.event, = call(p, "copilot_scan_watchlist")["events"]
        assert background(p, p.key, "poll", review=False)["jobs"] == []
        review, = background(p, p.key, "poll", review=True)["jobs"]
        assert review["kind"] == "review.requested"
        event_id = review["event_id"]
        p.args = {"event_id":event_id, **background(p, p.key, "claim", event_id=event_id)}
        return background(p, p.key, "review", **p.args)

    p.start = start
    p.finish = lambda result="CONFIRMED", **extra: background(
        p, p.key, "resolve", **p.args, revision=1, result=result, rationale="合成趋势证据", **extra)
    return p


def test_restricted_review_records_once_and_preserves_strategy(reviewing):
    p = reviewing
    symbol = "600001.SH"
    call(p, "memory_upsert_thesis", symbol=symbol, next_action_plan="原有计划")
    task = p.start("原策略、历史逻辑和快讯是否支持？")
    data = task["context"]
    assert data["news"][0]["text"] == "600001" and data["theses"][0]["next_action_plan"] == "原有计划"
    assert "position" not in data and "investor_profile" not in data and "account" not in data
    assert not task["insufficient"] and task["revision"] == 1
    assert not background(p, p.key, "review", **p.args)
    assert not background(p, p.key, "poll", review=True)["jobs"]
    assert not background(p, p.key, "resolve", **p.args, revision=2, result="WAIT", rationale="版本错误")
    for extra in ({"plan":{}}, {"user_id":"other"}, {"symbol":"600002.SH"}, {"recipient":"bob"}):
        assert job(p.client, p.key, "resolve", **p.args, revision=1, result="WAIT", rationale="test",
                   **extra).status_code == 400
    result = p.finish()
    assert result["state"] == "recorded" and result["resolution"]["effective_result"] == "CONFIRMED"
    assert not p.finish()
    memory = call(p, "memory_query", symbol=symbol)
    record, = memory["decision_journal"]
    assert record["key_data_anchors"]["event_id"] == p.event["event_id"]
    assert record["decisions"] == [] and memory["thesis_cards"][0]["next_action_plan"] == "原有计划"
    alert, = background(p, p.key, "poll", review=True)["jobs"]
    assert alert["kind"] == "notify.requested"
    assert call(p, TOOL)["review_counts"]["recorded"] == 1


@pytest.mark.parametrize("when", ["before", "during", "paused", "late", "revoked"])
def test_review_cannot_outrun_risk_pause_deadline_or_revocation(reviewing, when):
    p = reviewing
    p.start()
    p.now += timedelta(seconds=15)
    if when in ("before", "during"):
        p.price = 9
        if when == "before":
            event, = background(p, p.key, "scan")["events"]
            assert event["reason"] == "risk" and not p.finish()
        else:
            result = p.finish()
            assert result["resolution"]["reason"] == "guard_preempted"
            assert result["resolution"]["effective_result"] is None
        events = call(p, "copilot_get_watch_events")["events"]
        assert [e.get("reason") for e in events if e["active"]] == ["risk"]
    elif when == "revoked":
        assert background(p, p.key, "revoke")["revoked"]
        assert job(p.client, p.key, "resolve", **p.args, revision=1, result="CONFIRMED",
                   rationale="test").status_code == 403
    else:
        if when == "paused":
            call(p, "copilot_control_watch_plan", plan_id=p.pid, revision=1, action="pause")
        else:
            p.now += timedelta(seconds=120)
        assert not p.finish()
    assert not call(p, "memory_query")["decision_journal"]


@pytest.mark.parametrize("source", ["stale", "no_snapshot", "warning"])
def test_missing_context_cannot_be_overridden_by_model(reviewing, monkeypatch, source):
    from stock_copilot import context_builder
    p = reviewing
    if source == "stale":
        p.market["quote"]["fresh"] = False
        task = p.start()
    else:
        if source == "warning":
            monkeypatch.setattr(context_builder.CopilotContextService, "get_portfolio_context",
                lambda *_, **__: {"positions_recent":True, "status":"complete", "stale":False,
                    "broker_warnings":[{"account_key":"SECRET","code":"BROKER_SYNC_OLD"}]})
        task = p.start("当前仓位支持这个判断吗？")
        assert "holding" not in task["context"]["position"]
        if source == "warning":
            assert "BROKER_SYNC_OLD" in str(task) and "SECRET" not in str(task)
    assert task["insufficient"]
    result = p.finish()
    assert result["resolution"]["effective_result"] == "INSUFFICIENT_DATA"
    assert not p.calls and not call(p, "memory_query")["decision_journal"]


def test_review_rechecks_after_blocked_data_fetch(reviewing, monkeypatch):
    from stock_copilot import mcp_server
    p = reviewing
    started, release = threading.Event(), threading.Event()

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(6)
        return {"instruments":[p.market]}

    monkeypatch.setattr(mcp_server, "copilot_get_intraday_pulse", slow)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(p.start)
        try:
            assert started.wait(6)
            p.now += timedelta(seconds=15)
            p.price = 9
            assert background(p, p.key, "scan")["events"][0]["reason"] == "risk"
        finally:
            release.set()
        assert not future.result()
    assert not call(p, "memory_query")["decision_journal"]


def test_missing_memory_acknowledgement_is_visible(reviewing, monkeypatch):
    from stock_copilot import mcp_server
    p = reviewing
    p.start()
    monkeypatch.setattr(mcp_server, "memory_record_turn", lambda **_: {"status":"failed"})
    assert p.finish("WAIT")["state"] == "memory_failed"
    assert call(p, TOOL)["review_counts"]["memory_failed"] == 1
    assert not p.finish() and not call(p, "memory_query")["decision_journal"]


@pytest.mark.parametrize("question", [
    "我现在还能卖几股？", "请核实 sellable shares 足够吗？", "原策略是否有效？", "历史逻辑能否确认？",
    "大盘广度如何？", "板块同期表现？", "分时能否确认？", "主力资金流是否支持？",
])
def test_missing_review_evidence_is_enforced_at_resolution(reviewing, question):
    p = reviewing
    task = p.start(question)
    assert task["insufficient"]
    assert p.finish()["resolution"]["effective_result"] == "INSUFFICIENT_DATA"
    assert not p.calls and not call(p, "memory_query")["decision_journal"]


@pytest.mark.parametrize("change", ["none", "stale", "quantity", "sellable"])
def test_position_evidence_rechecked_after_quote_fetch_under_ledger_lock(reviewing, monkeypatch, change):
    from stock_copilot.context_builder import CopilotContextService
    p = reviewing
    holding = {"symbol":"600001.SH", "total_shares":200, "account_key":"PRIVATE"}
    ledger = {"positions_recent":True, "status":"complete", "stale":False, "broker_warnings":[],
              "last_broker_sync_at":{"PRIVATE":p.now.isoformat()}, "snapshot_date":p.now.date().isoformat(),
              "merged_active_holdings":[holding], "sellable_verified":False}
    monkeypatch.setattr(CopilotContextService, "get_portfolio_context", lambda *_a, **_kw: ledger)
    task = p.start("能卖多少股？" if change == "sellable" else "当前持股数量是否达标？")
    assert bool(task["insufficient"]) == (change == "sellable")
    assert task["context"]["position"]["holding"]["total_shares"] == 200 and "PRIVATE" not in str(task)
    p.now += timedelta(seconds=15)

    def fetch(needs):
        if change == "stale":
            ledger.update(positions_recent=False, broker_warnings=[{"code":"BROKER_SYNC_OLD"}])
        if change == "quantity":
            holding["total_shares"] = 100
        return {s:quote(p.now) for s in needs}

    monkeypatch.setattr(store.market, "fetch", fetch)
    result = p.finish()
    assert result["resolution"]["effective_result"] == ("CONFIRMED" if change == "none" else "INSUFFICIENT_DATA")
    assert not p.calls and len(call(p, "memory_query")["decision_journal"]) == int(change == "none")


def test_review_matches_older_source_by_symbol_and_turn_id(reviewing):
    p = reviewing
    turns = [call(p, "memory_record_turn", related_symbols=["600001.SH"], user_input_summary="合成问题",
                  discussion_and_rationale=f"历史逻辑{i}")["turn_id"] for i in range(5)]
    task = p.start("原策略是否合理？", turn_id=turns[0])
    assert not task["insufficient"] and task["context"]["history"] == ["历史逻辑0"]


def test_revoke_while_waiting_for_memory_file_lock(reviewing, monkeypatch):
    from stock_copilot.memory.store import FileLock
    p = reviewing
    p.start()
    waiting = threading.Event()
    acquire = FileLock.acquire

    def notify(lock, *args, **kwargs):
        if lock.lock_file.endswith(".write.lock"):
            waiting.set()
        return acquire(lock, *args, **kwargs)

    assert not call(p, "memory_query")["decision_journal"]
    path, = (p.users.parent / "memory-users").glob("*/memory")
    with ThreadPoolExecutor(1) as pool:
        with FileLock(path / ".write.lock"):
            monkeypatch.setattr(FileLock, "acquire", notify)
            future = pool.submit(job, p.client, p.key, "resolve", **p.args,
                                 revision=1, result="WAIT", rationale="合成判断")
            assert waiting.wait(5)
            assert background(p, p.key, "revoke")["revoked"]
        assert future.result().status_code == 403
    assert not call(p, "memory_query")["decision_journal"]


def test_expiry_inside_memory_transaction_rolls_back(reviewing, monkeypatch):
    from stock_copilot.memory.store import MemoryStore
    from stock_copilot.openclaw import watch
    p = reviewing
    p.start()
    connect = MemoryStore._connect

    def traced(memory):
        conn = connect(memory)

        def expire(sql):
            if "INSERT INTO decision_journal_fts" in sql:
                monkeypatch.setattr(watch, "current", lambda *_: None)
        conn.set_trace_callback(expire)
        return conn

    monkeypatch.setattr(MemoryStore, "_connect", traced)
    assert job(p.client, p.key, "resolve", **p.args, revision=1, result="WAIT", rationale="合成依据").status_code == 403
    assert not call(p, "memory_query")["decision_journal"]
    assert not list((p.users.parent / "memory-users").glob("*/memory/journal/*"))
