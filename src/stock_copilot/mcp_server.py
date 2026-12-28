"""MCP (Model Context Protocol) stdio and HTTP server for Stock-Copilot.

Allows any MCP-compatible Agent Harness (Claude Code, Claude Desktop, Cursor,
Antigravity, Codex, OpenCode, Windsurf) to:
1. Sync & query real-time/post-market multi-account holdings and stock transactions;
2. Pull 4-dimensional market intelligence (trend/technicals, 5-level orderbook & capital flow,
   official announcements & news, stock fundamentals / ETF top holdings & IOPV);
3. Read and write back structured persistent memory (`investor_profile`, `stock_thesis_cards`,
   and `decision_journal`) independent of the harness's own ephemeral session memory.
"""

from __future__ import annotations

from inspect import signature
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import StrictInt

from .auth import credentials, local_workspace, workspace
from .config import iso_date
from .context_builder import CopilotContextService
from .executions import record_memo
from .ledger_db import LedgerDatabase
from .market.alerts import flash, scan
from .market.risk import portfolio_risk
from .review import decision_review
from .sync.tzzb_adapter import trade_history
from .sync.oauth import BrokerError, token_path
from .watch import store as watch


class PortfolioMCPServer(MCPServer):
    """Validate raw tool arguments before the SDK can silently drop extra keys."""

    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            if tool.name in _PORTFOLIO_PARAMS:
                tool.input_schema["additionalProperties"] = False
        return tools

    async def call_tool(self, name, arguments, context=None):
        if name in _PORTFOLIO_PARAMS:
            if arguments.keys() - _PORTFOLIO_PARAMS[name]:
                raise ToolError("工具参数未声明")
            # The SDK parses JSON strings before validation, including "null" for optional IDs.
            if "plan" in arguments and not isinstance(arguments["plan"], dict):
                raise ToolError("plan 必须是对象")
            if isinstance(arguments.get("revision"), str):
                raise ToolError("revision 必须是整数")
            pid = arguments.get("plan_id")
            if pid is not None and (not isinstance(pid, str) or pid.strip() == "null"):
                raise ToolError("无效的计划 ID")
            if "snapshot_date" in arguments and arguments.get("sync_first"):
                raise ToolError("实时同步不能指定日期")
            if arguments.get("snapshot_date") is not None:
                try:
                    iso_date(arguments["snapshot_date"])
                except (ValueError, TypeError):
                    raise ToolError("日期必须为有效的 YYYY-MM-DD") from None
        return await super().call_tool(name, arguments, context)


mcp = PortfolioMCPServer(
    name="stock-copilot",
    title="Stock-Copilot Multi-Account Data & Persistent Memory Engine",
    description=(
        "当前工作区的投资账本盘后持仓同步、四维行情/盘口/公告/基本面拉取、"
        "以及跨Agent Harness持久化的投资逻辑与决策记忆引擎。"
    ),
    version="0.2.0",
)


def _service() -> CopilotContextService:
    workspace()
    return CopilotContextService()


@mcp.tool(
    name="copilot_status",
    description="返回个人或服务器模式、当前工作区及账本状态，不含凭证或服务器路径。",
)
def copilot_status() -> dict[str, Any]:
    ws = workspace()
    return {
        "mode": ws.mode,
        "user_id": ws.user_id,
        "broker_credentials_saved": token_path().is_file(),
        **LedgerDatabase().sync_status(),
    }


@mcp.tool(
    name="copilot_sync_portfolio",
    description="只读同步当前持仓。若报告账户减少或替换，仅在用户确认所列变动后，将 confirmation_token 作为 confirm_accounts 传入重试。",
)
def copilot_sync_portfolio(confirm_accounts: str | None = None) -> dict[str, Any]:
    try:
        return _service().get_portfolio_context(sync_first=True, confirm_accounts=confirm_accounts)
    except BrokerError as exc:
        return exc.as_result()


