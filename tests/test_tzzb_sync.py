"""Read-only MCP contracts using synthetic data. No calls to the investment service."""

import asyncio
import base64
import hashlib
import json
import threading
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

import httpx2
import pytest
from starlette.testclient import TestClient

from stock_copilot.auth import KeyStore, bind_workspace
from stock_copilot.context_builder import CopilotContextService
from stock_copilot.http_server import create_http_app
from stock_copilot.ledger_db import LedgerDatabase
from stock_copilot.models import SyncBatchResult
from stock_copilot.sync import oauth
from stock_copilot.sync import tzzb_adapter as tzzb
from stock_copilot.validator import finalize_batch_verification


class MockSession:
    """Synthetic JSON-in-text result, as emitted by the remote MCP."""

    async def call_tool(self, tool, params):
        assert params["fundKey"] == "1" and params["rzrqFundKey"] == params["manualId"] == ""
        match tool:
            case "queryStockPosition":
                body = {
                    "totalAsset": "120",
                    "availableFunds": "20",
                    "totalMarketValue": "100",
                    "holdings": [
                        {
                            "stockCode": "588200",
                            "stockName": "基金",
                            "holdQuantity": "100",
                            "costPrice": "",
                            "currentPrice": "1",
                            "marketValue": "100",
                            "holdProfit": "10",
                            "holdRate": "0.111",
                            "holdDays": "5",
                        },
                        {
                            "stockCode": "600001",
                            "stockName": "股票",
                            "holdQuantity": "0",
                            "currentPrice": "3",
                            "marketValue": "0",
                            "holdProfit": "-5",
                        },
                    ],
                }
            case "queryDayProfitSummary":
                body = {
                    "profitlossCode": {
                        "columns": ["code", "profitloss", "profitloss_rate"],
                        "rows": [["600001", "-3", "-0.02"]],
                    }
                }
            case "queryPnlSummary":
                body = {
                    "netValueTrend": [{"time": "20261216"}],
                    "totalProfitLoss": "10",
                    "totalReturnRate": "0.1",
                }
            case "queryMoneyHistory":
                assert params["startDate"] == params["endDate"] == "2026-12-16"
                body = {
                    "page": params["page"],
                    "maxPage": "2",
                    "list": [
                        {"opName": "转入"},
                        {
                            "stockCode": "600001",
                            "stockName": "股票",
                            "entryDate": "2026-12-16",
                            "opName": "卖出",
                            "entryCount": "-1",
                            "entryPrice": "3",
                            "feeTotal": "",
                        },
                    ],
                }
            case _:
                pytest.fail(tool)
        return SimpleNamespace(
            is_error=False,
            structured_content=None,
            content=[SimpleNamespace(type="text", text=json.dumps(body))],
        )


def sample():
    now = datetime(2026, 12, 16, 16, tzinfo=tzzb.CN_TZ)
    ((acc, _),) = tzzb.accounts({"fund_key": [{"id": "1", "name": "股票账户", "param": "fundKey"}]})
    snapshot = asyncio.run(tzzb._snapshot(MockSession(), acc, "2026-12-16 15:30:00", now))
    return finalize_batch_verification(
        SyncBatchResult(
            accounts=[snapshot], queried_at=now.isoformat(), snapshot_date=snapshot.snapshot_date
        )
    )


