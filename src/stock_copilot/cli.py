"""CLI entrypoint for Stock-Copilot: multi-account sync, 4D market dossiers, memory vault, and MCP server."""

from __future__ import annotations

import argparse
import json
import sys
import time
from decimal import Decimal
from getpass import getpass
from inspect import signature
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from .auth import (
    AuthError,
    Credentials,
    KeyStore,
    credential_file,
    credentials,
    has_env_credentials,
    local_workspace,
    save_credentials,
    workspace,
)
from .config import iso_date
from .context_builder import CopilotContextService
from .ledger_db import LedgerDatabase
from .models import AccountSnapshot, SyncBatchResult
from .sync.oauth import BrokerError, authorize, manage_broker
from .sync.tzzb_adapter import sync_portfolio

console = Console()


def _fmt_money(val: Decimal | None, signed: bool = False) -> str:
    if val is None:
        return "-"
    num = float(val)
    if not signed:
        return f"¥{num:,.2f}"
    color = "red" if num > 0 else ("green" if num < 0 else "white")
    sign = "+" if num > 0 else ""
    return f"[{color}]{sign}¥{num:,.2f}[/{color}]"


def _fmt_pct(val: Decimal | None, signed: bool = False) -> str:
    if val is None:
        return "-"
    num = float(val)
    if not signed:
        return f"{num:.2f}%"
    color = "red" if num > 0 else ("green" if num < 0 else "white")
    sign = "+" if num > 0 else ""
    return f"[{color}]{sign}{num:.2f}%[/{color}]"


def _read_json_payload(inline_json: str | None, use_stdin: bool) -> dict[str, Any]:
    raw = sys.stdin.read() if use_stdin else (inline_json or "")
    if not raw.strip():
        raise ValueError("必须通过 --data '<JSON>' 或 --stdin 传入 JSON 数据")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("JSON 顶层结构必须是对象 (dict)")
    return parsed


def render_batch_report(batch: SyncBatchResult, db_counts: dict[str, int]) -> None:
    """Render structured multi-account portfolio, P&L, trades, and audit tables."""
    status_badge = (
        "[bold green]PASS[/bold green]"
        if batch.passed_verification
        else "[bold red]FAIL[/bold red]"
    )
    console.print(
        Panel.fit(
            f"快照日期: [bold]{batch.snapshot_date}[/bold]  |  采集时间: {batch.queried_at}\n"
            f"绑定账户数: [bold]{len(batch.accounts)}[/bold]  |  "
            f"合并总资产: [bold]{_fmt_money(batch.total_asset_cny)}[/bold]  |  "
            f"合并总市值: {_fmt_money(batch.total_market_value_cny)}  |  "
            f"合并可用现金: {_fmt_money(batch.total_cash_cny)}\n"
            f"合并当日盈亏: [bold]{_fmt_money(batch.total_daily_pnl_cny, signed=True)}[/bold]  |  "
            f"合并持仓盈亏: [bold]{_fmt_money(batch.total_holding_pnl_cny, signed=True)}[/bold]  |  "
            f"勾稽校验: {status_badge}",
            title="Stock-Copilot 投资账本持仓同步总览",
            border_style="cyan",
        )
    )

    acc_table = Table(title="一、账户资产汇总", show_lines=False)
    acc_table.add_column("账户标识", style="dim")
    acc_table.add_column("账本名称")
    acc_table.add_column("总资产", justify="right")
    acc_table.add_column("持仓市值", justify="right")
    acc_table.add_column("可用资金", justify="right")
    acc_table.add_column("仓位", justify="right")
    acc_table.add_column("当日盈亏", justify="right")
    acc_table.add_column("持仓累计浮盈", justify="right")
    acc_table.add_column("最后券商同步时间")

    for snap in batch.accounts:
        acc_table.add_row(
            snap.account.account_key,
            snap.account.display_name,
            _fmt_money(snap.total_asset),
            _fmt_money(snap.total_market_value),
            _fmt_money(snap.cash_balance),
            _fmt_pct(snap.position_ratio_pct),
            f"{_fmt_money(snap.daily_pnl, signed=True)} ({_fmt_pct(snap.daily_pnl_pct, signed=True)})",
            _fmt_money(snap.holding_pnl, signed=True),
            snap.last_broker_sync_at or "-",
        )
    console.print(acc_table)

    for snap in batch.accounts:
        _render_single_account_detail(snap)

    console.print(
        Panel(
            f"SQLite 台账路径: [cyan]{workspace().db_path}[/cyan]\n"
            f"记忆仓库路径: [cyan]{workspace().memory}[/cyan]\n"
            f"当日已落库快照: 账户快照 [bold]{db_counts['account_snapshots']}[/bold] 条 | "
            f"持仓明细 [bold]{db_counts['position_snapshots']}[/bold] 条 | "
            f"当日买卖流水 [bold]{db_counts['trade_records']}[/bold] 条",
            title="持久化与数据校验结论",
            border_style="green" if batch.passed_verification else "yellow",
        )
    )


