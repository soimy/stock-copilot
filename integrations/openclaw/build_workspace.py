"""Package the Weixin plugin from the same tool definitions as stdio and HTTP."""

import asyncio
import json
import shutil
import sys
from pathlib import Path

from stock_copilot.mcp_server import mcp


def build(output: Path):
    source = Path(__file__).resolve().parent
    output.mkdir(mode=0o700)
    shutil.copy2(source / "weixin.mjs", output)
    plugin = output / "weixin-admin"
    shutil.copytree(source / plugin.name, plugin)
    tools = [{"name": t.name, "description": t.description, "parameters": t.input_schema}
             for t in asyncio.run(mcp.list_tools())]
    (plugin / "workspace-tools.json").write_text(json.dumps(tools, ensure_ascii=False))
    path = plugin / "openclaw.plugin.json"
    manifest = json.loads(path.read_text())
    for tool in tools:
        manifest["contracts"]["tools"].append(tool["name"])
        manifest["toolMetadata"][tool["name"]] = {"optional": True}
    path.write_text(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    build(Path(sys.argv[1]))
