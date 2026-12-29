"""Regression tests using temporary keys and synthetic data, without any broker/network access."""

from __future__ import annotations

import io
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
from starlette.testclient import TestClient

from stock_copilot.auth import (
    AuthError,
    KeyStore,
    bind_workspace,
    credential_file,
    save_private_json,
    workspace,
)
from stock_copilot.cli import build_parser, dispatch
from stock_copilot.context_builder import CopilotContextService
from stock_copilot.http_server import create_http_app
from stock_copilot.market.dossier import canonical_symbol
from stock_copilot.mcp_server import copilot_status, memory_query
from stock_copilot.memory.store import MemoryStore
from stock_copilot.models import AccountSnapshot, BrokerAccount, SyncBatchResult
from stock_copilot.remote import validate_url
from stock_copilot.sync.oauth import access_token, token_path


def invoke(*args: str):
    return dispatch(build_parser().parse_args(args))


def test_no_implicit_workspace_in_library_or_http():
    store = KeyStore()
    with pytest.raises(AuthError):
        create_http_app()
    with pytest.raises(AuthError):
        MemoryStore()
    key = store.issue()
    assert key["api_key"].encode() not in store.path.read_bytes()
    with bind_workspace(lambda: store.authenticate(key["api_key"])):
        assert not memory_query()["investor_profile"]["notes"]
        store.revoke(key["user_id"])
        with pytest.raises(AuthError):
            memory_query()
    with pytest.raises(AuthError):
        create_http_app()
    with pytest.raises(AuthError):
        copilot_status()
    with pytest.raises(SystemExit):
        invoke("auth", "create-key", "--existing")


def test_cli_login_switch_logout_and_rotate(capsys, monkeypatch):
    invoke("auth", "create-key")
    a = json.loads(capsys.readouterr().out)
    b = KeyStore().issue()
    monkeypatch.setattr(sys, "stdin", io.StringIO(a["api_key"] + "\n"))
    invoke("auth", "login", "--stdin")
    assert credential_file().stat().st_mode & 0o077 == 0
    assert a["api_key"] not in capsys.readouterr().out
    invoke("memory", "set-profile", "--data", '{"notes": "first"}')
    invoke("auth", "list")
    assert a["api_key"] not in capsys.readouterr().out
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", b["api_key"])
    invoke("memory", "show")
    assert "first" not in capsys.readouterr().out
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", "invalid")
    with pytest.raises(AuthError):
        invoke("status")
    monkeypatch.delenv("STOCK_COPILOT_API_KEY")
    invoke("auth", "rotate", a["user_id"])
    replacement = json.loads(capsys.readouterr().out)
    with pytest.raises(AuthError):
        invoke("auth", "whoami")
    monkeypatch.setattr(sys, "stdin", io.StringIO(replacement["api_key"]))
    invoke("auth", "login", "--stdin")
    invoke("memory", "show")
    assert "first" in capsys.readouterr().out
    invoke("auth", "logout")
    assert not credential_file().exists()
    capsys.readouterr()
    invoke("status")
    assert json.loads(capsys.readouterr().out)["mode"] == "personal"
    invoke("memory", "show")
    assert "first" not in capsys.readouterr().out