def _render_single_account_detail(snap: AccountSnapshot) -> None:
    title = f"二、持仓明细 — {snap.account.display_name} ({snap.account.account_key})"
    pos_table = Table(title=title, show_lines=False)
    pos_table.add_column("代码", style="bold")
    pos_table.add_column("名称")
    pos_table.add_column("状态/天数", justify="center")
    pos_table.add_column("持仓份额", justify="right")
    pos_table.add_column("成本价", justify="right")
    pos_table.add_column("现价/收盘", justify="right")
    pos_table.add_column("持仓市值", justify="right")
    pos_table.add_column("占总资产", justify="right")
    pos_table.add_column("当日盈亏 (比例)", justify="right")
    pos_table.add_column("持仓盈亏 (比例)", justify="right")

    if not snap.positions:
        console.print(f"\n[dim]{title}: 当前无股票持仓[/dim]")
    else:
        for p in snap.positions:
            if p.is_cleared:
                state_str = "[yellow]今日清仓[/yellow]"
            elif p.hold_days is not None:
                state_str = f"{p.hold_days}天"
            else:
                state_str = "持仓中"
            pos_table.add_row(
                p.symbol,
                p.name,
                state_str,
                f"{float(p.shares):,.0f}",
                f"{float(p.cost_price):.3f}"
                if (p.cost_price is not None and not p.is_cleared)
                else "-",
                f"{float(p.current_price):.3f}",
                _fmt_money(p.market_value),
                _fmt_pct(p.asset_weight_pct),
                f"{_fmt_money(p.daily_pnl, signed=True)} ({_fmt_pct(p.daily_pnl_pct, signed=True)})",
                f"{_fmt_money(p.holding_pnl, signed=True)} ({_fmt_pct(p.holding_pnl_pct, signed=True)})",
            )
        console.print(pos_table)

    if snap.today_trades:
        tr_table = Table(
            title=f"当日交易记录 — {snap.account.display_name}",
            show_lines=False,
        )
        tr_table.add_column("时间")
        tr_table.add_column("代码", style="bold")
        tr_table.add_column("名称")
        tr_table.add_column("方向")
        tr_table.add_column("成交价", justify="right")
        tr_table.add_column("成交数量", justify="right")
        tr_table.add_column("成交金额", justify="right")
        tr_table.add_column("流水费用", justify="right")
        for tr in snap.today_trades:
            dir_color = (
                "red" if tr.direction == "BUY" else ("green" if tr.direction == "SELL" else "white")
            )
            tr_table.add_row(
                f"{tr.trade_date} {tr.trade_time}".strip(),
                tr.symbol,
                tr.name,
                f"[{dir_color}]{tr.direction_label}[/{dir_color}]",
                f"{float(tr.price):.3f}",
                f"{float(tr.shares):,.0f}",
                _fmt_money(tr.amount),
                _fmt_money(tr.fee),
            )
        console.print(tr_table)
    else:
        console.print(
            f"[dim]  ↳ 当日交易记录 ({snap.account.display_name}): 未查到当日买卖流水[/dim]"
        )

    for issue in snap.issues:
        icon = {"ERROR": "[red]✗[/red]", "WARN": "[yellow]![/yellow]", "INFO": "[blue]ℹ[/blue]"}[
            issue.severity
        ]
        console.print(f"  {icon} {escape(f'[{issue.code}] {issue.message}')}")


