"""Exercise the same watch plan through CLI, stdio MCP and stateless HTTP MCP."""

import json
import sys
from contextlib import asynccontextmanager
from io import StringIO
from unittest.mock import Mock

import anyio
import pytest
from mcp import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from stock_copilot import cli
from stock_copilot.auth import AuthError, Credentials, KeyStore, local_workspace
from stock_copilot.watch import store
from test_watch_engine import START, example, quote


@pytest.fixture(autouse=True)
def synthetic(monkeypatch):
    monkeypatch.setattr(store, "now", lambda: START)
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: quote(START) for s in needs})


def invoke(*args):
    return cli.dispatch(cli.build_parser().parse_args(["watchlist", *args]))


@pytest.fixture
def command(monkeypatch, capsys):
    def run(*args, **payload):
        if payload:
            monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(payload)))
        assert invoke(*args) == 0
        return json.loads(capsys.readouterr().out)
    return run


@pytest.mark.parametrize("remote", [False, True])
def test_preview_exposes_direct_alert_scope_without_enabling(command, remote, sdk_remote, monkeypatch):
    if remote:
        monkeypatch.setenv("STOCK_COPILOT_API_KEY", KeyStore().issue()["api_key"])
        monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")
    monkeypatch.setattr(store.market, "fetch", lambda needs: pytest.fail("unexpected market fetch"))
    plan = dict(example(), symbol="sh600001", summary="放量突破时直推")
    direct = {"when": {"gt": ["quote.price", 11]}, "to": "done", "notify": "opportunity"}
    plan["states"]["seek"]["transitions"].insert(0, direct)
    plan["states"]["cooldown"]["transitions"] = [direct]
    result = command("preview", "--stdin", plan=plan)
    assert result["plan"]["symbol"] == "600001.SH" and not result["expired"]
    assert result["review_states"] == ["review"] and result["terminal_states"] == ["done"]
    assert result["scan_fields"]["review"] == ["quote.price"]  # Guard only while pending.
    assert "minute.volume_5m_vs_prior" in result["scan_fields"]["confirm"]
    alert, = result["stage_notifications"]
    assert set(alert["states"]) == {"seek", "cooldown"}
    assert alert["when"] == direct["when"] and alert["fields"] == ["quote.price"]
    assert set(alert["warnings"]) == {"stage_limited", "check_volume"}
    assert result["plan"]["guards"] == plan["guards"]
    assert not command("list")["plans"] and not command("events")["events"]
    with pytest.raises(ValueError, match="计划有效期"):
        command("preview", "--stdin", plan=dict(plan, valid_until=plan["valid_from"]))
    with pytest.raises(ValueError):
        command("preview", "--stdin", plan=plan, user_id="other")


@pytest.mark.parametrize("remote", [False, True])
def test_automation_needs_trusted_host(command, remote, sdk_remote, monkeypatch):
    if remote:
        monkeypatch.setenv("STOCK_COPILOT_API_KEY", KeyStore().issue()["api_key"])
        monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")
    status = command("automation")
    assert status["state"] == "unavailable" and status["host_action"] is None
    assert status == command("list")["automation"] == command("automation", "enable") == command("automation", "disable")


@pytest.mark.parametrize("remote", [False, True])
def test_cli_lifecycle_and_review(command, remote, sdk_remote, monkeypatch):
    if remote:
        monkeypatch.setenv("STOCK_COPILOT_API_KEY", KeyStore().issue()["api_key"])
        monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")
    created = command("put", "--stdin", request_id="new", plan=example())
    pid = created["plan_id"]
    assert command("list", "--plan-id", pid)["plans"] == [created]
    assert command("pause", "--plan-id", pid, "--revision", "1")["status"] == "paused"
    assert command("resume", "--plan-id", pid, "--revision", "1")["status"] == "active"
    updated = command("put", "--stdin", request_id="edit", plan=dict(example(), initial="review"),
                      plan_id=pid, revision=1)
    assert updated["revision"] == 2
    summary = command("run", "--once")
    event, = summary["events"]
    assert summary["scanned"] == 1 and event["type"] == "review.requested"
    answer = command("resolve", "--stdin", event_id=event["event_id"], revision=2,
                     result="CONFIRMED", rationale="合成证据")
    alert, = answer["events"]
    assert alert["reason"] == "opportunity"
    history = command("events", "--limit", "1")
    assert history["has_more"] and not history["events"][0]["active"]
    assert history["events"][0]["resolution"] == answer["resolution"]
    assert answer["resolution"]["effective_result"] == "CONFIRMED"
    data = command("list")
    assert data["scan_stats"]["last_duration_ms"] == summary["duration_ms"]
    assert data["scan_stats"]["first_scan_at"] == START.isoformat()
    assert data["scan_stats"]["max_scan_gap_seconds"] is None
    assert data["plans"][0]["max_consecutive_missing"] == 0
    assert data["scan_stats"]["rounds"] == data["plans"][0]["scan_count"] == 1
    page = command("events", "--after", str(history["next_cursor"]))
    assert page["events"] == [dict(alert, active=True, inactive_reason=None)]
    assert command("cancel", "--plan-id", pid, "--revision", "2")["status"] == "cancelled"
    with pytest.raises(ValueError, match="当前状态"):
        command("resume", "--plan-id", pid, "--revision", "2")
    if remote:
        with local_workspace(Credentials()):
            assert not store.plans()["plans"]


