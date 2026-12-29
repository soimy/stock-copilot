# 投资研判与复盘

## 核对数据和原计划

- **盘后首次复盘**　先用 `copilot_get_daily_brief({"sync_first":true})` 核实持仓，再用 `copilot_get_stock_dossiers({"symbols":"ALL"})` 查询全部在持标的。如果用户提到当日交易，但券商时间早于收盘或未体现成交，请本人在同花顺投资账本同步后重查。
- **追问个股**　当轮已有可用的最新持仓时，用 `copilot_get_stock_dossiers({"symbols":"510300"})` 和 `memory_query({"symbol":"510300"})` 补充标的资料和历史计划。重大事件可按需用 `copilot_web_search({"query":"半导体行业政策","days":7})` 核实。

组合风险查询用 `copilot_get_portfolio_risk`，同时核对 `snapshot_date`、`as_of`、`positions_recent` 和 `missing_closes`。固定仓位估算不能作为账户业绩。个股风险见 `dossier` 的 `1_price_and_technicals.risk`。

历史判断复盘用 `copilot_get_decision_review`。区分标的后续走势、条件是否触发、可见同向流水和实际盈亏。缺流水不能推断未成交，关联流水不能证明执行了建议。按评级汇总时说明样本量、期限、数据缺口和统计局限。

## 完整持仓复盘

1. 对比 `today_trades_summary` 与 `saved_thesis_summary.next_action_plan`。核实计划更新时间早于交易，说明当日可识别流水与逐笔成交的区别。
2. 用 `is_cross_broker_shared` 检查跨券商共持敞口。券商无法确认时使用账本显示名，不按账户顺序推断。盈利仓结合移动止盈、均线和 ATR 评估利润保护。亏损仓核对基本面变化及企稳放量信号，避免盲目摊平。
3. 按可用数据交叉核对以下证据，缺失时说明影响。
   - 走势包括均线排列、乖离率、MACD/RSI、20/60 日支撑阻力和相对沪深 300 超额收益。
   - 盘口包括五档委比、内外盘、14:30–15:00 尾盘特征、1 日与 5 日主力及超大单净流入。核对资金流来源与口径，切源后不要跨源拼接或比较净额。
   - 个股重点核查官方公告及 PE、PB、ROE、毛利率。场内 ETF 核查 IOPV 折溢价、规模、前十大成分股表现和行业催化。
4. 对每只核心持仓同时列出支持持有或加仓的证据和下行风险。给出明确评级与可核实的价格或信号触发条件。证据不足时明确待核实项，不虚构阈值。

## 保存本轮判断

按入口的写回规则调用 `memory_record_turn` 并核实回执。以下 JSON 仅示范参数，实际写入使用本轮事实和结论。没有具体买卖决策时保留空的 `decisions`。

```json
{
  "turn_type": "DAILY_POST_MARKET_REVIEW",
  "related_symbols": [],
  "user_input_summary": "用户希望复盘持仓集中度",
  "key_data_anchors": {},
  "discussion_and_rationale": "已核对合并持仓，讨论了跨账户共持带来的集中风险。",
  "decisions": [],
  "follow_up_watch_items": []
}
```

- `turn_type` 可选 `DAILY_POST_MARKET_REVIEW`、`STOCK_DEEP_DIVE`、`PORTFOLIO_QA`、`STRATEGY_ALIGNMENT`。
- `verdict` 可选 `HOLD`、`BUY_ADD`、`TRIM_PROFIT`、`REDUCE_RISK`、`STOP_LOSS`、`CLEARED_REVIEW`、`WATCH`。
- 逻辑健康度可选 `STRENGTHENED`、`INTACT`、`WEAKENED`、`INVALIDATED`。