def cmd_sync(args: argparse.Namespace) -> int:
    db = LedgerDatabase()
    batch, report = sync_portfolio(db, confirm_accounts=args.confirm_accounts)
    if args.json:
        print(json.dumps({**batch.model_dump(mode="json"), **report}, ensure_ascii=False, indent=2))
    else:
        console.print(f"同步状态 {report['status']}  最近成功时间 {report['last_success_at']}")
        render_batch_report(batch, db.get_summary_counts(batch.snapshot_date))
    return 0


def cmd_brief(args: argparse.Namespace) -> int:
    from .mcp_server import copilot_get_daily_brief

    ctx = copilot_get_daily_brief(
        snapshot_date=args.date,
        sync_first=args.sync,
        recent_journal_limit=args.journal_limit,
        redact_identifiers=args.redact_identifiers,
    )
    print(json.dumps(ctx, ensure_ascii=False, indent=2))
    return 0 if "error" not in ctx else 1


def cmd_pulse(args: argparse.Namespace) -> int:
    data = CopilotContextService().get_intraday_pulse(args.symbols, not args.no_breadth)
    print(json.dumps(data, ensure_ascii=False, allow_nan=False))
    return 1 if "error" in data else 0


def cmd_dossier(args: argparse.Namespace) -> int:
    svc = CopilotContextService()
    sym_list = (
        ["ALL"]
        if args.symbols.strip().upper() in ("", "ALL")
        else [s.strip() for s in args.symbols.split(",") if s.strip()]
    )
    data = svc.get_stock_dossiers(
        symbols=sym_list,
        snapshot_date=args.date,
        force_refresh_market=args.refresh,
        include_web_search=args.web_search,
    )
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 1 if "error" in data else 0