def test_normalization_and_paged_transactions():
    batch = sample()
    assert batch.passed_verification
    assert batch.source == "tzzb_mcp"
    (snap,) = batch.accounts
    assert snap.total_asset == batch.total_asset_cny == 120
    assert snap.cash_balance == batch.total_cash_cny == 20
    assert snap.daily_pnl_pct == 10
    assert snap.positions[0].symbol == "588200.SH"
    assert snap.positions[0].cost_price is None
    assert snap.positions[0].daily_pnl is None
    assert snap.positions[1].daily_pnl == -3
    assert snap.positions[1].is_cleared
    assert snap.holding_pnl == 10
    assert len(snap.today_trades) == 2
    assert snap.today_trades[0].trade_id != snap.today_trades[1].trade_id
    assert snap.today_trades[0].amount == Decimal("3")
    assert snap.today_trades[0].fee is None
    assert snap.today_trades[0].direction == "SELL"
    store = KeyStore()
    key = store.issue()
    with bind_workspace(lambda: store.authenticate(key["api_key"])):
        svc = CopilotContextService()
        svc.db.save_batch(batch)
        brief = svc.get_portfolio_context()
        (pos,) = brief["merged_active_holdings"]
        assert pos["weighted_cost_price"] is None and pos["daily_pnl"] is None
        assert brief["today_cleared_positions"][0]["realized_cumulative_pnl"] is None
        (tr,) = brief["today_trades_summary"]
        assert tr["transaction_count"] == 2 and tr["fee_total"] is None


def test_account_types_and_missing_account_list():
    accounts = tzzb.accounts(
        {
            "fund_key": [{"id": "1"}, {"id": "1"}],
            "rzrq_fund_key": [{"id": "2"}],
            "manual_id": [{"id": "3"}],
            "fund_id": [{"id": "4"}],
        }
    )
    assert [a.account_key for a, _ in accounts] == ["common:1", "rzrq:2", "manual:3"]
    with pytest.raises(oauth.BrokerError):
        tzzb.accounts({"fund_id": [{"id": "4"}]})
    with pytest.raises(oauth.BrokerError):
        tzzb.accounts({"fund_key": [{"id": "1", "param": "custId"}]})


def test_partial_or_failed_sync_cannot_erase_snapshot(monkeypatch):
    store = KeyStore()
    key = store.issue()
    with bind_workspace(lambda: store.authenticate(key["api_key"])):
        db = LedgerDatabase()
        batch = sample()
        second = batch.accounts[0].model_copy(deep=True)
        second.account.account_key = "common:2"
        second.today_trades = []
        batch.accounts.append(second)
        db.save_batch(batch)
        counts = db.get_summary_counts(batch.snapshot_date)
        assert counts["account_snapshots"] == 2
        batch.passed_verification = False
        with pytest.raises(ValueError):
            db.save_batch(batch)

        async def fail(token):
            raise ValueError("SECRET")

        monkeypatch.setattr(tzzb, "_fetch", fail)
        monkeypatch.setattr(tzzb, "access_token", lambda: ("test", False))
        with pytest.raises(oauth.BrokerError) as e:
            tzzb.sync_portfolio(db)
        assert "SECRET" not in str(e.value)
        assert db.get_summary_counts(batch.snapshot_date) == counts
        with pytest.raises(ValueError):
            db.save_batch(sample())
        assert db.get_summary_counts(batch.snapshot_date) == counts
        token = db.sync_status()["confirmation_token"]
        db.save_batch(sample(), confirm_accounts=token)
        assert db.get_summary_counts(batch.snapshot_date)["account_snapshots"] == 1


