# Stock-Copilot 工作区规范

Stock-Copilot 通过 CLI 和 MCP 提供只读账本同步、行情查询和投资记忆。每个 API Key 对应独立工作区，用户的券商、账户数量和投资偏好由当前工作区的数据决定。

## 仓库开发

- 使用 Python 3.11 或更高版本和 uv。在仓库根目录执行 `uv sync --locked` 安装依赖，执行 `uv run --locked pytest -q` 运行测试。
- 入口位于 `src/stock_copilot/cli.py` 和 `src/stock_copilot/mcp_server.py`。变更公共行为时，同时检查本地 CLI、远程 CLI、stdio MCP 和 HTTP MCP。
- 测试使用临时工作区、模拟上游和合成数据。代码审查、开发和测试不需要读取实盘或写入投资记忆。
- 提交前检查 `git diff --cached` 和 `git status --short`。严禁提交 `.data/`、`.env`、本机 `.mcp.json`、API Key、OAuth 凭证、真实账本、个人投资记忆和日志。示例配置只使用占位符。

## 账户边界

- 本地命令通过 `auth login` 选择工作区，远程请求通过认证头选择工作区。禁止使用工具参数、用户提供的路径或账户名称绕过认证。不得跨工作区读取或写入。
- 各工作区分别向同花顺授权。券商通道只允许查询，禁止委托交易。所有操作建议仅供用户人工决策参考。
- 发生账户减少或替换时先展示差异。只有用户明确确认后，才可提交本次变更的确认码。保留失败前的完整快照，不得把旧数据当成最新持仓。

## 投资相关任务

1. **先阅读技能。** 涉及持仓查询、盘后复盘、个股或 ETF 研判、操作建议及历史决策讨论时，必须先阅读并遵循 [stock-copilot 技能](.agents/skills/stock-copilot/SKILL.md)。
2. **核实数据。** 通过 `copilot_status` 或 `.venv/bin/stock-copilot status` 核对工作区。回答前使用 `copilot_get_daily_brief`、`copilot_get_stock_dossiers` 或等价的 CLI `brief`、`dossier` 取得确定性数据与历史记忆。说明数据日期、缺失项和同步异常。不得编造价格、成本、盈亏、技术指标或财务数字。
3. **结构化写回。** 每轮产生实质性投资分析、投顾问答结论或买卖计划调整后，回复结束前必须调用 `memory_record_turn` 或 `.venv/bin/stock-copilot memory record-turn --stdin` 保存决策。偏好或持有逻辑、目标价、止损位变化时，按需调用 `memory_update_profile` 和 `memory_upsert_thesis`。
4. **核对写入结果。** 投资偏好、`StockThesisCard` 与 `TurnDecisionRecord` 由服务写入当前工作区的 SQLite 台账和 `memory/`。默认路径为 `.data/users/<user_id>/`。若写入失败，明确说明未保存的内容。
