"""Tests never use the operator's keys, upstream tokens or investment memory."""

import pytest

from stock_copilot.market.sources import reset_breakers


@pytest.fixture(autouse=True)
def isolated_storage(tmp_path, monkeypatch):
    reset_breakers()
    monkeypatch.setenv("STOCK_COPILOT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("STOCK_COPILOT_AUTH_FILE", str(tmp_path / "client" / "credentials.json"))
    monkeypatch.setattr("stock_copilot.config.ENV_FILE", tmp_path / ".env")
    for key in (
        "STOCK_COPILOT_API_KEY",
        "STOCK_COPILOT_SERVER",
        "STOCK_COPILOT_MEMORY_DIR",
        "BOCHA_API_KEY",
        "BOCHA_API_KEYS",
        "DEEPSEEK_API_KEY",
        "TUSHARE_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    yield
    reset_breakers()


@pytest.fixture
def sdk_remote(monkeypatch):
    import httpx2

    from stock_copilot import remote
    from stock_copilot.http_server import create_http_app
    from stock_copilot.mcp_server import mcp

    real_client = httpx2.AsyncClient
    real_call = remote._call

    # Exercise the SDK's HTTP requests in memory, with a new lifespan for each
    # asyncio.run() call and no server sockets.
    async def on_test_server(cred, tool, params):
        app = create_http_app()

        def test_client(**kwargs):
            return real_client(transport=httpx2.ASGITransport(app=app), **kwargs)

        monkeypatch.setattr(httpx2, "AsyncClient", test_client)
        async with mcp.session_manager.run():
            return await real_call(cred, tool, params)

    monkeypatch.setattr(remote, "_call", on_test_server)
