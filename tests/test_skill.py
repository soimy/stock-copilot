"""Check the shared agent reference without invoking a broker or writing memory."""

import asyncio
import json
import re
import shlex
from pathlib import Path

from jsonschema import validate

from stock_copilot.cli import build_parser
from stock_copilot.mcp_server import mcp


def test_skill_matches_tool_registry_and_examples():
    text = Path(".agents/skills/stock-copilot/SKILL.md").read_text()
    tools = {t.name: t.input_schema for t in asyncio.run(mcp.list_tools())}
    rows = re.findall(r"^\| [^|]+ \| `(\w+)` \| `([^`]+)`", text, re.M)
    assert sorted(name for name, _ in rows) == sorted(tools)
    parser = build_parser()
    for _, command in rows:
        parser.parse_args(shlex.split(command))

    examples = re.findall(r"`(\w+)\((\{.*?\})\)`", text)
    assert {"copilot_connection", "copilot_get_daily_brief", "memory_query"} <= {name for name, _ in examples}
    for name, arguments in examples:
        validate(json.loads(arguments), tools[name])
