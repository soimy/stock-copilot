"""Personal CLI/stdio and API-key workspaces may coexist on one machine."""

import json

import pytest

from stock_copilot import cli, mcp_server
from stock_copilot.auth import (
    AuthError,
    Credentials,
    KeyStore,
    credential_file,
    save_credentials,
    workspace,
)
from stock_copilot.config import data_root
from stock_copilot.models import AccountSnapshot, BrokerAccount, SyncBatchResult
from stock_copilot.sync import oauth, tzzb_adapter


def invoke(*args):
    return cli.dispatch(cli.build_parser().parse_args(args))


@pytest.fixture
def command(capsys):
    def run(*args):
        assert invoke(*args) == 0
        return json.loads(capsys.readouterr().out)

    return run


def test_first_run_personal_oauth_sync_and_memory(command, monkeypatch):
    root = data_root()
    personal = root / "personal"
    assert command("auth", "whoami")["mode"] == "personal"
    status = command("status")
    assert status["user_id"] == "personal" and status["mode"] == "personal"
    assert status["status"] == "no_snapshot" and not status["broker_credentials_saved"]
    assert personal.stat().st_mode & 0o777 == 0o700

    grant = oauth.Grant(client_id="test", port=10101, code="stub", verifier="a" * 43)
    monkeypatch.setattr(cli, "authorize", lambda: grant)
    monkeypatch.setattr(
        oauth, "_exchange", lambda *a, **kw: {"access_token": "fixture", "expires_at": None}
    )

    async def fetch(token):
        assert token == "fixture"
        day = "2026-12-16"
        return SyncBatchResult(
            snapshot_date=day,
            queried_at=day,
            accounts=[
                AccountSnapshot(
                    account=BrokerAccount(account_key="common:1"),
                    snapshot_date=day,
                    queried_at=day,
                    total_asset=100,
                    total_market_value=0,
                    cash_balance=100,
                )
            ],
        )

    monkeypatch.setattr(tzzb_adapter, "_fetch", fetch)
    assert command("broker", "connect")["broker_credentials_saved"]
    assert (personal / "tzzb.json").stat().st_mode & 0o777 == 0o600
    assert command("sync", "--json")["status"] == "complete"
    command("memory", "set-profile", "--data", '{"notes":"private"}')
    assert command("brief")["combined_portfolio_overview"]["total_asset_cny"] == 100
    assert command("memory", "show")["investor_profile"]["notes"] == "private"
    assert (personal / "memory/investor_profile.md").exists()
    assert (personal / "portfolio_ledger.db").exists()
    assert not (root / "users").exists() and not KeyStore().path.exists()
    assert not credential_file().exists()
    with monkeypatch.context() as scoped:
        scoped.setenv("STOCK_COPILOT_API_KEY", KeyStore().issue()["api_key"])
        server_status = command("status")
        assert server_status["mode"] == "server" and server_status["status"] == "no_snapshot"
        assert not server_status["broker_credentials_saved"]
        assert not command("broker", "disconnect")["broker_credentials_saved"]
        assert command("--personal", "status")["broker_credentials_saved"]
    assert not command("broker", "disconnect")["broker_credentials_saved"]
    assert command("status")["status"] == "complete"
    with pytest.raises(AuthError):
        workspace()


def test_stdio_stays_in_startup_workspace_and_keyed_sessions_revalidate(command, monkeypatch):
    command("memory", "set-profile", "--data", '{"notes":"personal-only"}')
    store = KeyStore()
    user = store.issue()
    seen = []

    def run(transport):
        assert transport == "stdio"
        status = mcp_server.copilot_status()
        seen.append((status["user_id"], status["mode"]))
        if status["mode"] == "personal":
            save_credentials(Credentials(user["api_key"]))
            assert mcp_server.memory_query()["investor_profile"]["notes"] == "personal-only"
            assert workspace().root == data_root() / "personal"
        else:
            assert not mcp_server.memory_query()["investor_profile"]["notes"]
            store.revoke(user["user_id"])
            with pytest.raises(AuthError):
                mcp_server.copilot_status()

    monkeypatch.setattr(mcp_server.mcp, "run", run)
    invoke("mcp")
    invoke("--personal", "mcp")
    invoke("mcp")
    assert seen == [("personal", "personal")] * 2 + [(user["user_id"], "server")]
    with pytest.raises(AuthError):
        invoke("mcp")
    assert command("--personal", "status")["user_id"] == "personal"


def test_bad_client_config_never_implicitly_opens_personal(command, monkeypatch):
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", "")
    with pytest.raises(AuthError):
        invoke("status")
    monkeypatch.delenv("STOCK_COPILOT_API_KEY")
    monkeypatch.setenv("STOCK_COPILOT_SERVER", "https://example.org/mcp")
    with pytest.raises(AuthError):
        invoke("status")
    monkeypatch.delenv("STOCK_COPILOT_SERVER")
    save_credentials(Credentials("dummy", "https://example.org/mcp"))
    with pytest.raises(AuthError):
        invoke("mcp")
    credential_file().write_text("{")
    with pytest.raises(AuthError):
        invoke("status")
    credential_file().unlink()
    credential_file().symlink_to(data_root() / "missing")
    with pytest.raises(AuthError):
        invoke("status")
    assert not (data_root() / "personal").exists()
    assert command("--personal", "status")["mode"] == "personal"


def test_personal_never_exposes_http_or_follows_workspace_link(monkeypatch):
    store = KeyStore()
    user = store.issue()
    target = store.authenticate(user["api_key"]).root
    target.mkdir(parents=True)
    (data_root() / "personal").symlink_to(target, target_is_directory=True)
    with pytest.raises(AuthError):
        invoke("status")
    assert not list(target.iterdir())
    monkeypatch.setattr("uvicorn.run", lambda *a, **kw: pytest.fail("started HTTP"))
    with pytest.raises(AuthError):
        invoke("--personal", "mcp", "--transport", "http")