def test_all_storage_and_worker_caches_are_private(monkeypatch, tmp_path):
    monkeypatch.setenv("STOCK_COPILOT_MEMORY_DIR", str(tmp_path / "shared"))
    store = KeyStore()
    users = [store.issue(), store.issue()]

    def write(user, amount):
        with bind_workspace(lambda: store.authenticate(user["api_key"])):
            svc = CopilotContextService()
            assert not token_path().exists()
            save_private_json(token_path(), {"access_token": str(amount), "expires_at": None})
            svc.db.save_batch(
                SyncBatchResult(
                    snapshot_date="2026-12-16",
                    queried_at="2026-12-16",
                    accounts=[
                        AccountSnapshot(
                            account=BrokerAccount(account_key="common:1"),
                            snapshot_date="2026-12-16",
                            queried_at="2026-12-16",
                            total_asset=amount,
                        )
                    ],
                )
            )
            svc.memory.upsert_thesis({"symbol": "600001", "name": str(amount)})
            svc.memory.record_turn(
                {
                    "turn_id": "same",
                    "user_input_summary": str(amount),
                    "discussion_and_rationale": "隔离测试",
                }
            )
            svc.market.web_search._bump_usage("cache_hits")
            for prefix in ("cold_news_ann_", "cold_news_STOCK_", "cold_fund_"):
                (svc.market.cache_dir / f"{prefix}600001.SH.json").write_text("{}")
            path = svc.market._cache_path("600001.SH")
            path.write_text(json.dumps({"marker": amount, "_started_ns": time.time_ns(),
                                        "quote": {"as_of": datetime.now().astimezone().isoformat()}}))
            return token_path()

    with ThreadPoolExecutor(max_workers=2) as pool:
        profiles = list(pool.map(write, users, [10, 20]))
    assert profiles[0] != profiles[1]
    for user, amount in zip(users, [10, 20]):
        with bind_workspace(lambda: store.authenticate(user["api_key"])):
            ws = workspace()
            assert access_token() == (str(amount), False)
            svc = CopilotContextService()
            brief = svc.get_portfolio_context()
            assert brief["combined_portfolio_overview"]["total_asset_cny"] == amount
            assert svc.memory.get_thesis("600001").name == str(amount)
            assert svc.memory.query_journal(keyword="隔离测试")[0].user_input_summary == str(amount)
            assert svc.market.web_search.get_usage_stats()["cache_hits"] == 1
            assert svc.market.web_search.cache_dir.parent == ws.root
            assert (
                svc.get_stock_dossiers(["600001"])["dossiers"][0]["market_4d_dossier"]["marker"]
                == amount
            )
            assert (ws.memory / "theses/600001.SH.md").exists()
            assert next((ws.memory / "journal").glob("*.md")).is_file()
            assert not svc.market.web_search.fetch_url_markdown("https://example.org")["ok"]
    assert not (tmp_path / "shared").exists()
    assert not (store.root / "portfolio_ledger.db").exists()


@pytest.mark.parametrize(
    "s", ["", "../a", "600001.SH/abc", "202001.OTHER", "/tmp/b", r"600000.SH\bad"]
)
def test_unsafe_symbols_rejected(s):
    with pytest.raises(ValueError):
        canonical_symbol(s)


def test_invalid_dates_and_remote_urls(monkeypatch):
    store = KeyStore()
    user = store.issue()
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", user["api_key"])
    with bind_workspace(lambda: store.authenticate(user["api_key"])):
        with pytest.raises(ValueError):
            MemoryStore().record_turn(
                {
                    "session_date": "../not-a-date",
                    "user_input_summary": "x",
                    "discussion_and_rationale": "x",
                }
            )
        with pytest.raises(ValueError):
            invoke("brief", "--sync", "--date", "2001-02-03")
        assert "error" in CopilotContextService().get_portfolio_context("2001-02-03")
    for url in (
        "http://example.org/mcp",
        "https://example.org/mcp?key=x",
        "https://key@example.org/mcp",
    ):
        with pytest.raises(AuthError):
            validate_url(url)


def rpc(client, headers, name="copilot_status", **params):
    return client.post(
        "/mcp",
        headers={"Accept": "application/json, text/event-stream", **headers},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": params},
        },
    )


