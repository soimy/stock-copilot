"""Exercise the common tool registry through the delegated HTTP transport."""

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from stock_copilot import mcp_server
from stock_copilot.auth import workspace
from test_mobile_ledger import CONTACTS, enroll, friend_dm, pilot
from test_openclaw import login, proof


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
    assert set(tools) == {"copilot_status", "copilot_get_flash"}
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