@mcp.tool(
    name="copilot_get_daily_brief",
    description=(
        "【每次会话必调入口】获取多账户合并资产概览、跨账户共持敞口分析、各股/ETF成本安全垫、"
        "当日买卖流水、持久化的投资人画像、个股逻辑卡与最近沟通决策历史。请核对 broker_warnings 与 positions_recent。"
    ),
)
def copilot_get_daily_brief(
    sync_first: bool = False,
    snapshot_date: str | None = None,
    recent_journal_limit: int = 8,
) -> dict[str, Any]:
    try:
        return _service().get_portfolio_context(
            snapshot_date=snapshot_date,
            sync_first=sync_first,
            recent_journal_limit=recent_journal_limit,
        )
    except BrokerError as exc:
        return exc.as_result()


@mcp.tool(
    name="copilot_get_stock_dossiers",
    description=(
        "拉取指定标的（传 'ALL' 则自动拉取当前多账户全部在持股票与ETF，也可传逗号分隔如 '600001.SH,510001.SH'）"
        "的四维深度数据包：1.走势、技术指标、波动率、最大回撤及沪深300 Beta；2.收盘五档买卖盘口、内外盘、尾盘30分钟异动与主力资金流；"
        "3.官方公告与财经新闻；4.个股财务估值或ETF规模/折溢价/前十大重仓股，并附带该股持仓成本与历史讨论记忆。"
        "force_refresh_market 刷新报价、日线、资金流和公告新闻，6小时内的完整基本面或ETF重仓仍复用，增强搜索独立缓存。"
    ),
)
def copilot_get_stock_dossiers(
    symbols: str = "ALL",
    snapshot_date: str | None = None,
    force_refresh_market: bool = False,
    include_web_search: bool = False,
) -> dict[str, Any]:
    sym_list = (
        ["ALL"]
        if symbols.strip().upper() in ("", "ALL")
        else [s.strip() for s in symbols.split(",") if s.strip()]
    )
    return _service().get_stock_dossiers(
        symbols=sym_list,
        snapshot_date=snapshot_date,
        force_refresh_market=force_refresh_market,
        include_web_search=include_web_search,
    )


@mcp.tool(description="按 snapshot_date 的完整快照固定权重估算近60日波动率、相关性、风险贡献和沪深300 Beta。as_of 为行情截止日，请另查 broker_warnings 核对持仓时效。结果不代表实际账户收益。")
def copilot_get_portfolio_risk() -> dict[str, Any]:
    return portfolio_risk(_service().get_portfolio_context(recent_journal_limit=0))


@mcp.tool(description="只读复盘最近1至200轮决策后5/20/60日表现、相对沪深300的超额及本地同向流水。无流水不能推断未成交。")
def copilot_get_decision_review(symbol: str = "", limit: int = 50) -> dict[str, Any]:
    return decision_review(_service(), symbol, limit)


@mcp.tool(description="批量盘口、指数、分钟线、资金流和板块。ALL 使用当前工作区已保存的持仓，不同步账本。仅 fresh 为真的报价用于盘中触发。")
def copilot_get_intraday_pulse(
    symbols: str = "ALL", include_market_breadth: bool = True,
) -> dict[str, Any]:
    return _service().get_intraday_pulse(symbols, include_market_breadth)


@mcp.tool(description="仅按用户明确要求在本地登记挂单或已成交备忘，不向券商提交委托。字段 ref/account_key/symbol/direction(BUY或SELL)/state(PENDING或FILLED)/shares/price。以 resolve 指定编号手动核销。")
def copilot_execution_memo(memo: dict[str, Any]) -> dict[str, Any]:
    return record_memo(LedgerDatabase(), memo)


@mcp.tool(description="只读查询日期区间内可识别的买卖流水，不修改持仓或交易历史。local 只查询已保存日期。")
def copilot_get_trades(start: str, end: str, local: bool = False) -> dict[str, Any]:
    try:
        return trade_history(start, end, local)
    except BrokerError as exc:
        return exc.as_result()


@mcp.tool(description="按逗号分隔关键词过滤最近的财联社电报，内容仅供核实。")
def copilot_get_flash(keywords: str = "") -> dict[str, Any]:
    return flash(_service().market.cache_dir, keywords)


