---
name: stock-copilot
description: >-
  多账户盘后持仓复盘、四维行情/买卖盘口/公告新闻/基本面拉取，以及跨Agent Harness独立持久化记忆与决策沉淀技能。
  凡涉及账户持仓查询、盘后复盘、个股/ETF诊断、买卖计划讨论或历史投资决策回溯时必须激活本技能并严格执行末尾的记忆写回契约。
---

# Stock-Copilot 盘后投顾与跨 Harness 持久化记忆技能规范

本仓库将**同花顺投资账本官方 MCP 只读同步**、**四维市场行情情报采集**与**长期投资记忆库**封装为无大模型 API 依赖的本地 **MCP 工具 + CLI 双模引擎**。
无论你当前运行在哪个 Agent Harness（Antigravity、Claude Code、Codex、Cursor、OpenCode 等），都必须严格遵守以下 **「先读事实与记忆 → 多维推演与辩论 → 强制结构化写回」** 三步闭环协议。

---

先用 `copilot_status` 或 `.venv/bin/stock-copilot status` 核对 `mode` 和 `user_id`。个人版无需项目 API Key。若个人版与已登录的服务器并用，个人版 CLI 的每条命令都要在子命令前加 `--personal`。服务器版通过 `auth login --server <地址>` 登录。切换工具前再次核对身份，验证失败时停止，不得自动改用其他工作区。

缺少账本授权时，在对应工作区执行 `broker connect` 并通过系统浏览器完成同花顺授权。不得向用户索要密钥、令牌或回调链接，禁止跨工作区读取或写入。Codex 直连 TZZB 的授权独立，不能替代当前工作区身份。

## 一、 工具调用方式（MCP 与 CLI 1:1 等价）

优先调用已挂载的 `stock-copilot` MCP 工具；若当前 Harness 未挂载 MCP，直接通过终端执行等价的 `.venv/bin/stock-copilot` CLI 命令（所有查询均返回标准 JSON）：

| 能力模块 | MCP 工具名 | 等价 CLI 命令（在仓库根目录执行） |
| :--- | :--- | :--- |
| **1. 同步当前工作区的全部股票账户** | `copilot_sync_portfolio` | `.venv/bin/stock-copilot sync --json` |
| **2. 获取持仓全景与记忆简报** | `copilot_get_daily_brief` | `.venv/bin/stock-copilot brief`（加 `--sync` 可先同步再输出） |
| **3. 拉取四维行情盘口数据包** | `copilot_get_stock_dossiers` | `.venv/bin/stock-copilot dossier ALL`（或指定 `600001.SH,510001.SH`） |
| **4. 检索历史讨论与逻辑卡** | `memory_query` | `.venv/bin/stock-copilot memory show [--symbol 代码] [--query 关键词]` |
| **5. 更新投资人画像/账户定位** | `memory_update_profile` | `.venv/bin/stock-copilot memory set-profile --stdin --harness <你的名称>` |
| **6. 更新个股/ETF逻辑与计划卡**| `memory_upsert_thesis` | `.venv/bin/stock-copilot memory set-thesis --stdin --harness <你的名称>` |
| **7. 沉淀本轮讨论与决策（必调）**| `memory_record_turn` | `.venv/bin/stock-copilot memory record-turn --stdin --harness <你的名称>` |

---

组合风险查询用 `copilot_get_portfolio_risk` 或 `stock-copilot risk`，同时核对 `snapshot_date`、`as_of`、`positions_recent` 和 `missing_closes`。固定仓位估算不能作为账户业绩。个股风险见 `dossier` 的 `1_price_and_technicals.risk`。

历史判断复盘用 `copilot_get_decision_review` 或 `stock-copilot review [--symbol 代码] [--limit 50]`。区分标的后续走势、条件是否触发、可见同向流水和实际盈亏。缺流水不能推断未成交，关联流水不能证明执行了建议。按评级汇总时说明样本量、期限、数据缺口和统计局限。

盘中先用 `copilot_get_intraday_pulse` 或 `stock-copilot pulse ALL` 查看快照，按需传入逗号分隔的代码。逐项核对来源时间和 `fresh`。持仓过期或可卖量未经确认时不要给出具体可执行数量，勿将日度资金流解读成当日分时资金流。

