"""Read-only, offline portfolio sync tests with per-workspace synthetic accounts."""

import json
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from starlette.testclient import TestClient

from stock_copilot.auth import KeyStore, bind_workspace
from stock_copilot.cli import build_parser, dispatch
from stock_copilot.context_builder import CopilotContextService
from stock_copilot.http_server import create_http_app
from stock_copilot.mcp_server import (
    copilot_get_daily_brief,
    copilot_status,
    copilot_sync_portfolio,
)
from stock_copilot.models import (
    AccountSnapshot,
    BrokerAccount,
    PositionItem,
    SyncBatchResult,
)
from stock_copilot.sync import tzzb_adapter as adapter


def sample(ids="ab", *, days_ago=0, empty=False, truncated=False):
    now = datetime.now(adapter.CN_TZ) - timedelta(days=days_ago)
    day = now.date().isoformat()
    ts = now.isoformat(timespec="seconds")
    return SyncBatchResult(
        snapshot_date=day,
        queried_at=ts,
        accounts=[
            AccountSnapshot(
                snapshot_date=day,
                queried_at=ts,
                last_broker_sync_at=ts,
                account=BrokerAccount(account_key="common:" + uid, fund_key=uid, display_name=uid),
                total_asset=100,
                total_market_value=0 if empty else 100,
                cash_balance=100 if empty else 0,
                positions=[]
                if empty
                else [
                    PositionItem(
                        symbol="600001.SH",
                        code="600001",
                        name="测试",
                        shares=5 if truncated else 10,
                        current_price=10,
                        market_value=50 if truncated else 100,
                    )
                ],
            )
            for uid in ids
        ],
    )


@pytest.fixture
def feed(monkeypatch):
    state = {"calls": 0, "batch": sample()}

    async def fetch(token):
        state["calls"] += 1
        if isinstance(state["batch"], Exception):
            raise state["batch"]
        return state["batch"].model_copy(deep=True)

    monkeypatch.setattr(adapter, "access_token", lambda: ("fixture", False))
    monkeypatch.setattr(adapter, "_fetch", fetch)
    return state


@pytest.fixture
def user(monkeypatch):
    store = KeyStore()
    key = store.issue()["api_key"]
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", key)
    with bind_workspace(lambda: store.authenticate(key)):
        yield key


def snapshot_rows():
    with CopilotContextService().db._connect() as db:
        return [
            list(map(tuple, db.execute(f"SELECT * FROM {table} ORDER BY rowid")))
            for table in (
                "accounts",
                "daily_account_snapshots",
                "daily_position_snapshots",
                "trade_records",
            )
        ]


@pytest.mark.parametrize("ids", ["a", "ac"])
@pytest.mark.parametrize("days_ago", [0, 1])
def test_removed_or_swapped_accounts_need_exact_confirmation(user, feed, ids, days_ago):
    CopilotContextService().db.save_batch(sample(days_ago=days_ago))
    before = snapshot_rows()
    feed["batch"] = sample(ids)
    out = copilot_sync_portfolio()
    assert out["status"] == "partial" and out["error"] and out["stale"]
    assert out["missing_accounts"] == ["common:b"]
    assert out["added_accounts"] == (["common:c"] if ids == "ac" else [])
    assert out["last_success_at"] and snapshot_rows() == before
    cached = copilot_get_daily_brief()
    assert len(cached["accounts"]) == 2 and cached["status"] == "partial"
    assert cached["last_error"] == out["error"] and cached["stale"]
    assert copilot_status()["confirmation_token"] == out["confirmation_token"]
    feed["batch"] = sample("ad")
    retry = copilot_sync_portfolio(confirm_accounts=out["confirmation_token"])
    assert retry["status"] == "partial" and snapshot_rows() == before
    assert retry["confirmation_token"] != out["confirmation_token"]
    accepted = copilot_sync_portfolio(confirm_accounts=retry["confirmation_token"])
    assert accepted["status"] == "complete" and not accepted["stale"]
    assert sorted(a["account_key"] for a in accepted["accounts"]) == ["common:a", "common:d"]
    assert "confirmation_token" not in copilot_status()
    if days_ago:
        old = copilot_get_daily_brief(snapshot_date=sample(days_ago=1).snapshot_date)
        assert sorted(a["account_key"] for a in old["accounts"]) == ["common:a", "common:b"]