def test_stdio_sdk_rejects_overrides_and_shares_personal_workspace(monkeypatch, command):
    created = command("put", "--stdin", request_id="new", plan=dict(example(), initial="review"))

    async def client(streams):
        async with ClientSession(*streams) as session:
            await session.initialize()
            tools = {t.name: t for t in (await session.list_tools()).tools}
            for name in ("preview_watch_plan", "put_watch_plan", "list_watch_plans", "control_watch_plan",
                         "scan_watchlist", "get_watch_events", "resolve_watch_review"):
                assert tools["copilot_" + name].input_schema["additionalProperties"] is False
            preview = await session.call_tool("copilot_preview_watch_plan", {"plan": example()})
            assert preview.structured_content["plan"] == example()
            assert (await session.call_tool("copilot_preview_watch_plan", {"plan": "{}"})).is_error
            result = await session.call_tool("copilot_list_watch_plans", {})
            assert result.structured_content["plans"] == [created]
            automation = await session.call_tool("copilot_watch_automation", {"action":"enable"})
            assert automation.structured_content == result.structured_content["automation"]
            assert automation.structured_content["state"] == "unavailable"
            assert (await session.call_tool("copilot_watch_automation", {"token":"other"})).is_error
            for key in ("user_id", "workspace", "webhook_url", "key"):
                assert (await session.call_tool("copilot_scan_watchlist", {key: "x"})).is_error
            invalid = dict(plan_id=created["plan_id"], revision=True, action="pause")
            assert (await session.call_tool("copilot_control_watch_plan", invalid)).is_error
            result = await session.call_tool("copilot_scan_watchlist", {})
            data = await session.call_tool("copilot_list_watch_plans", {})
            assert data.structured_content["scan_stats"]["last_duration_ms"] == result.structured_content["duration_ms"]
            assert data.structured_content["scan_stats"]["first_scan_at"] == START.isoformat()
            assert data.structured_content["plans"][0]["last_missing_at"] is None
            event, = result.structured_content["events"]
            assert event["type"] == "review.requested"
            answer = await session.call_tool("copilot_resolve_watch_review", {
                "event_id": event["event_id"], "revision": 1, "result": "WAIT", "rationale": "ok"})
            history = await session.call_tool("copilot_get_watch_events", {})
            audit = history.structured_content["events"][0]["resolution"]
            assert audit == answer.structured_content["resolution"] and audit["effective_result"] == "WAIT"

    @asynccontextmanager
    async def streams():
        async with create_client_server_memory_streams() as (peer, server):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(client, peer)
                yield server

    monkeypatch.setattr("mcp.server.mcpserver.server.stdio_server", streams)
    assert cli.dispatch(cli.build_parser().parse_args(["--personal", "mcp"])) == 0
    assert command("events")["events"][0]["plan_id"] == created["plan_id"]


def test_reject_unknown_stdin_fields_and_invalid_polling(command):
    for key in ("workspace", "user_id", "webhook_url", "api_key", "tool", "cred"):
        with pytest.raises(ValueError):
            command("put", "--stdin", request_id="new", plan=example(), **{key: "x"})
    with pytest.raises(ValueError):
        command("resolve", "--stdin", event_id="missing")
    with pytest.raises(ValueError):
        invoke("run", "--interval", "11")
    with pytest.raises(ValueError):
        invoke("run", "--after", "-1")
    assert not command("list")["plans"]


