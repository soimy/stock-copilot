"""Exercise the common tool registry through the delegated HTTP transport."""

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from stock_copilot import cli, mcp_server
from stock_copilot.auth import Credentials, KeyStore, local_workspace, workspace
from stock_copilot.ledger_db import LedgerDatabase
from stock_copilot.openclaw import mobile_ledger
from test_tzzb_sync import sample
from test_mobile_ledger import CONTACTS, enroll, friend_dm, guided, pilot
from test_openclaw import investor_dm, login, proof


def request(client, who, token, name=None, **kwargs):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    if name:
        body.update(method="tools/call", params={"name": name, "arguments": kwargs})
    return client.post("/mcp", headers={
        **proof(who), "Authorization": "Bearer " + token,
        "Accept": "application/json, text/event-stream",
    }, json=body)


def listed(client, who, token):
    result = request(client, who, token).json()["result"]
    return {t["name"]: t for t in result["tools"]}


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_delegation_matches_registry_and_rejects_direct_calls(pilot):
    c, token = pilot.client, pilot.token
    tools = listed(c, "alice", token)
    common = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert all(not tool.input_schema["additionalProperties"] for tool in common.values())
    assert set(tools) == {"copilot_status", "copilot_connection", "copilot_get_flash", "copilot_get_stock_dossiers",
                          "copilot_get_intraday_pulse"}
    for name, tool in tools.items():
        assert tool["description"] == common[name].description
        assert tool["inputSchema"] == common[name].input_schema
        assert tool["outputSchema"] == common[name].output_schema
    for name in common.keys() - tools.keys():
        denied = request(c, "alice", token, name).json()["result"]
        assert denied["isError"]
    for field in ("user_id", "workspace", "account", "path"):
        assert request(c, "alice", token, "copilot_status", **{field:"other"}).json()["result"]["isError"]
    assert request(c, "alice", "").status_code == 401
    assert not pilot.calls and not pilot.users.exists()


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_concurrent_delegated_cache_and_revocation(pilot, monkeypatch):
    c = pilot.client
    assert enroll(c).status_code == 200
    _, grant = login(c, "bob", friend_dm, bridge="bob-wx", gateway_port=31941)
    bob = grant["access_token"]
    assert request(c, "alice", bob).status_code == request(c, "bob", pilot.token).status_code == 401
    assert "copilot_get_flash" in listed(c, "bob", bob)
    started = threading.Event()
    release = threading.Event()
    seen = {}

    def fetch(cache, keywords):
        assert cache.name == workspace().user_id
        seen[keywords] = cache
        if keywords == "first":
            started.set()
            assert release.wait(5)
        return {"items": [keywords]}

    monkeypatch.setattr(mcp_server, "flash", fetch)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(request, c, "alice", pilot.token, "copilot_get_flash", keywords="first")
        assert started.wait(5)
        try:
            second = request(c, "bob", bob, "copilot_get_flash", keywords="second")
            assert second.json()["result"]["structuredContent"] == {"items":["second"]}
            with sqlite3.connect(pilot.users.parent / "auth.sqlite3") as db:
                db.execute("UPDATE applications SET status='disabled' WHERE uid=?", (seen["first"].name,))
        finally:
            release.set()
        answer = first.result()
    assert seen["first"] != seen["second"]
    assert answer.json()["result"]["isError"] and "first" not in answer.text
    assert request(c, "alice", pilot.token).status_code == 401
    assert request(c, "bob", bob).status_code == 200
    assert not pilot.users.exists()


def connect(p):
    cid, grant = login(p.client, send=investor_dm, scope="workspace")
    p.token = grant["access_token"]
    assert grant["scope"] == "workspace"
    assert call(p, "copilot_status")["workspace_access"]
    return cid, grant


def save_first(p):
    card = guided(p, p.phone(lambda text: guided(p, text)["text"]))
    assert "自动启用全部工具" in card["text"]
    assert "已就绪" in guided(p, "确认账本 " + card["action"])["text"]


