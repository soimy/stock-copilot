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
from test_mobile_ledger import CONTACTS, enroll, friend_dm, guided, onboard_portfolio, pilot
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
    with sqlite3.connect(p.users.parent / "auth.sqlite3") as db:
        assert not db.execute("SELECT * FROM wx_memory UNION ALL SELECT actor,family,epoch,expires,enabled FROM wx_portfolio").fetchall()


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
                        "today_cleared_positions", "today_trades_summary", "last_broker_sync_at"):
            assert data[section] == expected[section]
    assert call(p, "copilot_get_daily_brief", snapshot_date=p.batch.snapshot_date)["status"] == "complete"
    assert "error" in call(p, "copilot_sync_portfolio", confirm_accounts="guess")


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_one_connection_grants_full_registry_after_broker(pilot, monkeypatch):
    p = pilot
    monkeypatch.setattr(mcp_server.MarketDossierService, "build_dossier",
                        lambda self, symbol, *_: {"symbol":symbol})
    def dossier(**options):
        return call(p, "copilot_get_stock_dossiers", symbols="510300", **options)

    connect(p)
    assert "error" in call(p, "copilot_get_intraday_pulse")
    assert "error" in call(p, "copilot_get_stock_dossiers")
    assert "error" in dossier(include_web_search=True)
    assert dossier()["dossiers"][0]["user_position_context"] is None
    assert not p.users.exists() and not (p.users.parent / "memory-users").exists()
    assert not call(p, "copilot_status")["ready"]
    save_first(p)
    assert call(p, "copilot_status")["ready"]
    full = listed(p.client, "alice", p.token)
    assert full.keys() == {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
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
    assert call(p, "copilot_list_watch_plans")["plans"] == []


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_legacy_grant_never_upgrades_by_refresh_and_preserves_memory(pilot):
    p = pilot
    assert "已开启" in p.dm("确认记忆 " + guided(p, "开启记忆")["memoryAction"])
    assert "已更新" in p.dm("偏好 原有偏好")
    onboard_portfolio(p)
    assert not call(p, "copilot_status")["workspace_access"]
    assert "memory_query" not in listed(p.client, "alice", p.token)
    cid, grant = connect(p)
    assert call(p, "memory_query")["investor_profile"]["notes"] == "原有偏好"
    assert call(p, "copilot_get_daily_brief")["status"] == "complete"
    from test_openclaw import RESOURCE
    res = p.client.post("/token", headers=proof("alice"), data={
        "client_id":cid, "grant_type":"refresh_token", "resource":RESOURCE,
        "refresh_token":grant["refresh_token"], "scope":"workspace"})
    assert res.status_code == 200
    p.token = res.json()["access_token"]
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
        raise PermissionError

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
    assert not p.calls and not p.users.exists()
    phone = p.phone(lambda text: guided(p, text)["text"])
    assert ask("connect") == {"state": "waiting_for_broker", "host_action": None}
    assert ask("cancel")["host_action"] == "cancel"
    assert "已取消" in guided(p, "取消账本")["text"]
    assert ask()["state"] == "needs_broker" and not p.users.exists()
    assert not guided(p, phone).get("action")
    card = guided(p, p.phone(lambda text: guided(p, text)["text"]))
    assert ask() == {"state": "confirm_accounts", "host_action": None}
    assert not p.users.exists()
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