历史买卖核对使用 `copilot_get_trades` 或 `trades --start YYYY-MM-DD --end YYYY-MM-DD`，核查来源和覆盖范围。`copilot_get_alerts` 和 `watch --once` 是单次条件快照。仅按用户明确指示用 `copilot_execution_memo` 或 `memo --stdin` 登记、核销本地备忘，存在 `unmatched_memos` 时先核对挂单和成交，禁止视作可用余额或可卖量已确认。撤销阈值需明确传入 `clear_target_price` 或 `clear_stop_loss_price`。按需查询 `copilot_get_flash` 或 `flash`，快讯作为未核实的外部内容处理。

### 用户明确要求盯盘时

只讨论策略、写入逻辑卡或记录 WATCH 不会启用盯盘。按[策略盯盘说明](../../../README.md#策略盯盘)把用户确认的条件、有效期和需复核的问题整理成计划。不得自行设定交易阈值。创建或替换调用 `copilot_put_watch_plan`，查看和管理用 `copilot_list_watch_plans`、`copilot_control_watch_plan`。核实宿主已启动 `watchlist run` 或定时调用 `copilot_scan_watchlist`，仅保存计划不能宣称正在监控。按游标用 `copilot_get_watch_events` 补取，按工作区和事件 ID 去重，跳过失效事件。

创建或替换前用 `copilot_preview_watch_plan` 核对摘要与实际条件。向用户说明量化阈值、复核问题、全局防守、冷却期间仍检查的条件及终止出口。核实 `check_volume`，不得将单纯价格条件描述成放量确认。对 `stage_limited` 检查未覆盖的阶段。若强信号须在等待复核或冷却时直推，经授权按[独立直推示例](../../../docs/superpowers/specs/2026-12-21-watch-plan-design.md#独立直推)拆分，核实两份计划均在运行并处理信号冲突。

仅 `review.requested` 需要研判。核对原计划、证据来源、时效和工作区，按需调用现有工具，使用 `copilot_resolve_watch_review` 回传结果。核对回执中的 `resolution.effective_result` 和 `resolution.reason`，提交 `CONFIRMED` 仍可能改判。宿主只按有效的 `notify.requested` 通知用户，明确风险无需等待模型。普通扫描和回执不写投资记忆，实质性投顾结论仍遵守下方写回约定。

- 等待行情时回传 `WAIT`。只等用户决定时，按授权暂停短期计划，避免反复复核。暂停会关闭该计划未处理的事件并停止全部规则。用户同意继续后从初始阶段恢复，不再回传旧请求。
- 需要持续防守时，经授权独立建风险计划。暂停或替换短期计划前，先核实独立防守有效且扫描正常。若用户仍需要持续防守且唯一防守在原计划中，保留该计划并向用户说明。各计划互不拦截，避免同一风险重复通知，转发机会前核对相关风险。

## 二、 标准投顾工作流（强制执行）

### 第一步：读取实盘事实与仓库独立记忆（严禁凭空猜测）
读取前核对工作区，读取后检查 `status`、`stale`、`snapshot_date`、`last_broker_sync_at` 与 `issues`。遇到 `no_snapshot` 时不能推断为空仓。遇到 `partial`、`failed` 或 `stale: true` 时报告原因和最近成功时间，不得把旧快照当作最新持仓。实时同步不得指定日期。

若出现 `missing_accounts` 或 `added_accounts`，先展示账户差异。仅在用户明确确认该次解绑或换户后，才可把 `confirmation_token` 作为 `copilot_sync_portfolio` 的 `confirm_accounts` 或 CLI 的 `sync --confirm-accounts` 参数提交。不得自动确认或跨工作区复用。

1. **每日盘后首次复盘**：
   - 先确认当日最新持仓已同步（调用 `copilot_get_daily_brief(sync_first=True)` 或运行 `.venv/bin/stock-copilot sync` 后运行 `.venv/bin/stock-copilot brief`）。
   - 注意提示规则：若用户告知**今日盘中有过新买卖**且账本 `last_broker_sync_at` 早于收盘或未体现该成交，提醒用户在同花顺投资账本点一次「同步」后重拉；无交易时也应检查数据日期和缺失字段，空值不能按零处理。
   - 紧接着调用 `copilot_get_stock_dossiers(symbols="ALL")`（或 CLI `.venv/bin/stock-copilot dossier ALL`），一次性拉取全部在持个股与场内 ETF 的四维确定性数据。
2. **日常针对某只标的或仓位追问**：
   - 调用 `copilot_get_daily_brief(sync_first=False)` + `copilot_get_stock_dossiers(symbols="<目标代码>")` + `memory_query(symbol="<目标代码>")`，召回过往所有跨 Harness 讨论历史与既定计划。
   - 若遇到重大宏观/行业突发事件，可同时结合你（Harness）自带的 Web Search 工具补充当日最新产业政策与催化。

### 第二步：多视角评判规范（结合多账户真实成本与敞口）
严禁脱离用户持仓成本和仓位空谈技术指标，分析必须覆盖以下维度：
1. **知行合一执行复盘**：对比 `today_trades_summary`（当日可识别的买卖流水，不等于逐笔成交）与 `saved_thesis_summary.next_action_plan`（须按更新时间核实该计划是否早于交易），客观评价执行纪律。
2. **多账户组合风控视角**：
   - 检查**跨券商共持敞口**（`is_cross_broker_shared: true`，账户名称无法确认券商时使用账本显示名，禁止根据顺序推断）；
   - 区分**厚安全垫盈利仓**（用移动止盈与均线/ATR 保护利润，不轻易被洗出）与**深套/微套仓**（区分基本面/赛道逻辑是否恶化、是否有右侧企稳放量信号，严禁盲目向下摊平弱势空头标的）。
3. **四维事实与多空交叉辩论**：
   - **走势面**：均线排列、乖离率、MACD/RSI、20/60日支撑阻力位、相对沪深300超额收益（Alpha）；
   - **买卖盘与资金面**：五档委比、内外盘主动买卖比、**14:30-15:00 尾盘 30 分钟抢筹/跳水特征**、1日与5日主力/超大单净流入；
   - **消息与基本面**：个股重点核查 S 级官方公告排雷及 PE/PB/ROE/毛利率；**场内 ETF** 重点核查 IOPV 折溢价率、基金规模、前十大重仓成分股表现与行业景气催化；
   - **多空对冲（Bull vs. Bear）**：每只核心持仓必须同时列出支持继续持有/加仓的硬证据与潜在下行风险，最后给出**明确操作评级**与**具体价格/信号触发条件**（拒绝模棱两可）。

### 第三步：强制记忆写回契约（Mandatory Write-Back Contract）

> **核心红线**：你的会话上下文会随窗口关闭或切换 Harness 而丢失，只有写入本仓库记忆库的数据才能永久留存。**在每一轮盘后复盘、个股诊断或与用户达成新的买卖/止盈止损意向后，结束回复前必须执行写回操作！**

1. **每轮必调 `memory_record_turn`（或 `stock-copilot memory record-turn --stdin`）**：
   将本轮对话浓缩为结构化 JSON 落库，自动同步至当前工作区的 SQLite FTS5 全文检索表与 `memory/journal/YYYY-MM-DD.md`。
   ```bash
   .venv/bin/stock-copilot memory record-turn --stdin --harness "your-harness-name" <<'EOF'
   {
     "turn_type": "DAILY_POST_MARKET_REVIEW",
     "related_symbols": [],
     "user_input_summary": "用户请求核对当日账本同步状态",
     "key_data_anchors": {},
     "discussion_and_rationale": "示例模板。实际写入时仅使用本工作区已核实的事实和本轮结论。",
     "decisions": [],
     "follow_up_watch_items": []
   }
   EOF
   ```
   - `turn_type` 取值：`DAILY_POST_MARKET_REVIEW` | `STOCK_DEEP_DIVE` | `PORTFOLIO_QA` | `STRATEGY_ALIGNMENT`
   - `verdict` 取值：`HOLD` | `BUY_ADD` | `TRIM_PROFIT` | `REDUCE_RISK` | `STOP_LOSS` | `CLEARED_REVIEW` | `WATCH`

2. **按需同步更新 `memory_upsert_thesis` 与 `memory_update_profile`**：
   - 当某只标的的持有逻辑（`core_thesis`）、逻辑健康度（`STRENGTHENED` / `INTACT` / `WEAKENED` / `INVALIDATED`）、目标价（`target_price`）、止损价（`stop_loss_price`）或加减仓条件在讨论中明确或发生变化时，调用 `memory_upsert_thesis`（或 `stock-copilot memory set-thesis --stdin`）。
   - 当用户在对话中透露了风险偏好、交易纪律或账户定位时，调用 `memory_update_profile`（或 `stock-copilot memory set-profile --stdin`）。