@mcp.tool(description="单次扫描最近持仓的有效行情条件。均价上方或下方表示当前状态，跨次比较才表示穿越。")
def copilot_get_alerts() -> dict[str, Any]:
    return scan(_service())


def _watch_call(fn, *args):
    try:
        return fn(*args)
    except watch.WatchError as exc:
        return {"error": str(exc)}


@mcp.tool(description=(
    "只读预览与 put 相同的 plan 对象，返回规范化规则、各阶段扫描字段、复核和终止阶段。"
    "stage_notifications 只列普通阶段直推。核对 stage_limited 的未覆盖阶段和 check_volume 量能提示。"
    "需在复核或冷却期间持续判断的直推条件应独立建计划。预览不保存、不取行情。"
))
def copilot_preview_watch_plan(plan: dict[str, Any]) -> dict[str, Any]:
    return _watch_call(watch.preview, plan)


@mcp.tool(description=(
    "先用 copilot_preview_watch_plan 核对执行范围，仅按用户明确要求创建盯盘计划。替换须指定 plan_id 和 revision，重试沿用 request_id。宿主另行启动扫描。经授权可单独建立持续防守计划，计划之间互不拦截。"
    "plan 必填 symbol、valid_from 和 valid_until（带时区 ISO 时间）、initial（初始阶段名）、states（阶段名到对象）。"
    '单次风险示例（持续防守应在风险解除后跳回观察）{"transitions":[{"when":{"lte":["quote.price",9.6]},"to":"end","notify":"risk"}]}，'
    '结束阶段 {"terminal":true}。可选 guards 为优先跳转数组。阶段可设 timeout={"seconds":120,"to":"end"}。'
    "复核阶段须有 question、timeout 和 on_result，后者把 CONFIRMED、WAIT、INVALIDATED、INSUFFICIENT_DATA "
    "各映射为含 to 的跳转，仅 CONFIRMED 可附 notify=opportunity。"
    "条件支持 all/any/not、time_in、lt/lte/gt/gte/eq/between、consecutive_1m。"
    "可用 quote.price/change_pct/etf_premium_discount_pct、minute.vwap/volume_5m_vs_prior/change_{5,15,30}m_pct、"
    "levels.high/low、连续分钟条件中的 bar.close/vwap。数值仅作示例，阈值以用户确认为准。"
))
def copilot_put_watch_plan(
    request_id: str, plan: dict[str, Any], plan_id: str | None = None, revision: StrictInt | None = None,
) -> dict[str, Any]:
    return _watch_call(watch.put, request_id, plan, plan_id, revision)


@mcp.tool(description=(
    "按需筛选盯盘计划，查看阶段、检查次数、最近缺失时间与字段、最长连续缺失次数及待复核事件。"
    "scan_stats 汇总整个工作区北京时间当日的轮次、耗时、缺失率、首次扫描和扣除午休的最大间隔秒数。"
))
def copilot_list_watch_plans(plan_id: str | None = None) -> dict[str, Any]:
    return _watch_call(watch.plans, plan_id)


@mcp.tool(description="按授权暂停、恢复或取消指定版本。暂停会关闭未处理事件并停止该计划的防守，需持续防守时先核实独立风险计划。恢复从初始阶段开始。")
def copilot_control_watch_plan(
    plan_id: str, revision: StrictInt, action: Literal["pause", "resume", "cancel"],
) -> dict[str, Any]:
    return _watch_call(watch.control, plan_id, revision, action)


@mcp.tool(description="扫描一次并保存进度，返回耗时毫秒和行情缺失的计划数。review.requested 需复核，notify.requested 由宿主转达。已配置 Webhook 时会投递事件，按 event_id 去重。")
def copilot_scan_watchlist() -> dict[str, Any]:
    return _watch_call(watch.scan)


@mcp.tool(description="只读补取游标之后的盯盘事件，每页 1 至 100 条。仅 active 为真的事件仍需处理。已复核事件可含 resolution。")
def copilot_get_watch_events(after: StrictInt = 0, limit: StrictInt = 100) -> dict[str, Any]:
    return _watch_call(watch.events, after, limit)


