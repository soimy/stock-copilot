"""CLI client for our stateless HTTP MCP server."""

from __future__ import annotations

import asyncio
from argparse import Namespace
from typing import Any
from urllib.parse import urlsplit

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .auth import AuthError, Credentials


def validate_url(url: str) -> None:
    parsed = urlsplit(url)
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "\\" in url
        or any(c.isspace() for c in url)
    ):
        raise AuthError("请提供完整的 MCP 地址，不能包含凭证、查询参数或片段")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
    ):
        raise AuthError("远程服务必须使用 HTTPS，仅本机回环地址允许 HTTP")


async def _call(cred: Credentials, tool: str, params: dict[str, Any]) -> dict:
    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {cred.key}"},
        timeout=120,
        trust_env=False,
    ) as client:
        async with streamable_http_client(cred.server, http_client=client) as (rx, tx):
            async with ClientSession(rx, tx) as session:
                await session.initialize()
                result = await session.call_tool(tool, params)
    if result.is_error or not isinstance(result.structured_content, dict):
        raise AuthError(f"远程工具 {tool} 调用失败，请检查参数和服务状态")
    return result.structured_content


def call(cred: Credentials, tool: str, **params: Any) -> dict:
    if not cred.key or not cred.server:
        raise AuthError("缺少远程服务地址或 API Key")
    validate_url(cred.server)
    try:
        return asyncio.run(_call(cred, tool, params))
    except AuthError:
        raise
    except Exception:
        # Transport exceptions can carry request metadata. Never echo them.
        raise AuthError("远程请求失败，请检查 MCP 地址、网络与 API Key") from None


def run_remote(cred: Credentials, args: Namespace, payload: dict | None = None) -> dict:
    command = args.command
    if command == "broker":
        from .sync.oauth import authorize

        call(cred, "copilot_status")
        grant = authorize() if args.action == "connect" else None
        try:
            with httpx2.Client(timeout=60, trust_env=False) as client:
                response = client.post(
                    cred.server.rstrip("/") + "/broker",
                    headers={
                        "Authorization": f"Bearer {cred.key}",
                        "Content-Type": "application/json",
                    },
                    content=grant.model_dump_json() if grant else '{"action":"disconnect"}',
                )
                return response.raise_for_status().json()
        except (httpx2.HTTPError, ValueError):
            raise AuthError("远程工作区绑定失败，请检查服务配置与登录状态") from None
    if command == "connection":
        return call(cred, "copilot_connection", action=args.action)
    if command == "status":
        return call(cred, "copilot_status")
    if command == "brief":
        return call(
            cred,
            "copilot_get_daily_brief",
            **({"snapshot_date": args.date} if args.date is not None else {}),
            **({"redact_identifiers": True} if args.redact_identifiers else {}),
            sync_first=args.sync,
            recent_journal_limit=args.journal_limit,
        )
    if command == "sync":
        return call(cred, "copilot_sync_portfolio", confirm_accounts=args.confirm_accounts)
    if command == "risk":
        return call(cred, "copilot_get_portfolio_risk")
    if command == "review":
        return call(cred, "copilot_get_decision_review", symbol=args.symbol, limit=args.limit)
    if command == "memo":
        return call(cred, "copilot_execution_memo", memo=payload)
    if command == "trades":
        return call(cred, "copilot_get_trades", start=args.start, end=args.end, local=args.local)
    if command == "flash":
        return call(cred, "copilot_get_flash", keywords=args.keywords)
    if command == "watch":
        return call(cred, "copilot_get_alerts")
    if command == "pulse":
        return call(cred, "copilot_get_intraday_pulse", symbols=args.symbols,
                    include_market_breadth=not args.no_breadth)
    if command == "dossier":
        return call(
            cred,
            "copilot_get_stock_dossiers",
            symbols=args.symbols,
            **({"snapshot_date": args.date} if args.date is not None else {}),
            force_refresh_market=args.refresh,
            include_web_search=args.web_search,
        )
    if command == "search":
        return call(
            cred,
            "copilot_web_search",
            query=args.query,
            provider=args.provider,
            days=args.days,
            max_results=args.count,
            need_content=args.need_content,
            force_refresh=args.refresh,
        )
    if command == "fetch-url":
        return call(cred, "copilot_fetch_url", url=args.url, max_chars=args.max_chars)
    if command == "memory":
        if args.mem_action == "show":
            return call(
                cred,
                "memory_query",
                symbol=args.symbol or "",
                keyword=args.query or "",
                limit=args.limit,
            )
        tools = {
            "set-profile": "memory_update_profile",
            "set-thesis": "memory_upsert_thesis",
            "record-turn": "memory_record_turn",
        }
        assert payload is not None
        payload.setdefault("harness", args.harness)
        return call(cred, tools[args.mem_action], **payload)
    raise AuthError("不支持此远程命令")
