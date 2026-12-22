"""The optional host package must match the current server without a second tool list."""

import asyncio
import json
import runpy

import pytest

from stock_copilot.mcp_server import mcp


def test_build_workspace(tmp_path):
    build = runpy.run_path("integrations/openclaw/build_workspace.py")["build"]
    package = tmp_path / "plugin"
    build(package)
    plugin = package / "weixin-admin"
    tools = json.loads((plugin / "workspace-tools.json").read_text())
    manifest = json.loads((plugin / "openclaw.plugin.json").read_text())
    assert tools == [{"name": t.name, "description": t.description, "parameters": t.input_schema}
                     for t in asyncio.run(mcp.list_tools())]
    assert manifest["contracts"]["tools"] == ["stock_context", *(t["name"] for t in tools)]
    assert all(manifest["toolMetadata"][t["name"]]["optional"] for t in tools)
    with pytest.raises(FileExistsError):
        build(package)