def test_http_auth_is_per_request_and_not_overridable(monkeypatch, capsys):
    invoke("memory", "set-profile", "--data", '{"notes":"personal-only"}')
    capsys.readouterr()
    with pytest.raises(AuthError):
        create_http_app()
    store = KeyStore()
    a, b = store.issue(), store.issue()
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", a["api_key"])
    ah = {"Authorization": "Bearer " + a["api_key"]}
    bh = {"X-API-Key": b["api_key"]}
    with TestClient(create_http_app(), base_url="http://127.0.0.1:8000") as client:
        for bad in ({}, {"Authorization": "Bearer invalid"}, {**ah, **bh}):
            assert rpc(client, bad).status_code == 401
        assert client.get("/mcp").status_code == 401
        assert client.delete("/mcp").status_code == 401
        assert client.post("/mcp/broker", json={"action": "disconnect"}).status_code == 401
        assert rpc(client, {**bh, "Origin": "https://example.org"}).status_code == 403
        assert rpc(client, {**bh, "Host": "untrusted.test"}).status_code == 421
        status = rpc(client, ah).json()["result"]["structuredContent"]
        assert status["user_id"] == a["user_id"] and status["mode"] == "server"
        assert rpc(client, bh).json()["result"]["structuredContent"]["user_id"] == b["user_id"]

        def each(headers, marker):
            r = rpc(client, headers, "memory_update_profile", notes=marker)
            assert r.headers["cache-control"] == "no-store"
            assert "mcp-session-id" not in r.headers
            assert r.json()["result"]["structuredContent"]["investor_profile"]["notes"] == marker
            for _ in range(4):
                returned = rpc(client, headers, "memory_query").json()["result"]
                assert returned["structuredContent"]["investor_profile"]["notes"] == marker

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(each, [ah, bh], ["one", "two"]))
        rpc(client, bh, "memory_update_profile", user_id=a["user_id"], notes="attempt")
        rpc(client, bh, "memory_update_profile", user_id="personal", mode="personal", notes="bad")
        assert (
            rpc(client, ah, "memory_query").json()["result"]["structuredContent"][
                "investor_profile"
            ]["notes"]
            == "one"
        )
        store.revoke(a["user_id"])
        assert rpc(client, ah).status_code == 401
        assert rpc(client, bh).status_code == 200
    invoke("--personal", "memory", "show")
    assert json.loads(capsys.readouterr().out)["investor_profile"]["notes"] == "personal-only"


def test_remote_cli_via_sdk_and_stateless_http(monkeypatch, capsys, sdk_remote):
    store = KeyStore()
    user = store.issue()
    store.issue()  # keep one active key after revocation
    monkeypatch.setattr(sys, "stdin", io.StringIO(user["api_key"]))
    invoke("auth", "login", "--server", "http://127.0.0.1:8000/mcp", "--stdin")
    assert json.loads(capsys.readouterr().out)["user_id"] == user["user_id"]
    invoke("memory", "set-profile", "--data", '{"notes": "remote"}')
    capsys.readouterr()
    invoke("memory", "show")
    assert json.loads(capsys.readouterr().out)["investor_profile"]["notes"] == "remote"
    invoke("--personal", "memory", "set-profile", "--data", '{"notes":"local"}')
    capsys.readouterr()
    invoke("memory", "show")
    assert json.loads(capsys.readouterr().out)["investor_profile"]["notes"] == "remote"
    store.revoke(user["user_id"])
    with pytest.raises(AuthError):
        invoke("status")
    invoke("--personal", "memory", "show")
    assert json.loads(capsys.readouterr().out)["investor_profile"]["notes"] == "local"


def test_concurrent_updates_within_same_workspace():
    store = KeyStore()
    user = store.issue()
    ws = store.authenticate(user["api_key"])
    with bind_workspace(lambda: ws):
        MemoryStore()

    def record(i):
        with bind_workspace(lambda: ws):
            mem = MemoryStore()
            mem.update_profile({"account_strategies": {str(i): str(i)}})
            mem.record_turn(
                {
                    "user_input_summary": "same",
                    "discussion_and_rationale": str(i),
                    "created_at": "2026-12-16T15:00:00+08:00",
                    "decisions": [{"symbol": "600001", "trigger_condition": str(i)}],
                }
            )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(record, range(4)))
    with bind_workspace(lambda: ws):
        mem = MemoryStore()
        assert set(map(str, range(4))) <= mem.get_profile().account_strategies.keys()
        assert len(mem.query_journal()) == 4
        (journal,) = mem.journal_dir.glob("*.jsonl")
        assert len({json.loads(line)["turn_id"] for line in journal.read_text().splitlines()}) == 4