def cmd_search(args: argparse.Namespace) -> int:
    svc = CopilotContextService()
    res = svc.market.web_search.search(
        query=args.query,
        provider=args.provider,
        days=args.days,
        max_results=args.count,
        need_content=args.need_content,
        force_refresh=args.refresh,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_fetch_url(args: argparse.Namespace) -> int:
    svc = CopilotContextService()
    res = svc.market.web_search.fetch_url_markdown(url=args.url, max_chars=args.max_chars)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_memory(args: argparse.Namespace) -> int:
    svc = CopilotContextService()
    mem = svc.memory

    if args.mem_action == "show":
        out = {
            "vault_dir": str(mem.vault_dir),
            "investor_profile": mem.get_profile().model_dump(),
            "thesis_cards": [
                t.model_dump()
                for t in ([mem.get_thesis(args.symbol)] if args.symbol else mem.list_theses())
                if t is not None
            ],
            "decision_journal": [
                j.model_dump()
                for j in mem.query_journal(symbol=args.symbol, keyword=args.query, limit=args.limit)
            ],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.mem_action == "set-profile":
        payload = _read_json_payload(args.data, args.stdin)
        harness = str(payload.pop("harness", args.harness))
        prof = mem.update_profile(payload, harness=harness)
        print(
            json.dumps(
                {"status": "saved", "investor_profile": prof.model_dump()},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.mem_action == "set-thesis":
        payload = _read_json_payload(args.data, args.stdin)
        harness = str(payload.pop("harness", args.harness))
        card = mem.upsert_thesis(payload, harness=harness)
        print(
            json.dumps(
                {"status": "saved", "thesis_card": card.model_dump()}, ensure_ascii=False, indent=2
            )
        )
        return 0

    if args.mem_action == "record-turn":
        payload = _read_json_payload(args.data, args.stdin)
        if "harness" not in payload:
            payload["harness"] = args.harness
        rec = mem.record_turn(payload)
        print(
            json.dumps(
                {
                    "status": "recorded",
                    "turn_id": rec.turn_id,
                    "journal_markdown": str(mem.journal_dir / f"{rec.session_date}.md"),
                    "record": rec.model_dump(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    return 1


def cmd_status(_args: argparse.Namespace) -> int:
    from .mcp_server import copilot_status

    print(json.dumps(copilot_status(), ensure_ascii=False, indent=2))
    return 0


def cmd_auth(args: argparse.Namespace) -> int:
    store = KeyStore()
    action = args.auth_action
    if args.personal and action != "whoami":
        raise AuthError("个人模式无需管理 API Key，请移除 --personal 后执行服务器认证命令")
    if action == "create-key":
        result = store.issue()
    elif action == "rotate":
        result = store.issue(rotate=args.user_id)
    elif action == "revoke":
        store.revoke(args.user_id)
        result = {"revoked": args.user_id}
    elif action == "list":
        result = {"keys": store.list_keys()}
    elif action == "logout":
        credential_file().unlink(missing_ok=True)
        result = {
            "status": "local_credentials_removed",
            "env_credentials_active": has_env_credentials(),
        }
    else:
        if action == "login":
            if has_env_credentials():
                raise AuthError(
                    "请先移除 STOCK_COPILOT_API_KEY 和 STOCK_COPILOT_SERVER 环境变量再登录"
                )
            key = sys.stdin.readline().strip() if args.stdin else getpass("API Key: ").strip()
            cred = Credentials(key, args.server)
        else:
            cred = credentials(personal=args.personal)
        if cred.server is not None:
            from .remote import call

            uid = call(cred, "copilot_status")["user_id"]
            mode = "server"
        else:
            with local_workspace(cred) as ws:
                uid, mode = ws.user_id, ws.mode
        if action == "login":
            save_credentials(cred)
        result = {
            "mode": mode,
            "user_id": uid,
            "server": cred.server,
            "authenticated": cred.key is not None,
        }
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    if args.openclaw_lab is not None or args.openclaw_investor is not None:
        if args.personal or args.transport != "http" or args.host != "127.0.0.1" or args.allowed_host:
            raise AuthError("OpenClaw 试点仅限独立的 127.0.0.1 HTTP 服务")
        import uvicorn

        if args.openclaw_investor is not None:
            from .openclaw.investor import InvestorSettings, create_investor_app

            app = create_investor_app(InvestorSettings.load(args.openclaw_investor), args.port)
        else:
            from .openclaw.admission import Settings
            from .openclaw.server import create_lab_app

            app = create_lab_app(Settings.load(args.openclaw_lab), args.port)
        uvicorn.run(app, host=args.host,
                    port=args.port, access_log=False, proxy_headers=False)
        return 0
    if args.transport == "http":
        if args.personal:
            raise AuthError("个人 MCP 仅支持 stdio，HTTP 服务必须使用 API Key")
        import uvicorn

        from .http_server import create_http_app

        uvicorn.run(
            create_http_app(args.allowed_host), host=args.host, port=args.port, access_log=False
        )
        return 0

    from .mcp_server import run_mcp_stdio

    run_mcp_stdio(personal=args.personal)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stock-copilot",
        description="多账户投资账本持仓同步、四维行情拉取、跨Harness持久化记忆与MCP服务引擎",
    )
    parser.add_argument(
        "--personal",
        action="store_true",
        help="本次使用独立的本机个人工作区，忽略已登录的服务器和环境密钥。未配置密钥时默认启用",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    connection = sub.add_parser("connection", help="查询接入状态或请求由宿主办理接入、核对和解绑")
    connection.add_argument("action", nargs="?", default="status",
                            choices=("status", "connect", "connect_workspace", "defer", "cancel", "disconnect", "review_accounts"))
    broker = sub.add_parser("broker", help="当前工作区的同花顺投资账本授权")
    broker.add_argument("action", choices=("connect", "disconnect"))
    p_sync = sub.add_parser("sync", help="通过同花顺官方 MCP 同步当前持仓")
    p_sync.add_argument(
        "--confirm-accounts", metavar="TOKEN", help="核实账户减少或替换后，提供上次同步返回的确认码"
    )
    p_sync.add_argument("--json", action="store_true", help="输出结构化 JSON 结果")

    # 4. brief (Portfolio + Cross-Account Merged Holdings + Trades + Memory JSON)
    p_brief = sub.add_parser(
        "brief", help="输出供 Agent 消费的多账户合并持仓、当日买卖流水及持久化记忆全景上下文 (JSON)"
    )
    p_brief.add_argument("--sync", action="store_true", help="拉取前先执行一次投资账本 MCP 同步")
    p_brief.add_argument("--date", type=str, default=None, help="指定快照日期 YYYY-MM-DD")
    p_brief.add_argument("--redact-identifiers", action="store_true", help="隐藏结构化账户标识，保留金额和持仓关系")
    p_brief.add_argument("--journal-limit", type=int, default=8, help="附带最近N条决策历史")

    sub.add_parser("risk", help="按最新完整快照权重估算组合风险，查看 broker_warnings 核对券商同步时效")
    review = sub.add_parser("review", help="只读复盘投资记忆中的决策与本地流水")
    review.add_argument("--symbol", default="", help="仅复盘指定标的")
    review.add_argument("--limit", type=int, default=50, help="最近讨论轮数，1 至 200")

    memo = sub.add_parser("memo", help="登记本地挂单或成交备忘，不向券商下单")
    memo.add_argument("--stdin", required=True, action="store_true")
    trades = sub.add_parser("trades", help="只读查询区间买卖流水")
    trades.add_argument("--start", required=True)
    trades.add_argument("--end", required=True)
    trades.add_argument("--local", action="store_true", help="只查已落库日期")
    flash = sub.add_parser("flash", help="查询财联社最近电报")
    flash.add_argument("keywords", nargs="?", default="", help="逗号分隔，匹配任一关键词")
    watch = sub.add_parser("watch", help="只读扫描持仓条件，按行输出触发事件")
    watch.add_argument("--once", action="store_true")
    watch.add_argument("--interval", type=int, default=60, help="轮询秒数，至少 12 秒")

    watchlist = sub.add_parser("watchlist", help="管理和扫描当前工作区的多阶段盯盘计划")
    plans = watchlist.add_subparsers(dest="watch_action", required=True)
    for action, help_text in (("preview", "只读校验并预览计划"), ("put", "创建或替换计划"),
                              ("resolve", "回传复核结果")):
        command = plans.add_parser(action, help=help_text)
        command.add_argument("--stdin", required=True, action="store_true", help="从标准输入读取 JSON")
    automation = plans.add_parser("automation", help="查看自动盯盘状态或请求宿主办理委托")
    automation.add_argument("action", nargs="?", default="status", choices=("status", "enable", "disable"))
    plans.add_parser("list", help="查看计划和最近扫描情况").add_argument("--plan-id")
    for action, help_text in (("pause", "暂停"), ("resume", "从头恢复"), ("cancel", "取消")):
        control = plans.add_parser(action, help=help_text + "指定版本的计划")
        control.add_argument("--plan-id", required=True)
        control.add_argument("--revision", required=True, type=int)
    events = plans.add_parser("events", help="只读补取历史事件，检查 active 后处理")
    events.add_argument("--after", type=int, default=0, help="上次处理的游标，不含该条")
    events.add_argument("--limit", type=int, default=100, help="每页 1 至 100 条")
    run = plans.add_parser("run", help="前台轮询并逐行输出有效事件")
    run.add_argument("--once", action="store_true", help="只扫描一次，输出本轮摘要和新事件")
    run.add_argument("--interval", type=int, default=60, help="轮询秒数，至少 12 秒")
    run.add_argument("--after", type=int, help="从此游标之后补取，默认从启动时的最新游标开始")

    pulse = sub.add_parser("pulse", help="盘口、分时与指数快照，不触发账本同步")
    pulse.add_argument("symbols", nargs="?", default="ALL")
    pulse.add_argument("--no-breadth", action="store_true", help="跳过市场广度和成交额与上一交易日同期的比较")

    # 5. dossier (4D Market Intelligence + Position + Symbol Memory JSON)
    p_dossier = sub.add_parser(
        "dossier",
        help="拉取指定标的（或 ALL 全部在持标的）的四维走势/盘口资金/公告新闻/基本面数据包 (JSON)",
    )
    p_dossier.add_argument(
        "symbols",
        nargs="?",
        default="ALL",
        help="标的代码（如 600001.SH,510001.SH，默认 ALL 拉取全部在持标的）",
    )
    p_dossier.add_argument("--refresh", action="store_true", help="刷新报价、日线、资金流和公告新闻，6小时内的完整基本面或ETF重仓仍复用，增强搜索独立缓存")
    p_dossier.add_argument(
        "--web-search", action="store_true", help="同时附带博查/DeepSeek联网赛道催化搜索"
    )
    p_dossier.add_argument("--date", type=str, default=None, help="指定持仓快照日期")

    # 5b. search & fetch-url (Bocha + DeepSeek Search & Fetch API)
    p_search = sub.add_parser(
        "search", help="调用博查(Bocha)或DeepSeek Search API执行进阶财经搜索（带6h缓存）"
    )
    p_search.add_argument("query", type=str, help="搜索关键词（支持按板块聚合搜索以节省额度）")
    p_search.add_argument(
        "--provider",
        choices=("auto", "bocha", "deepseek"),
        default="auto",
        help="搜索引擎选择 (默认 auto: 时效搜索优先Bocha，全文检索优先DeepSeek)",
    )
    p_search.add_argument("--days", type=int, default=7, help="时间窗口天数 (1/7/30/365，默认 7)")
    p_search.add_argument("--count", type=int, default=6, help="返回条数 (默认 6)")
    p_search.add_argument(
        "--need-content", action="store_true", help="DeepSeek引擎下返回完整网页正文"
    )
    p_search.add_argument("--refresh", action="store_true", help="跳过6小时本地缓存强制重搜")

    p_fetch = sub.add_parser(
        "fetch-url", help="调用 DeepSeek Fetch API抓取研报/新闻URL全文Markdown"
    )
    p_fetch.add_argument("url", type=str, help="目标网页 URL")
    p_fetch.add_argument("--max-chars", type=int, default=8000, help="最大返回字符数")

    # 6. memory (show | set-profile | set-thesis | record-turn)
    p_mem = sub.add_parser("memory", help="读写独立于 Agent Harness 的持久化投资记忆与决策日志")
    mem_sub = p_mem.add_subparsers(dest="mem_action", required=True)

    pm_show = mem_sub.add_parser("show", help="查询投资人画像、个股逻辑卡与历史沟通决策 (FTS5)")
    pm_show.add_argument("--symbol", type=str, default=None, help="按股票/ETF代码过滤")
    pm_show.add_argument("--query", type=str, default=None, help="按全文检索关键词过滤")
    pm_show.add_argument("--limit", type=int, default=10, help="返回最大日志条数")

    for act_name, act_help in (
        ("set-profile", "更新投资人长期画像与多账户定位"),
        ("set-thesis", "创建或更新单只股票/ETF的投资逻辑与操作计划卡"),
        ("record-turn", "【每轮必调】将本轮讨论与决策结构化沉淀至仓库记忆层"),
    ):
        pm_w = mem_sub.add_parser(act_name, help=act_help)
        pm_w.add_argument("--data", type=str, default=None, help="内联 JSON 字符串")
        pm_w.add_argument(
            "--stdin", action="store_true", help="从标准输入读取 JSON（推荐避免转义问题）"
        )
        pm_w.add_argument(
            "--harness", type=str, default="cli-agent", help="当前接入的 Agent Harness 名称"
        )

    # 7. mcp
    server = sub.add_parser("mcp", help="启动本机 stdio 或需要 API Key 的 HTTP MCP 服务")
    server.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    server.add_argument("--host", default="127.0.0.1")
    server.add_argument("--port", type=int, default=8000)
    server.add_argument("--allowed-host", action="append", help="允许反向代理转发的 Host，可重复")
    oc = server.add_mutually_exclusive_group()
    oc.add_argument("--openclaw-lab", metavar="CONFIG", help="使用独立配置启动本地 OpenClaw 试点")
    oc.add_argument("--openclaw-investor", metavar="CONFIG", help="仅限本机预先登记的微信投资用户")

    auth = sub.add_parser("auth", help="密钥签发及本机 CLI 认证")
    actions = auth.add_subparsers(dest="auth_action", required=True)
    actions.add_parser("create-key", help="在服务主机签发新工作区密钥")
    actions.add_parser("list", help="列出本机工作区编号及密钥状态")
    for action in ("rotate", "revoke"):
        admin = actions.add_parser(action, help="在服务主机轮换或撤销密钥")
        admin.add_argument("user_id")
    login = actions.add_parser("login", help="验证并保存当前 CLI 的 API Key")
    login.add_argument("--stdin", action="store_true", help="从标准输入读取一行密钥")
    login.add_argument("--server", help="远程 MCP 地址，例如 https://example.org/mcp")
    actions.add_parser("logout", help="删除本机 CLI 登录凭证")
    actions.add_parser("whoami", help="显示当前模式和工作区，使用 API Key 时重新验证")

    # 8. status
    sub.add_parser("status", help="查看当前登录凭证、本地台账与持久化记忆仓库状态")
    return parser


def run_watchlist(cred: Credentials, args: argparse.Namespace) -> int:
    from . import mcp_server as api
    from .remote import call

    def invoke(tool, **params):
        if cred.server:
            result = call(cred, tool.__name__, **params)
        else:
            with local_workspace(cred):
                result = tool(**params)
        if "error" in result:
            raise ValueError(result["error"])
        return result

    def stream(cursor):
        if cursor is None:
            cursor = invoke(api.copilot_list_watch_plans)["latest_cursor"]
        calendar_unknown = False
        while True:
            summary = invoke(api.copilot_scan_watchlist)
            unknown = summary["session"] == "CALENDAR_UNKNOWN"
            if unknown and not calendar_unknown:
                print("CALENDAR_UNKNOWN 交易日历不可用，已暂停行情判断，请检查日历覆盖范围。", file=sys.stderr, flush=True)
            calendar_unknown = unknown
            while cursor < summary["latest_cursor"]:
                page = invoke(api.copilot_get_watch_events, after=cursor)
                for event in page["events"]:
                    if event.pop("active"):
                        event.pop("inactive_reason")
                        print(json.dumps(event, ensure_ascii=False, allow_nan=False), flush=True)
                cursor = page["next_cursor"]
                if not page["has_more"]:
                    break
            time.sleep(args.interval)

    action = args.watch_action
    payload_tools = {"preview": api.copilot_preview_watch_plan, "put": api.copilot_put_watch_plan,
                     "resolve": api.copilot_resolve_watch_review}
    if action in payload_tools:
        tool = payload_tools[action]
        params = _read_json_payload(None, True)
        try:
            signature(tool).bind(**params)
        except TypeError as exc:
            raise ValueError(f"盯盘参数不匹配，{exc}") from None
        result = invoke(tool, **params)
    elif action == "automation":
        result = invoke(api.copilot_watch_automation, action=args.action)
    elif action == "list":
        result = invoke(api.copilot_list_watch_plans, plan_id=args.plan_id)
    elif action == "events":
        result = invoke(api.copilot_get_watch_events, after=args.after, limit=args.limit)
    elif action == "run":
        if args.interval < 12:
            raise ValueError("轮询间隔至少 12 秒")
        if args.after is not None and (args.once or not 0 <= args.after < 2**63):
            raise ValueError("--after 仅用于前台轮询，游标须为非负整数")
        if not args.once:
            return stream(args.after)
        result = invoke(api.copilot_scan_watchlist)
    else:
        result = invoke(api.copilot_control_watch_plan, plan_id=args.plan_id,
                        revision=args.revision, action=action)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 0


def run_monitor_command(cred, args):
    from .market.alerts import new_events
    from .mcp_server import (
        copilot_execution_memo, copilot_get_alerts, copilot_get_decision_review,
        copilot_get_flash, copilot_get_portfolio_risk, copilot_get_trades,
    )
    from .remote import run_remote

    payload = _read_json_payload(None, True) if args.command == "memo" else None
    watch = args.command == "watch"
    if watch and args.interval < 12:
        raise ValueError("轮询间隔至少 12 秒")
    previous = set()
    while True:
        if cred.server:
            result = run_remote(cred, args, payload)
        else:
            with local_workspace(cred):
                if watch:
                    result = copilot_get_alerts()
                elif args.command == "risk":
                    result = copilot_get_portfolio_risk()
                elif args.command == "review":
                    result = copilot_get_decision_review(args.symbol, args.limit)
                elif args.command == "memo":
                    result = copilot_execution_memo(payload)
                elif args.command == "flash":
                    result = copilot_get_flash(args.keywords)
                else:
                    result = copilot_get_trades(args.start, args.end, args.local)
        if watch and not args.once:
            result = new_events(result, previous)
        if not watch or args.once or result["events"] or "error" in result:
            print(json.dumps(result, ensure_ascii=False, allow_nan=False), flush=True)
        if "error" in result:
            return 1
        if not watch or args.once:
            return 0
        time.sleep(args.interval)


def dispatch(args: argparse.Namespace) -> int:
    if args.command == "auth":
        return cmd_auth(args)
    if args.command == "mcp":
        return cmd_mcp(args)
    if args.command in ("brief", "dossier") and args.date is not None:
        if args.command == "brief" and args.sync:
            raise ValueError("实时同步不能指定日期，请单独读取历史快照")
        iso_date(args.date)
    cred = credentials(personal=args.personal)
    if args.command == "watchlist":
        return run_watchlist(cred, args)
    if args.command in ("watch", "flash", "trades", "memo", "risk", "review"):
        return run_monitor_command(cred, args)
    if cred.server:
        from .remote import run_remote

        payload = None
        if args.command == "memory" and args.mem_action != "show":
            payload = _read_json_payload(args.data, args.stdin)
        result = run_remote(cred, args, payload)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if "error" in result or result.get("ok") is False else 0

    with local_workspace(cred):
        if args.command == "connection":
            from .mcp_server import copilot_connection

            print(json.dumps(copilot_connection(args.action), ensure_ascii=False))
            return 0
        if args.command == "broker":
            grant = authorize() if args.action == "connect" else None
            print(json.dumps(manage_broker(grant), ensure_ascii=False))
            return 0
        commands = {
            "sync": cmd_sync,
            "brief": cmd_brief,
            "dossier": cmd_dossier,
            "pulse": cmd_pulse,
            "search": cmd_search,
            "fetch-url": cmd_fetch_url,
            "memory": cmd_memory,
            "status": cmd_status,
        }
        try:
            return commands[args.command](args)
        except BrokerError as exc:
            print(json.dumps(exc.as_result(), ensure_ascii=False, indent=2))
            return 1


def main() -> None:
    args = build_parser().parse_args()
    try:
        sys.exit(dispatch(args))
    except KeyboardInterrupt:
        sys.exit(130)
    except (AuthError, BrokerError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