@mcp.tool(description="回传复核结果和简短依据。等行情用 WAIT，只等用户决定时可按授权暂停短期计划。resolution 给出实际结果和改判原因。仅按有效的 notify.requested 通知用户。")
def copilot_resolve_watch_review(
    event_id: str, revision: StrictInt,
    result: Literal["CONFIRMED", "WAIT", "INSUFFICIENT_DATA", "INVALIDATED"], rationale: str,
) -> dict[str, Any]:
    return _watch_call(watch.resolve, event_id, revision, result, rationale)


_PORTFOLIO_PARAMS = {
    fn.__name__: signature(fn).parameters.keys()
    for fn in (copilot_sync_portfolio, copilot_get_daily_brief, copilot_get_stock_dossiers,
               copilot_get_intraday_pulse, copilot_get_trades, copilot_get_flash, copilot_get_alerts,
               copilot_execution_memo, copilot_get_portfolio_risk, copilot_get_decision_review,
               copilot_preview_watch_plan, copilot_put_watch_plan, copilot_list_watch_plans,
               copilot_control_watch_plan,
               copilot_scan_watchlist, copilot_get_watch_events, copilot_resolve_watch_review)
}


@mcp.tool(
    name="copilot_web_search",
    description=(
        "进阶财经联网搜索（支持博查 Bocha 时效搜索 + DeepSeek Search API 高权威重排双引擎，内置6小时本地缓存节省额度）。"
        "适合按赛道/主题聚合搜索（如一次搜 '科创芯片 半导体 最新政策催化' 覆盖整个板块，避免逐只重复消耗额度）。"
        "provider 可选: 'auto' | 'bocha' | 'deepseek'；days 控制时间窗口（1=一天内，7=一周内，30=一月内）。"
    ),
)
def copilot_web_search(
    query: str,
    provider: str = "auto",
    days: int = 7,
    max_results: int = 6,
    need_content: bool = False,
    force_refresh: bool = False,
) -> dict[str, Any]:
    prov = provider if provider in ("auto", "bocha", "deepseek") else "auto"
    return _service().market.web_search.search(
        query=query,
        provider=prov,  # type: ignore[arg-type]
        days=days,
        max_results=max_results,
        need_content=need_content,
        force_refresh=force_refresh,
    )


@mcp.tool(
    name="copilot_fetch_url",
    description=(
        "进阶网页/研报全文精读工具：优先调用 DeepSeek Fetch API (`/v1/tools/fetch`) 将目标新闻或机构研报 URL "
        "转化为干净 Markdown 正文，带6小时缓存。"
    ),
)
def copilot_fetch_url(url: str, max_chars: int = 8000) -> dict[str, Any]:
    return _service().market.web_search.fetch_url_markdown(url=url, max_chars=max_chars)


@mcp.tool(
    name="memory_query",
    description=(
        "查询独立沉淀在仓库中的持久化投资记忆：包含投资人画像、所有或指定个股的逻辑卡片(StockThesisCard)，"
        "以及支持按股票代码或关键词(FTS5全文检索)查询过往跨会话讨论与决策日志。"
    ),
)
def memory_query(
    symbol: str = "",
    keyword: str = "",
    limit: int = 10,
) -> dict[str, Any]:
    memory = _service().memory
    profile = memory.get_profile()
    theses = [memory.get_thesis(symbol)] if symbol.strip() else memory.list_theses()
    journal = memory.query_journal(
        symbol=symbol or None,
        keyword=keyword or None,
        limit=limit,
    )
    return {
        "investor_profile": profile.model_dump(),
        "thesis_cards": [t.model_dump() for t in theses if t is not None],
        "decision_journal": [j.model_dump() for j in journal],
    }


