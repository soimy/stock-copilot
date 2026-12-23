"""Check the shared agent reference without invoking a broker or writing memory."""

import asyncio
import json
import re
import shlex
from pathlib import Path

from jsonschema import validate

from stock_copilot.cli import build_parser
from stock_copilot.mcp_server import mcp


SKILL = Path(".agents/skills/stock-copilot")


def test_skill_topics_are_available_from_both_entries():
    entry = (SKILL / "SKILL.md").read_text()
    links = re.findall(r"\]\(([^)]+)\)", entry)
    assert sorted(links) == ["references/analysis.md", "references/cli.md", "references/watchlist.md"]
    for name in ["SKILL.md", *links]:
        assert (Path(".claude/skills/stock-copilot") / name).samefile(SKILL / name)
    for rule in ("environment=lab", '"MARKET"', '"defer"', "broker_prompt_deferred", "no_snapshot", "memory_record_turn"):
        assert rule in entry
    assert not any(detail in entry for detail in ("--stdin", "review.requested", "DAILY_POST_MARKET_REVIEW"))


def test_skill_matches_tool_registry_and_examples():
    text = "\n".join(path.read_text() for path in SKILL.rglob("*.md"))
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
    record, = re.findall(r"```json\n(.*?)\n```", text, re.S)
    validate(json.loads(record), tools["memory_record_turn"])