def test_integrity_and_failure_status_persist_without_changing_portfolio(user, feed):
    good = copilot_sync_portfolio()
    assert good["status"] == "complete"
    assert good["issues"] and good["last_broker_sync_at"]["common:a"]
    before = snapshot_rows()
    feed["batch"] = sample(truncated=True)
    partial = copilot_get_daily_brief(sync_first=True)
    assert partial["status"] == "partial" and "confirmation_token" not in partial
    assert any(i["code"] == "TOTAL_MV_MISMATCH" for i in partial["issues"])
    assert snapshot_rows() == before
    feed["batch"] = RuntimeError("secret-not-for-users")
    failure = copilot_sync_portfolio()
    assert failure["status"] == "failed" and failure["last_success_at"] == good["last_success_at"]
    assert failure["last_attempt_at"] and "secret-not-for-users" not in str(failure)
    assert snapshot_rows() == before
    cached = CopilotContextService().get_portfolio_context()
    assert cached["status"] == "failed" and cached["stale"] and cached["last_error"]
    feed["batch"] = sample("abc", empty=True)
    assert copilot_sync_portfolio()["status"] == "complete"
    assert len(copilot_get_daily_brief()["accounts"]) == 3
    assert not copilot_status().get("last_error")


def test_no_snapshot_differs_from_real_empty(user, feed, capsys):
    def cli(*args):
        rc = dispatch(build_parser().parse_args(args))
        return rc, json.loads(capsys.readouterr().out)

    assert copilot_status()["status"] == "no_snapshot"
    for args in (("brief",), ("dossier", "ALL")):
        rc, r = cli(*args)
        assert rc == 1 and r["status"] == "no_snapshot" and r["error"]
    feed["batch"] = sample(empty=True)
    rc, r = cli("sync", "--json")
    assert rc == 0 and r["status"] == "complete" and r["last_success_at"]
    rc, r = cli("dossier", "ALL")
    assert rc == 0 and r["status"] == "complete" and r["count"] == 0
    rc, r = cli("brief", "--date", "2001-01-01")
    assert rc == 1 and r["status"] == "no_snapshot"
    feed["batch"] = sample("a")
    rc, r = cli("sync", "--json")
    assert rc == 1 and r["status"] == "partial"
    rc, r = cli("sync", "--confirm-accounts", r["confirmation_token"], "--json")
    assert rc == 0 and r["status"] == "complete"


def rpc(client, key, name, **args):
    resp = client.post(
        "/mcp",
        headers={"Authorization": "Bearer " + key, "Accept": "application/json, text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        },
    )
    assert resp.status_code == 200
    return resp.json()["result"]


def test_bad_arguments_do_not_run_sync(user, feed):
    before = snapshot_rows()
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["sync", "--date", "2099-01-01"])
    assert exc.value.code == 2
    for argv in [
        ["brief", "--sync", "--date", "2001-01-01"],
        ["brief", "--sync", "--date", ""],
        ["dossier", "ALL", "--date", "2001-02-29"],
    ]:
        with pytest.raises(ValueError):
            dispatch(build_parser().parse_args(argv))
    with TestClient(create_http_app(), base_url="http://127.0.0.1:8000") as client:
        for tool, params in [
            ("copilot_sync_portfolio", {"snapshot_date": "2099-01-01"}),
            ("copilot_sync_portfolio", {"date": ""}),
            ("copilot_sync_portfolio", {"snapshot_date": None}),
            ("copilot_get_daily_brief", {"sync_first": True, "date": "2001-01-01"}),
            ("copilot_get_daily_brief", {"sync_first": True, "snapshot_date": "2026-01-01"}),
            ("copilot_get_daily_brief", {"sync_first": True, "snapshot_date": ""}),
            ("copilot_get_daily_brief", {"sync_first": True, "snapshot_date": None}),
            ("copilot_get_daily_brief", {"snapshot_date": "2001-02-29"}),
            ("copilot_get_stock_dossiers", {"snapshot_date": "bad"}),
        ]:
            r = rpc(client, user, tool, **params)
            assert r.get("isError") or r.get("structuredContent", {}).get("error")
    assert not feed["calls"] and snapshot_rows() == before
    assert copilot_status()["status"] == "no_snapshot"


def test_workspace_cannot_confirm_another_workspaces_change(user, feed):
    other = KeyStore().issue()["api_key"]
    with TestClient(create_http_app(), base_url="http://127.0.0.1:8000") as client:

        def sync(key, **kw):
            return rpc(client, key, "copilot_sync_portfolio", **kw)["structuredContent"]

        for key in (user, other):
            assert sync(key)["status"] == "complete"
        feed["batch"] = sample("a")
        first = sync(user)
        assert rpc(client, other, "copilot_status")["structuredContent"]["status"] == "complete"
        second = sync(other)
        assert sync(other, confirm_accounts=first["confirmation_token"])["status"] == "partial"
        assert sync(user, confirm_accounts=first["confirmation_token"])["status"] == "complete"
        assert second["confirmation_token"] != first["confirmation_token"]
        assert (
            len(rpc(client, other, "copilot_get_daily_brief")["structuredContent"]["accounts"]) == 2
        )


