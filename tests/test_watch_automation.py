"""Synthetic paired users, real OAuth transport, isolated watch storage."""
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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