@mcp.tool(
    name="memory_update_profile",
    description=(
        "更新并持久化投资人长期画像与多账户策略定位（如风险容忍度、交易风格、账户定位、交易铁律）。"
    ),
)
def memory_update_profile(
    risk_tolerance: str | None = None,
    trading_style: str | None = None,
    account_strategies: dict[str, str] | None = None,
    standing_rules: list[str] | None = None,
    notes: str | None = None,
    harness: str = "mcp-agent",
) -> dict[str, Any]:
    updated = _service().memory.update_profile(
        {
            "risk_tolerance": risk_tolerance,
            "trading_style": trading_style,
            "account_strategies": account_strategies,
            "standing_rules": standing_rules,
            "notes": notes,
        },
        harness=harness,
    )
    return {"status": "saved", "investor_profile": updated.model_dump()}


@mcp.tool(
    name="memory_upsert_thesis",
    description=(
        "创建或更新单只股票/ETF的持久化投资逻辑与操作计划卡（StockThesisCard），同步写入SQLite与Markdown镜像。"
        "thesis_health 可选: STRENGTHENED / INTACT / WEAKENED / INVALIDATED / UNASSESSED；"
        "status 可选: HOLDING / WATCHING / CLEARED。"
    ),
)
def memory_upsert_thesis(
    symbol: str,
    name: str | None = None,
    status: str | None = None,
    core_thesis: str | None = None,
    thesis_health: str | None = None,
    bull_factors: list[str] | None = None,
    bear_risks: list[str] | None = None,
    target_price: float | None = None,
    stop_loss_price: float | None = None,
    clear_target_price: bool = False,
    clear_stop_loss_price: bool = False,
    add_condition: str | None = None,
    trim_condition: str | None = None,
    next_action_plan: str | None = None,
    harness: str = "mcp-agent",
) -> dict[str, Any]:
    card = _service().memory.upsert_thesis(
        {
            "symbol": symbol,
            "name": name,
            "status": status,
            "core_thesis": core_thesis,
            "thesis_health": thesis_health,
            "bull_factors": bull_factors,
            "bear_risks": bear_risks,
            "target_price": target_price,
            "stop_loss_price": stop_loss_price,
            "clear_target_price": clear_target_price,
            "clear_stop_loss_price": clear_stop_loss_price,
            "add_condition": add_condition,
            "trim_condition": trim_condition,
            "next_action_plan": next_action_plan,
        },
        harness=harness,
    )
    return {"status": "saved", "thesis_card": card.model_dump()}


@mcp.tool(
    name="memory_record_turn",
    description=(
        "【强制写回工具】在每轮盘后复盘或与用户的投顾对话给出结论时调用，将本轮用户诉求、核心数据锚点、"
        "多维推演逻辑、结构化操作建议(decisions)与待跟踪观察项独立沉淀至仓库 SQLite FTS5 与 Markdown 日志中。"
        "decisions 每项格式: {symbol, name, verdict(HOLD/BUY_ADD/TRIM_PROFIT/REDUCE_RISK/STOP_LOSS/CLEARED_REVIEW/WATCH), trigger_condition, rationale}。"
    ),
)
def memory_record_turn(
    user_input_summary: str,
    discussion_and_rationale: str,
    turn_type: str = "PORTFOLIO_QA",
    related_symbols: list[str] | None = None,
    key_data_anchors: dict[str, Any] | None = None,
    decisions: list[dict[str, Any]] | None = None,
    follow_up_watch_items: list[str] | None = None,
    harness: str = "mcp-agent",
) -> dict[str, Any]:
    rec = _service().memory.record_turn(
        {
            "harness": harness,
            "turn_type": turn_type,
            "related_symbols": related_symbols or [],
            "user_input_summary": user_input_summary,
            "key_data_anchors": key_data_anchors or {},
            "discussion_and_rationale": discussion_and_rationale,
            "decisions": decisions or [],
            "follow_up_watch_items": follow_up_watch_items or [],
        }
    )
    return {
        "status": "recorded",
        "turn_id": rec.turn_id,
        "journal_markdown": f"journal/{rec.session_date}.md",
        "record": rec.model_dump(),
    }


def run_mcp_stdio(*, personal: bool = False) -> None:
    """Keep the personal workspace or locally validated key fixed for this process."""
    with local_workspace(credentials(personal=personal)):
        mcp.run(transport="stdio")


if __name__ == "__main__":
    run_mcp_stdio()