def test_baseline_without_report_and_one_use_confirmation(user, feed):
    db = CopilotContextService().db
    batch = sample(days_ago=1)
    batch.accounts[1].last_broker_sync_at = None
    db.save_batch(batch)
    with db._connect() as conn:
        conn.execute("DELETE FROM sync_state")
    # An account without a reported broker timestamp still belongs to the baseline.
    assert copilot_status()["last_broker_sync_at"]["common:b"] is None
    feed["batch"] = sample("a")
    change = copilot_sync_portfolio()
    assert change["missing_accounts"] == ["common:b"]
    token = change["confirmation_token"]
    assert copilot_sync_portfolio(confirm_accounts=token)["status"] == "complete"
    before = snapshot_rows()
    assert copilot_sync_portfolio(confirm_accounts=token)["status"] == "failed"
    assert snapshot_rows() == before


def test_write_error_rolls_back_entire_day_and_records_failure(user, feed):
    assert copilot_sync_portfolio()["status"] == "complete"
    before = snapshot_rows()
    # Fail after writing the first account and deleting the prior snapshot.
    feed["batch"].accounts[0].account.display_name = "changed"
    second = feed["batch"].accounts[1]
    second.positions.append(second.positions[0].model_copy())
    second.total_market_value = Decimal("200")
    failure = copilot_sync_portfolio()
    assert failure["status"] == "failed" and "写入失败" in failure["error"]
    assert snapshot_rows() == before and copilot_status()["stale"]


def test_invalid_position_and_empty_nonzero_are_not_accepted(user, feed):
    feed["batch"] = sample("a")
    account = feed["batch"].accounts[0]
    account.total_market_value = Decimal("102")
    account.positions[0].current_price = Decimal("10.10")
    assert copilot_sync_portfolio()["status"] == "complete"  # Both rounding limits.
    before = snapshot_rows()
    account.positions[0].current_price = Decimal("10.11")
    r = copilot_sync_portfolio()
    assert r["status"] == "partial" and any(
        i["code"] == "POSITION_MV_MISMATCH" for i in r["issues"]
    )
    account.positions = []
    account.total_market_value = Decimal("0.01")
    assert copilot_sync_portfolio()["status"] == "partial"
    assert snapshot_rows() == before


def test_wrapped_upstream_error_keeps_only_safe_message(user, feed):
    feed["batch"] = ExceptionGroup(
        "private", [ExceptionGroup("private", [adapter.BrokerError("流水分页异常")])]
    )
    error = copilot_sync_portfolio()
    assert error["status"] == "failed" and error["last_success_at"] is None
    assert error["error"] == "流水分页异常" and "private" not in str(error)
    assert copilot_get_daily_brief()["last_error"] == error["error"]


def test_older_batch_cannot_reset_latest_baseline(user, feed):
    assert copilot_sync_portfolio()["status"] == "complete"
    before = snapshot_rows()
    feed["batch"] = sample("abc", days_ago=1)
    assert copilot_sync_portfolio()["status"] == "failed"
    assert snapshot_rows() == before


def test_remote_cli_sync_and_confirm_through_sdk(user, feed, sdk_remote, monkeypatch, capsys):
    monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")

    def cli(*args):
        rc = dispatch(build_parser().parse_args(args))
        return rc, json.loads(capsys.readouterr().out)

    assert cli("dossier", "ALL")[0] == 1
    assert cli("brief", "--sync")[1]["status"] == "complete"
    feed["batch"] = sample("a", empty=True)
    rc, report = cli("sync")
    assert rc == 1 and report["status"] == "partial"
    assert cli("brief")[1]["stale"] and cli("status")[1]["missing_accounts"] == ["common:b"]
    rc, accepted = cli("sync", "--confirm-accounts", report["confirmation_token"])
    assert rc == 0 and accepted["status"] == "complete"
    assert cli("dossier", "ALL")[1]["count"] == 0 and feed["calls"] == 3


def test_historical_brief_uses_selected_snapshot_broker_times(user):
    svc = CopilotContextService()
    old = sample("a", days_ago=5)
    svc.db.save_batch(old)
    svc.db.save_batch(sample("ab"))
    history = svc.get_portfolio_context(snapshot_date=old.snapshot_date)
    assert set(history["broker_age_seconds"]) == {"common:a"}
    assert history["broker_age_seconds"]["common:a"] >= 5 * 86400
    assert history["broker_warnings"][0]["account_key"] == "common:a"
    assert not history["positions_recent"] and not history["sellable_verified"]
    current = svc.get_portfolio_context()
    assert current["broker_warnings"] == [] and current["positions_recent"]