def test_mobile_registration_requires_exact_public_client(monkeypatch):
    redirect = "https://consent.example.org/broker/oauth/callback"
    metadata = dict(issuer=oauth.ORIGIN + "/", code_challenge_methods_supported=["S256"],
                    authorization_endpoint=oauth.ORIGIN + "/oauth2/authorize",
                    registration_endpoint=oauth.ORIGIN + "/oauth2/register",
                    token_endpoint=oauth.ORIGIN + "/oauth2/token",
                    response_types_supported=["code"], grant_types_supported=["refresh_token", "authorization_code"],
                    token_endpoint_auth_methods_supported=["none"])
    posts = []
    changes = {}

    def upstream(request):
        if request.method == "GET":
            assert str(request.url) == oauth.ORIGIN + "/.well-known/oauth-authorization-server"
            return httpx2.Response(200, json=discovery)
        assert str(request.url) == oauth.ORIGIN + "/oauth2/register"
        data = json.loads(request.content)
        posts.append(data)
        assert data["redirect_uris"] == [redirect] and "scope" not in data
        return httpx2.Response(201, json={**data, "client_id": "demo", **changes})

    client = httpx2.Client
    monkeypatch.setattr(oauth.httpx2, "Client", lambda **kw: client(transport=httpx2.MockTransport(upstream), **kw))
    discovery = metadata
    for bad in [redirect + "?x=1", redirect.replace("https:", "http:"), redirect.replace("consent", "user@consent")]:
        with pytest.raises(oauth.BrokerError):
            oauth.register_client(bad)
    for field in metadata:
        discovery = {**metadata, field: "unexpected"}
        with pytest.raises(oauth.BrokerError):
            oauth.register_client(redirect)
    assert not posts
    discovery = metadata
    for changes in [dict(redirect_uris=[]), dict(redirect_uris=[redirect + "/"]),
                    dict(redirect_uris=[redirect, "https://other.example.org/"]),
                    dict(token_endpoint_auth_method="client_secret_basic"), dict(client_secret="private"),
                    dict(response_types=["token"]), dict(scope="tools.read other"),
                    dict(grant_types=["authorization_code", "unexpected"])]:
        with pytest.raises(oauth.BrokerError) as exc:
            oauth.register_client(redirect)
        assert "private" not in str(exc.value)
    changes = dict(grant_types=["refresh_token", "authorization_code"])
    assert oauth.register_client(redirect) == "demo"


def test_oauth_loopback_and_registration(monkeypatch):
    def upstream(request):
        if request.url.path == "/.well-known/oauth-authorization-server":
            return httpx2.Response(
                200,
                json={"issuer": oauth.ORIGIN + "/", "code_challenge_methods_supported": ["S256"]},
            )
        assert request.url.path == "/oauth2/register"
        registration = json.loads(request.content)
        assert "scope" not in registration
        assert registration["token_endpoint_auth_method"] == "none"
        return httpx2.Response(201, json={"client_id": "client"})

    client = httpx2.Client
    monkeypatch.setattr(
        oauth.httpx2, "Client", lambda **kw: client(transport=httpx2.MockTransport(upstream), **kw)
    )
    state = {}

    def browser(url):
        params = parse_qs(urlsplit(url).query)
        assert params["scope"] == ["tools.read"]
        assert params["code_challenge_method"] == ["S256"]
        state["challenge"] = params["code_challenge"][0]
        callback = params["redirect_uri"][0]

        def respond():
            try:
                urlopen(callback + "?code=dummy&state=wrong", timeout=5)
            except HTTPError as e:
                state["invalid"] = e.code
            with urlopen(
                callback + "?code=dummy&state=" + params["state"][0], timeout=5
            ) as response:
                state["ok"] = response.status

        state["thread"] = threading.Thread(target=respond)
        state["thread"].start()
        return True

    monkeypatch.setattr(oauth.webbrowser, "open", browser)
    grant = oauth.authorize()
    state["thread"].join(6)
    assert state["invalid"] == 400 and state["ok"] == 200
    assert grant.code == "dummy"
    assert (
        base64.urlsafe_b64encode(hashlib.sha256(grant.verifier.encode()).digest())
        .decode()
        .rstrip("=")
        == state["challenge"]
    )