def call(p, name, **kwargs):
    result = request(p.client, "alice", p.token, name, **kwargs).json()["result"]
    assert not result["isError"], result
    return result["structuredContent"]


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_common_brief_across_transports(pilot, sdk_remote, capsys, monkeypatch):
    p = pilot
    p.batch = sample()
    first = p.batch.accounts[0]
    second = first.model_copy(deep=True)
    second.account.account_key = "common:second"
    second.today_trades = []
    second.positions.pop()
    second.cash_balance = Decimal(0)
    second.total_asset = second.total_market_value
    p.batch.accounts.append(second)
    connect(p)
    save_first(p)
    expected = call(p, "copilot_get_daily_brief", redact_identifiers=True)
    assert "common:" not in json.dumps(expected, ensure_ascii=False)
    assert {w["account_key"] for w in expected["broker_warnings"]} == set(expected["last_broker_sync_at"])
    assert expected["persistent_memory"]["recent_decision_journal"] == []
    assert expected["combined_portfolio_overview"]["total_cash_cny"] == 20
    holding, = expected["merged_active_holdings"]
    assert holding["is_cross_broker_shared"] and holding["total_shares"] == 200
    assert expected["today_cleared_positions"][0]["symbol"] == "600001.SH"
    assert expected["today_trades_summary"][0]["transaction_count"] == 2
    assert (p.users.parent / "memory-users").exists()

    key = KeyStore().issue()["api_key"]
    with local_workspace(Credentials(key)):
        LedgerDatabase().save_batch(p.batch)
        assert "common:" in json.dumps(mcp_server.copilot_get_daily_brief())
        stdio = asyncio.run(mcp_server.mcp.call_tool("copilot_get_daily_brief", {"redact_identifiers":True}))
        assert not stdio.is_error
    outputs = [stdio.structured_content]
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", key)
    for remote in (False, True):
        if remote:
            monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")
        assert cli.dispatch(cli.build_parser().parse_args(["brief", "--redact-identifiers"])) == 0
        outputs.append(json.loads(capsys.readouterr().out))
    for data in outputs:
        for section in ("combined_portfolio_overview", "accounts", "merged_active_holdings",
                        "today_cleared_positions", "today_trades_summary", "last_broker_sync_at", "broker_warnings"):
            assert data[section] == expected[section]
    assert call(p, "copilot_get_daily_brief", snapshot_date=p.batch.snapshot_date)["status"] == "complete"
    assert "error" in call(p, "copilot_sync_portfolio", confirm_accounts="guess")


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_one_connection_grants_full_registry_before_and_after_broker(pilot, monkeypatch):
    p = pilot
    monkeypatch.setattr(mcp_server.MarketDossierService, "build_dossier",
                        lambda self, symbol, *_: {"symbol":symbol})
    def dossier(**options):
        return call(p, "copilot_get_stock_dossiers", symbols="510300", **options)

    connect(p)
    assert "error" in call(p, "copilot_get_intraday_pulse")
    assert "error" in call(p, "copilot_get_stock_dossiers")
    assert dossier(include_web_search=True)["count"] == 1
    assert dossier()["dossiers"][0]["user_position_context"] is None
    assert listed(p.client, "alice", p.token).keys() == {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert not (next(p.users.iterdir()) / "tzzb.json").exists()
    assert call(p, "memory_update_profile", notes="接入前")["status"] == "saved"
    from stock_copilot.watch import store
    from test_watch_engine import START, example
    monkeypatch.setattr(store, "now", lambda: START)
    assert call(p, "copilot_preview_watch_plan", plan=example())["plan"] == example()
    assert not call(p, "copilot_list_watch_plans")["plans"]
    plan = call(p, "copilot_put_watch_plan", request_id="before", plan=example())
    assert not call(p, "copilot_status")["ready"]
    save_first(p)
    assert call(p, "copilot_status")["ready"]
    full = listed(p.client, "alice", p.token)
    assert full.keys() == {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert call(p, "memory_query")["investor_profile"]["notes"] == "接入前"
    assert call(p, "memory_update_profile", notes="模拟偏好")["status"] == "saved"
    assert call(p, "memory_query")["investor_profile"]["notes"] == "模拟偏好"
    call(p, "memory_upsert_thesis", symbol="510300", status="WATCHING")
    turn = call(p, "memory_record_turn", user_input_summary="模拟提问", discussion_and_rationale="模拟回答" * 500,
                decisions=[{"symbol": "510300", "rationale": "模拟理由"}])
    saved = call(p, "memory_query")
    assert saved["decision_journal"][0]["turn_id"] == turn["turn_id"]
    assert "模拟理由" in saved["thesis_cards"][0]["next_action_plan"]
    assert dossier()["dossiers"][0]["saved_thesis_card"]["symbol"] == "510300.SH"
    assert call(p, "copilot_get_daily_brief")["persistent_memory"]["investor_profile"]["notes"] == "模拟偏好"
    assert not (next(p.users.iterdir()) / "memory").exists()
    assert call(p, "copilot_list_watch_plans")["plans"] == [plan]


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_old_grant_never_upgrades_and_workspace_refresh_preserves_memory(pilot):
    p = pilot
    assert "memoryAction" not in guided(p, "开启记忆")
    assert "analysisAction" not in guided(p, "开启账本分析")
    assert not call(p, "copilot_status")["workspace_access"]
    assert "phone" not in guided(p, "授权账本")
    assert not p.calls
    assert "memory_query" not in listed(p.client, "alice", p.token)
    cid, grant = connect(p)
    save_first(p)
    assert call(p, "memory_update_profile", notes="原有偏好")["status"] == "saved"
    from test_openclaw import RESOURCE
    res = p.client.post("/token", headers=proof("alice"), data={
        "client_id":cid, "grant_type":"refresh_token", "resource":RESOURCE,
        "refresh_token":grant["refresh_token"], "scope":"workspace"})
    assert res.status_code == 200
    p.token = res.json()["access_token"]
    assert call(p, "memory_query")["investor_profile"]["notes"] == "原有偏好"
    assert call(p, "copilot_status")["ready"]


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_complete_long_sync_missing_balances_and_change_proof(pilot):
    p = pilot
    connect(p)
    save_first(p)
    first, other = p.batch.accounts
    first.positions = [first.positions[0].model_copy(update={"symbol":f"{600100+i}.SH", "code":str(600100+i)})
                       for i in range(65)]
    first.total_market_value *= 65
    first.total_asset = first.total_market_value
    other.cash_balance = None
    result = call(p, "copilot_sync_portfolio")
    assert len(result["merged_active_holdings"]) == 66
    assert len(result["accounts"]) == 2
    assert result["combined_portfolio_overview"]["total_cash_cny"] is None
    assert result["combined_portfolio_overview"]["total_asset_cny"] == 26200
    other.total_asset = None
    assert call(p, "copilot_get_daily_brief", sync_first=True)["combined_portfolio_overview"]["total_asset_cny"] is None
    assert "error" in call(p, "copilot_get_portfolio_risk")
    p.batch.accounts.pop()
    report = call(p, "copilot_sync_portfolio")
    assert report["status"] == "partial" and report["missing_accounts"]
    db = LedgerDatabase(next(p.users.iterdir()) / "portfolio_ledger.db")
    code = db.sync_status()["confirmation_token"]
    for output in (report, call(p, "copilot_get_daily_brief")):
        assert "lab:" not in json.dumps(output) and code not in json.dumps(output)
    assert "error" in call(p, "copilot_sync_portfolio", confirm_accounts=code)
    assert len(db.sync_status()["last_broker_sync_at"]) == 2


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_revocation_blocks_slow_mcp_commit(pilot, monkeypatch):
    p = pilot
    connect(p)
    save_first(p)
    db = LedgerDatabase(next(p.users.iterdir()) / "portfolio_ledger.db")
    saved = db.sync_status()
    started, release = threading.Event(), threading.Event()

    def fetch():
        started.set()
        assert release.wait(5)
        p.batch.accounts[0].cash_balance = Decimal("9988")
        return p.batch

    monkeypatch.setattr(mobile_ledger.tzzb_adapter, "_authorized_fetch", fetch)
    with ThreadPoolExecutor(1) as pool:
        answer = pool.submit(request, p.client, "alice", p.token, "copilot_sync_portfolio")
        assert started.wait(5)
        try:
            revoke(p)
        finally:
            release.set()
        assert answer.result().json()["result"]["isError"]
    assert db.sync_status()["last_success_at"] == saved["last_success_at"]
    with db._connect() as conn:
        assert {float(row[0]) for row in conn.execute("SELECT cash_balance FROM daily_account_snapshots")} == {0}
    assert not (next(p.users.iterdir()) / "memory").exists()


def revoke(p):
    confirm = "确认解绑 " + p.dm("解绑").split()[-1]
    assert "已撤销" in p.dm(confirm)


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_revocation_during_first_query_prevents_refresh(pilot, monkeypatch):
    p = pilot
    connect(p)
    save_first(p)
    p.exchanged.clear()
    saved = (next(p.users.iterdir()) / "tzzb.json").read_bytes()

    async def expired(token):
        revoke(p)
        raise mobile_ledger.tzzb_adapter.BrokerUnauthorized

    monkeypatch.setattr(mobile_ledger.tzzb_adapter, "_fetch", expired)
    result = request(p.client, "alice", p.token, "copilot_sync_portfolio")
    assert result.json()["result"]["isError"]
    assert p.exchanged == []
    assert (next(p.users.iterdir()) / "tzzb.json").read_bytes() == saved


def test_connection_handoff_across_cli_and_mcp(sdk_remote, capsys, monkeypatch):
    key = KeyStore().issue()["api_key"]
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", key)
    expected = {"state": "needs_broker", "host_action": "connect_broker"}
    with local_workspace(Credentials(key)) as ws:
        result = asyncio.run(mcp_server.mcp.call_tool("copilot_connection", {"action": "connect"}))
        assert result.structured_content == expected
        assert not ws.db_path.exists()
    for remote in (False, True):
        if remote:
            monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")
        assert cli.dispatch(cli.build_parser().parse_args(["connection", "connect"])) == 0
        assert json.loads(capsys.readouterr().out) == expected


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_connection_no_credentials_or_implicit_approval(pilot):
    p = pilot
    def ask(action="status"):
        return call(p, "copilot_connection", action=action)

    assert ask("connect") == {"state": "needs_workspace", "host_action": "connect_workspace"}
    for params in ({"action": "confirm"}, {"user_id": "bob"}, {"code": "12345678"}):
        assert request(p.client, "alice", p.token, "copilot_connection", **params).json()["result"]["isError"]
    connect(p)
    assert ask("connect") == {"state": "needs_broker", "host_action": "connect_broker"}
    assert not p.calls and not list(p.users.glob("*/tzzb.json"))
    phone = p.phone(lambda text: guided(p, text)["text"])
    assert ask("connect") == {"state": "waiting_for_broker", "host_action": None}
    assert ask("cancel")["host_action"] == "cancel"
    assert "已取消" in guided(p, "取消账本")["text"]
    assert ask()["state"] == "needs_broker" and not list(p.users.glob("*/tzzb.json"))
    assert not guided(p, phone).get("action")
    card = guided(p, p.phone(lambda text: guided(p, text)["text"]))
    assert ask() == {"state": "confirm_accounts", "host_action": None}
    assert not list(p.users.glob("*/tzzb.json"))
    assert "已就绪" in guided(p, "确认账本 " + card["action"])["text"]
    assert ask("connect") == {"state": "ready", "host_action": None}
    assert ask("disconnect") == {"state": "ready", "host_action": "disconnect_workspace"}
    prompt = guided(p, "解绑")
    assert prompt["unlinkAction"] not in prompt["text"]
    assert "已取消" in guided(p, "取消连接")["text"]
    assert "已撤销" not in guided(p, "确认解绑 " + prompt["unlinkAction"])["text"]
    assert ask()["state"] == "ready"
    assert "已撤销" in guided(p, "确认解绑 " + guided(p, "解绑")["unlinkAction"])["text"]
    assert request(p.client, "alice", p.token).status_code == 401
    assert next(p.users.iterdir()).joinpath("portfolio_ledger.db").is_file()


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
@pytest.mark.parametrize("case", ["repeat", "cancel", "expire", "changed", "reconnect"])
def test_trusted_change_review(pilot, case):
    p = pilot
    connect(p)
    save_first(p)
    p.batch.accounts.pop()
    assert call(p, "copilot_sync_portfolio")["status"] == "partial"
    result = call(p, "copilot_connection", action="review_accounts")
    assert result == {"state": "review_accounts", "host_action": "review_accounts"}
    prompt = guided(p, "核对变更")
    assert "减少" in prompt["text"] and prompt["changeAction"] not in prompt["text"]
    confirm = "确认变更 " + prompt["changeAction"]
    if case == "cancel":
        assert "已取消" in guided(p, "取消变更")["text"]
        fresh = guided(p, "核对变更")["changeAction"]
        assert fresh != prompt["changeAction"]
        assert "已按核对" not in guided(p, "核对变更 " + fresh)["text"]
    elif case == "expire":
        with sqlite3.connect(p.users.parent / "auth.sqlite3") as db:
            db.execute("UPDATE consent SET expires=0")
    elif case == "changed":
        p.batch.accounts[0].account.account_key = "common:replacement"
    elif case == "reconnect":
        connect(p)
    elif case == "repeat":
        assert "已按核对" in guided(p, confirm)["text"]
    assert "已按核对" not in guided(p, confirm)["text"]
    db = LedgerDatabase(next(p.users.iterdir()) / "portfolio_ledger.db")
    assert len(db.sync_status()["last_broker_sync_at"]) == (1 if case == "repeat" else 2)


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_public_calls_share_tools_without_creating_users(pilot, monkeypatch):
    from test_openclaw import key

    c = pilot.client
    def public(name, *, sender="bob", secret="enroll", headers=None, **args):
        return c.post("/weixin/public", headers={"Authorization": "Bearer " + key(secret), **(headers or {})},
                      json={"account":"bot", "sender":sender, "name":name, "arguments":args})

    seen = set()
    def capture(cache, keywords):
        seen.add(cache)
        return {"items": [keywords] * 12}

    monkeypatch.setattr(mcp_server, "flash", capture)
    for who in ("alice", "bob"):
        assert public("copilot_get_flash", sender=who, keywords="ETF").json() == {"items": ["ETF"] * 12}
    assert len(seen) == 2 and all(c.parent.name == "public-cache" for c in seen)
    assert public("copilot_get_flash", secret="wx").status_code == 401
    assert public("copilot_get_flash", headers={"Origin":"https://example.org"}).status_code == 401
    assert public("copilot_get_flash", user_id="alice").status_code == 400
    for name in ("memory_query", "copilot_get_daily_brief", "copilot_status", "copilot_scan_watchlist"):
        assert public(name).status_code == 403
    monkeypatch.setattr(mcp_server.MarketDossierService, "build_dossier", lambda self, symbol, *_: {"symbol":symbol})
    assert public("copilot_get_stock_dossiers", symbols="510300").json()["dossiers"][0]["saved_thesis_card"] is None
    assert "error" in public("copilot_get_intraday_pulse", symbols="ALL").json()
    assert "error" in public("copilot_get_stock_dossiers", include_web_search=True, symbols="510300").json()
    assert not pilot.users.exists() and not (pilot.users.parent / "memory-users").exists()
    with sqlite3.connect(pilot.users.parent / "auth.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM wx_contacts").fetchone() == (0,)


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_two_full_workspaces_keep_their_own_ledger_memory_and_revocation(pilot):
    from test_openclaw import key
    from uuid import uuid4
    import time

    c = pilot.client
    def lookup():
        return c.post("/weixin/contact?lookup=workspace", headers={"Authorization": "Bearer " + key("enroll")},
                      json={"account":"bob-bot", "sender":"bob"}).json()

    assert lookup() == {}
    connect(pilot)
    assert enroll(c).json() == lookup() != {}
    _, grant = login(c, "bob", friend_dm, bridge="bob-wx", gateway_port=31941, scope="workspace")
    bob = grant["access_token"]
    def other(name, **kwargs):
        return request(c, "bob", bob, name, **kwargs).json()["result"]["structuredContent"]

    def reply(text):
        return c.post("/weixin", headers={"Authorization":"Bearer " + key("bob-wx"),
            "X-Stock-Access-SHA256":mobile_ledger.digest(bob), "X-Stock-Guided":"1"}, json=dict(
                kind="direct", account="bob-bot", sender="bob", text=text,
                timestamp=int(time.time()), event=str(uuid4()))).json()

    assert other("copilot_status")["user_id"] != call(pilot, "copilot_status")["user_id"]
    assert listed(c, "bob", bob) == listed(c, "alice", pilot.token)
    assert len(listed(c, "bob", bob)) == len(asyncio.run(mcp_server.mcp.list_tools()))
    assert other("memory_update_profile", notes="乙")["status"] == "saved"
    assert call(pilot, "memory_update_profile", notes="甲")["status"] == "saved"
    me = guided(pilot, pilot.phone(lambda text: guided(pilot, text)["text"]))
    friend = reply(pilot.phone(lambda text: reply(text)["text"], "other-code"))
    assert "无效" in reply("确认账本 " + me["action"])["text"]
    assert "无效" in guided(pilot, "确认账本 " + friend["action"])["text"]
    assert "已就绪" in reply("确认账本 " + friend["action"])["text"]
    assert "已就绪" in guided(pilot, "确认账本 " + me["action"])["text"]
    assert len(other("copilot_get_daily_brief")["accounts"]) == 1
    assert len(call(pilot, "copilot_get_daily_brief")["accounts"]) == 2
    assert other("memory_query")["investor_profile"]["notes"] == "乙"
    assert call(pilot, "memory_query")["investor_profile"]["notes"] == "甲"
    assert request(c, "alice", bob).status_code == request(c, "bob", pilot.token).status_code == 401
    revoke(pilot)
    assert request(c, "alice", pilot.token).status_code == 401
    assert other("copilot_connection")["state"] == "ready"


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_defer_broker_without_consent_survives_workspace_login_and_restart(pilot):
    from starlette.testclient import TestClient
    from stock_copilot.openclaw.investor import create_investor_app
    from test_openclaw import ORIGIN, key

    def guest(c, action="status", sender="alice"):
        return c.post("/weixin/public", headers={"Authorization":"Bearer " + key("enroll")}, json={
            "account":"one-bot", "sender":sender, "name":"copilot_connection", "arguments":{"action":action},
        }).json()

    assert guest(pilot.client, "defer") == {
        "state":"needs_workspace", "host_action":None, "broker_prompt_deferred":True}
    assert not pilot.calls and not pilot.users.exists()
    assert "broker_prompt_deferred" not in guest(pilot.client, sender="bob")
    with TestClient(create_investor_app(pilot.settings, 31940), base_url=ORIGIN) as fresh:
        assert guest(fresh)["broker_prompt_deferred"]
    connect(pilot)
    assert call(pilot, "copilot_connection") == {
        "state":"needs_broker", "host_action":None, "broker_prompt_deferred":True}
    status = call(pilot, "copilot_status")
    assert status["broker_prompt_deferred"] and "授权账本" not in status["text"]
    assert call(pilot, "memory_update_profile", notes="无持仓也能保存")["status"] == "saved"
    for sync in (False, True):
        partial = call(pilot, "copilot_get_daily_brief", sync_first=sync)
        assert "error" in partial and "combined_portfolio_overview" not in partial
        assert partial["persistent_memory"]["investor_profile"]["notes"] == "无持仓也能保存"
    assert call(pilot, "copilot_connection", action="connect_workspace")["host_action"] is None
    assert call(pilot, "copilot_connection", action="connect")["host_action"] == "connect_broker"
    assert not pilot.calls
    save_first(pilot)
    assert call(pilot, "copilot_connection")["state"] == "ready"
    db = next(pilot.users.glob("*/portfolio_ledger.db"))
    assert db.stat().st_mode & 0o777 == 0o600
    db.with_name("tzzb.json").unlink()
    result = call(pilot, "copilot_connection", action="connect")
    assert result["state"] == "unavailable" and result["host_action"] is None and not result["broker_available"]
    assert "phone" not in guided(pilot, "授权账本")
    db.unlink()
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE unrelated(id)")
    before = db.read_bytes()
    assert call(pilot, "copilot_connection")["state"] == "unavailable"
    assert not call(pilot, "copilot_status")["ready"] and db.read_bytes() == before


def test_defer_and_market_match_cli_and_mcp(sdk_remote, capsys, monkeypatch):
    from stock_copilot import context_builder

    def pulse(cache, targets, breadth, watch):
        assert targets == []
        return {"indices": {"000001.SH": {}}, "count":0}

    monkeypatch.setattr(context_builder, "intraday_pulse", pulse)
    key = KeyStore().issue()["api_key"]
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", key)
    expected = {"state":"needs_broker", "broker_prompt_deferred":True, "host_action":None}
    for remote in (False, True):
        if remote:
            monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")
        for argv in (["connection","defer"], ["connection","status"], ["pulse","MARKET"]):
            assert cli.dispatch(cli.build_parser().parse_args(argv)) == 0
            data = json.loads(capsys.readouterr().out)
            assert data == (expected if argv[0] == "connection" else pulse(None, [], True, False))
    with local_workspace(Credentials(key)):
        assert asyncio.run(mcp_server.mcp.call_tool("copilot_connection", {})).structured_content == expected
    with local_workspace(Credentials()):
        assert "broker_prompt_deferred" not in mcp_server.copilot_connection()

@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_workspace_without_mobile_service(pilot):
    from starlette.testclient import TestClient
    from stock_copilot.openclaw.investor import create_investor_app
    from test_openclaw import ORIGIN, key

    settings = pilot.settings.model_copy(update={"mobile": None})
    with TestClient(create_investor_app(settings, 31940), base_url=ORIGIN) as client:
        def guest(action):
            return client.post("/weixin/public", headers={"Authorization":"Bearer " + key("enroll")}, json={
                "account":"one-bot", "sender":"alice", "name":"copilot_connection", "arguments":{"action":action},
            }).json()

        assert guest("connect") == {"state":"needs_workspace", "broker_available":False, "host_action":None}
        assert guest("defer")["broker_prompt_deferred"]
        assert guest("connect_workspace")["host_action"] == "connect_workspace"
        pilot.client = client
        connect(pilot)
        assert call(pilot, "copilot_connection", action="connect") == {
            "state":"unavailable", "broker_prompt_deferred":True, "broker_available":False, "host_action":None}
        assert call(pilot, "memory_update_profile", notes="未部署")["status"] == "saved"
        assert not pilot.calls


@pytest.mark.parametrize("outcome", ["same", "replace", "cancel", "reconnect", "credentials", "accounts",
                                    "network", "write", "expired"])
@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_workspace_broker_renewal_only_replaces_confirmed_credentials(pilot, outcome, monkeypatch):
    p = pilot
    connect(p)
    p.batch.accounts[0].account.account_key = "common:123456789"
    save_first(p)
    assert call(p, "memory_update_profile", notes="保留记忆")["status"] == "saved"
    root, = p.users.iterdir()
    credentials = root / "tzzb.json"
    saved = {**json.loads(credentials.read_text()), "access_token": "old-secret", "expires_at": 0,
             "refresh_token": None}
    mobile_ledger.save_private_json(credentials, saved)
    before = credentials.read_bytes()
    assert call(p, "copilot_sync_portfolio")["status"] == "failed"
    status = call(p, "copilot_status")
    assert status["workspace_access"] and not status["ready"] and status["stale"]
    assert status["broker_auth"] == "needs_reauthorization"
    assert "old-secret" not in json.dumps(status)
    assert call(p, "copilot_connection")["host_action"] is None
    assert call(p, "copilot_connection", action="connect") == {
        "state": "needs_reauthorization", "host_action": "connect_broker"}
    assert "https://" not in p.dm("授权账本")
    if outcome == "replace":
        p.batch.accounts[0].account.account_key = "common:987654321"
    if outcome == "network":
        p.fault = "query"
    phrase = p.phone(lambda text: guided(p, text)["text"])
    assert call(p, "copilot_connection")["state"] == "waiting_for_broker"
    card = guided(p, phrase)
    if outcome == "network":
        assert "action" not in card and "未保存" in card["text"]
    else:
        assert "仅更换" in card["text"] and card["action"] not in card["text"]
        assert "123456789" not in card["text"] and "987654321" not in card["text"]
        assert call(p, "copilot_connection")["state"] == "confirm_accounts"
        if outcome == "replace":
            assert "减少：普通尾号 6789" in card["text"] and "新增：普通尾号 4321" in card["text"]
        else:
            assert "账户与原账本一致" in card["text"]
        confirm = "确认账本 " + card["action"]
        if outcome == "cancel":
            assert "已取消" in guided(p, "取消账本")["text"]
        elif outcome == "reconnect":
            connect(p)
        elif outcome == "credentials":
            mobile_ledger.save_private_json(credentials, {**saved, "access_token": "updated-secret"})
            before = credentials.read_bytes()
        elif outcome == "accounts":
            p.batch.accounts[0].account.account_key = "common:87654321"
            db = LedgerDatabase(root / "portfolio_ledger.db")
            p.batch.accounts.append(p.batch.accounts[1].model_copy(deep=True))
            p.batch.accounts[-1].account.account_key = "common:123456789"
            db.save_batch(p.batch)
        elif outcome == "write":
            def fail(*args):
                raise OSError("private details")
            monkeypatch.setattr(mobile_ledger, "save_private_json", fail)
        elif outcome == "expired":
            monkeypatch.setattr(mobile_ledger, "time", type("Clock", (), {"monotonic": lambda: float("inf")}))
        reply = guided(p, confirm)["text"]
        assert "private" not in reply and "已更新" not in guided(p, confirm)["text"]
        assert ("已更新" in reply) == (outcome in ("same", "replace"))
    assert call(p, "memory_query")["investor_profile"]["notes"] == "保留记忆"
    original = call(p, "copilot_get_daily_brief")
    assert len(original["accounts"]) == (3 if outcome == "accounts" else 2)
    if outcome in ("same", "replace"):
        assert json.loads(credentials.read_text())["access_token"] == "private-token"
        assert original["stale"] and "123456789" in json.dumps(original)
        assert call(p, "copilot_status")["broker_auth"] == "saved"
        result = call(p, "copilot_sync_portfolio")
        if outcome == "replace":
            assert result["status"] == "partial" and "confirmation_token" not in result
            assert call(p, "copilot_connection")["state"] == "review_accounts"
        else:
            assert result["status"] == "complete"
    else:
        assert before == credentials.read_bytes()


def test_broker_status_across_cli_stdio_and_http(sdk_remote, capsys, monkeypatch):
    key = KeyStore().issue()["api_key"]
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", key)
    with local_workspace(Credentials(key)) as ws:
        mobile_ledger.save_private_json(ws.root / "tzzb.json", {"access_token": "secret", "expires_at": 0})
        expected = mcp_server.copilot_status()
        assert expected["broker_auth"] == "needs_reauthorization" and expected["status"] == "no_snapshot"
        assert "secret" not in json.dumps(expected)
        assert asyncio.run(mcp_server.mcp.call_tool("copilot_status", {})).structured_content == expected
    for remote in (False, True):
        if remote:
            monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")
        assert cli.dispatch(cli.build_parser().parse_args(["status"])) == 0
        assert json.loads(capsys.readouterr().out) == expected
        assert cli.dispatch(cli.build_parser().parse_args(["connection", "connect"])) == 0
        assert json.loads(capsys.readouterr().out) == {
            "state": "needs_reauthorization", "host_action": "connect_broker"}