def test_jsonl_skips_prior_events_and_picks_up_external_resolution(monkeypatch, capsys):
    with local_workspace(Credentials()):
        store.put("new", dict(example(), initial="review"))
        request, = store.scan()["events"]

    notifications = []
    def between_scans(seconds):
        assert seconds == 12
        if notifications:
            raise KeyboardInterrupt
        assert capsys.readouterr().out == ""
        with local_workspace(Credentials()):
            result = store.resolve(request["event_id"], 1, "CONFIRMED", "合成证据")
            notifications.extend(result["events"])

    monkeypatch.setattr(cli.time, "sleep", between_scans)
    with pytest.raises(KeyboardInterrupt):
        invoke("run", "--interval", "12")
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == notifications
    with pytest.raises(KeyboardInterrupt):
        invoke("run", "--interval", "12", "--after", "0")
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == notifications


def test_remote_loop_pages_cursors_and_stops_on_revocation(monkeypatch, capsys, sdk_remote):
    keys = KeyStore()
    user = keys.issue()
    keys.issue()
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", user["api_key"])
    monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")
    with local_workspace(Credentials(user["api_key"])):
        for i in range(2):
            store.put(str(i), dict(example(), initial="review"))
    original = store.events
    pages = Mock(side_effect=lambda after, limit: original(after, 1))
    monkeypatch.setattr(store, "events", pages)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: keys.revoke(user["user_id"]))
    with pytest.raises(AuthError):
        invoke("run", "--interval", "12")
    assert [json.loads(line)["cursor"] for line in capsys.readouterr().out.splitlines()] == [1, 2]
    assert pages.call_count == 2


def test_quiet_loop_skips_event_query(monkeypatch, capsys):
    monkeypatch.setattr(store, "events", lambda *a, **kw: pytest.fail("unnecessary event query"))
    monkeypatch.setattr(cli.time, "sleep", Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        invoke("run", "--interval", "12")
    assert not capsys.readouterr().out


def test_http_revocation_during_fetch_discards_event(command, monkeypatch, sdk_remote):
    keys = KeyStore()
    user = keys.issue()
    keys.issue()
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", user["api_key"])
    monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")
    command("put", "--stdin", request_id="new", plan=example())

    def revoke(needs):
        keys.revoke(user["user_id"])
        return {s: quote(START, 9) for s in needs}

    monkeypatch.setattr(store.market, "fetch", revoke)
    with pytest.raises(AuthError):
        invoke("run", "--once")
    rotated = keys.issue(rotate=user["user_id"])
    with local_workspace(Credentials(rotated["api_key"])):
        assert store.events()["events"] == []


def test_mcp_rejects_stringified_plan_and_null_revision(sdk_remote):
    from stock_copilot.remote import call
    cred = Credentials(KeyStore().issue()["api_key"], "http://127.0.0.1:8000/mcp")
    for params in ({"plan": json.dumps(example())},
                   {"plan": example(), "plan_id": "null", "revision": "null"}):
        with pytest.raises(AuthError):
            call(cred, "copilot_put_watch_plan", request_id="bad", **params)
    with pytest.raises(AuthError):
        call(cred, "copilot_list_watch_plans", plan_id="  null")
    assert not call(cred, "copilot_list_watch_plans")["plans"]


def test_remote_plan_validation_reports_business_error(command, monkeypatch, sdk_remote):
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", KeyStore().issue()["api_key"])
    monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")
    created = command("put", "--stdin", request_id="new", plan=example())
    with pytest.raises(ValueError, match="计划版本"):
        command("pause", "--plan-id", created["plan_id"], "--revision", "2")
    with pytest.raises(ValueError, match="计划有效期"):
        command("put", "--stdin", request_id="bad", plan=dict(example(), valid_until=example()["valid_from"]))


@pytest.mark.parametrize("remote", [False, True])
def test_calendar_unknown_warns_once_per_outage_without_polluting_jsonl(remote, sdk_remote, monkeypatch, capsys):
    from stock_copilot.market import session
    if remote:
        monkeypatch.setenv("STOCK_COPILOT_API_KEY", KeyStore().issue()["api_key"])
        monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")
    days = []
    monkeypatch.setattr(session, "trading_days", lambda: days)
    phases = iter([[], [START.strftime("%Y%m%d")], [], None])
    def next_tick(seconds):
        new_days = next(phases)
        if new_days is None:
            raise KeyboardInterrupt
        days[:] = new_days
    monkeypatch.setattr(cli.time, "sleep", next_tick)
    with pytest.raises(KeyboardInterrupt):
        invoke("run", "--interval", "12")
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err.count("CALENDAR_UNKNOWN") == 2