def test_remote_broker_private_and_refresh(monkeypatch):
    store = KeyStore()
    a, b = store.issue(), store.issue()

    def auth(user):
        return {"Authorization": "Bearer " + user["api_key"]}

    def respond(request):
        assert str(request.url) == oauth.ORIGIN + "/oauth2/token"
        assert "authorization" not in request.headers
        params = parse_qs(request.content.decode())
        if params["grant_type"] == ["authorization_code"]:
            assert params["code"] == ["temporary"]
            return httpx2.Response(
                200, json={"access_token": "token1", "refresh_token": "refresh", "expires_in": 5}
            )
        assert params["refresh_token"] == ["refresh"]
        return httpx2.Response(200, json={"access_token": "token2", "expires_in": 7200})

    original = httpx2.Client
    monkeypatch.setattr(
        oauth.httpx2, "Client", lambda **kw: original(transport=httpx2.MockTransport(respond), **kw)
    )
    grant = dict(client_id="id", port=9999, code="temporary", verifier="a" * 64)
    with TestClient(create_http_app(), base_url="http://127.0.0.1:8000") as client:

        def post(headers, body):
            return client.post("/mcp/broker", headers=headers, json=body)

        assert post({}, grant).status_code == 401
        assert post({**auth(a), "Origin": "https://example.org"}, grant).status_code == 403
        assert post(auth(a), {**grant, "user_id": b["user_id"]}).status_code == 400
        res = post(auth(a), grant)
        assert res.json() == {"broker_credentials_saved": True}
        assert res.headers["cache-control"] == "no-store"
        with bind_workspace(lambda: store.authenticate(a["api_key"])):
            assert oauth.token_path().stat().st_mode & 0o077 == 0
            assert oauth.access_token() == ("token2", True)
            assert json.loads(oauth.token_path().read_text())["refresh_token"] == "refresh"
        with bind_workspace(lambda: store.authenticate(b["api_key"])):
            with pytest.raises(oauth.BrokerError):
                oauth.access_token()
        assert post(auth(b), {"action": "disconnect"}).status_code == 200
        with bind_workspace(lambda: store.authenticate(a["api_key"])):
            assert oauth.access_token() == ("token2", False)
        assert post(auth(a), {"action": "disconnect"}).json() == {"broker_credentials_saved": False}
        with bind_workspace(lambda: store.authenticate(a["api_key"])):
            assert not oauth.token_path().exists()


def test_empty_nontrading_day_does_not_fabricate_pnl():
    class EmptyDay(MockSession):
        async def call_tool(self, tool, params):
            empty = {
                "queryDayProfitSummary": {"profitlossCode": []},
                "queryMoneyHistory": {"page": "0", "count": "0", "maxPage": "0", "list": []},
            }
            if tool in empty:
                return SimpleNamespace(is_error=False, structured_content=empty[tool])
            return await super().call_tool(tool, params)

    ((acc, _),) = tzzb.accounts({"fund_key": [{"id": "1"}]})
    now = datetime(2026, 12, 16, tzinfo=tzzb.CN_TZ)
    snap = asyncio.run(tzzb._snapshot(EmptyDay(), acc, None, now))
    assert snap.today_trades == []
    assert snap.daily_pnl is None and snap.daily_pnl_pct is None
    assert all(p.daily_pnl is None for p in snap.positions)


def test_unauthorized_refreshes_once_and_uses_only_current_workspace(monkeypatch):
    batch = sample()
    store = KeyStore()
    a, b = store.issue(), store.issue()
    called = []

    async def fetch(token):
        called.append(token)
        if token == "stale":
            raise tzzb.BrokerUnauthorized
        return batch

    def exchange(client_id, **params):
        assert client_id == "client" and params["refresh_token"] == "refresh-a"
        return {"access_token": "renewed", "expires_at": None}

    monkeypatch.setattr(oauth, "_exchange", exchange)
    monkeypatch.setattr(tzzb, "_fetch", fetch)
    with bind_workspace(lambda: store.authenticate(a["api_key"])):
        db = LedgerDatabase()
        oauth.save_private_json(
            oauth.token_path(),
            dict(
                client_id="client", access_token="stale", refresh_token="refresh-a", expires_at=None
            ),
        )
        tzzb.sync_portfolio(db)
        assert oauth.access_token() == ("renewed", False)
    with bind_workspace(lambda: store.authenticate(b["api_key"])):
        with pytest.raises(oauth.BrokerError):
            tzzb.sync_portfolio(LedgerDatabase())
    assert called == ["stale", "renewed"]


def test_remote_cli_uses_authenticated_broker_route_without_tokens(monkeypatch):
    from stock_copilot import remote
    from stock_copilot.auth import Credentials
    from stock_copilot.cli import build_parser

    creds = Credentials("sc_dummy", "https://stocks.example.com/mcp")
    grant = oauth.Grant(client_id="cid", port=30000, code="temporary", verifier="a" * 64)
    monkeypatch.setattr(oauth, "authorize", lambda: grant)
    monkeypatch.setattr(remote, "call", lambda cred, name: {"user_id": "first"})
    requests = []

    def upstream(request):
        assert str(request.url) == "https://stocks.example.com/mcp/broker"
        assert request.headers["Authorization"] == "Bearer sc_dummy"
        body = json.loads(request.content)
        requests.append(body)
        return httpx2.Response(200, json={"broker_credentials_saved": body == grant.model_dump()})

    original = httpx2.Client
    monkeypatch.setattr(
        httpx2, "Client", lambda **kw: original(transport=httpx2.MockTransport(upstream), **kw)
    )
    for action in ("connect", "disconnect"):
        result = remote.run_remote(creds, build_parser().parse_args(["broker", action]))
        assert result == {"broker_credentials_saved": action == "connect"}
    assert requests == [grant.model_dump(), {"action": "disconnect"}]


@pytest.mark.parametrize("failure", ["invalid_grant", "offline", "temporary", "rejected", "pre_refreshed",
                                     "blank_refresh", "permission"])
def test_broker_recovery_only_on_definitive_rejection(monkeypatch, failure):
    from stock_copilot.mcp_server import copilot_connection, copilot_status, copilot_sync_portfolio

    store = KeyStore()
    key = store.issue()["api_key"]
    calls = []

    def respond(request):
        calls.append("refresh")
        if failure == "offline":
            raise httpx2.ConnectError("private details")
        if failure == "blank_refresh":
            return httpx2.Response(200, json={"access_token": "private-new", "refresh_token": " ", "expires_in": 600})
        if failure in ("rejected", "pre_refreshed"):
            return httpx2.Response(200, json={"access_token": "private-new", "expires_in": 600})
        return httpx2.Response(400 if failure == "invalid_grant" else 503,
                               json={"error": "invalid_grant", "error_description": "private details"})

    async def fetch(token):
        calls.append("fetch")
        if failure == "permission":
            raise PermissionError("private details")
        raise tzzb.BrokerUnauthorized

    client = httpx2.Client
    monkeypatch.setattr(httpx2, "Client", lambda **kw: client(transport=httpx2.MockTransport(respond), **kw))
    monkeypatch.setattr(tzzb, "_fetch", fetch)
    with bind_workspace(lambda: store.authenticate(key)):
        db = LedgerDatabase()
        batch = sample()
        db.save_batch(batch)
        before = db.get_summary_counts(batch.snapshot_date)
        saved = {"client_id": "test", "access_token": "private-old", "refresh_token": "private-refresh",
                 "expires_at": None if failure in ("rejected", "permission") else 0}
        oauth.save_private_json(oauth.token_path(), saved)
        assert copilot_status()["broker_auth"] == ("saved" if saved["expires_at"] is None else "refresh_pending")
        assert not calls
        result = copilot_sync_portfolio()
        status = copilot_status()
        assert status["status"] == result["status"] == "failed" and status["stale"]
        assert status["last_success_at"] and not status["positions_recent"]
        assert before == db.get_summary_counts(batch.snapshot_date)
        assert "private" not in json.dumps([result, status])
        if failure in ("invalid_grant", "rejected", "pre_refreshed"):
            assert status["broker_auth"] == "needs_reauthorization"
            assert copilot_connection()["host_action"] is None
            assert copilot_connection("connect")["host_action"] == "connect_broker"
            assert "重新授权" in copilot_sync_portfolio()["error"]
            assert calls == {"invalid_grant": ["refresh"], "pre_refreshed": ["refresh", "fetch"],
                             "rejected": ["fetch", "refresh", "fetch"]}[failure]
        else:
            assert copilot_connection("connect") == {"state": "ready", "host_action": None}
            assert json.loads(oauth.token_path().read_text()) == saved
            assert calls == (["fetch"] if failure == "permission" else ["refresh"])
