# Stock-Copilot 工作区规范

Stock-Copilot 通过 CLI 和 MCP 提供只读账本同步、行情查询和投资记忆。个人版使用本机工作区，服务器版每个 API Key 对应独立工作区。用户的券商、账户数量和投资偏好由当前工作区的数据决定。

## 仓库开发

- 开发文档和计划统一放在 [docs/dev/](docs/dev/)，包括设计方案、研发计划、调研、验证记录和验收文档。新增或移动文档时同步更新[索引](docs/dev/2026-12-23-index.md)、链接和测试引用。文件名采用 `YYYY-MM-DD-英文短名.md`，英文短名用小写字母和连字符。一级标题以同一日期开头。日期取文档首次编写日，后续修订保留原日期。面向用户的使用和部署说明保留在 `README.md` 或 `docs/` 根目录。
- Stock-Copilot 只通过通用 CLI 和 MCP 为 Agent 提供工具，不绑定特定 Agent、模型或消息渠道。外部 Agent 负责调度、主观研判和用户通知。盯盘工具负责重复轮询、判断可量化条件和事件去重，通过结构化事件或回调减少 Agent 调用。
- 使用 Python 3.11 或更高版本和 uv。在仓库根目录执行 `uv sync --locked` 安装依赖，执行 `uv run --locked pytest -q` 运行测试。
- 入口位于 `src/stock_copilot/cli.py` 和 `src/stock_copilot/mcp_server.py`。变更公共行为时，同时检查本地 CLI、远程 CLI、stdio MCP 和 HTTP MCP。
- 测试使用临时工作区、模拟上游和合成数据。代码审查、开发和测试不需要读取实盘或写入投资记忆。
- 提交前检查 `git diff --cached` 和 `git status --short`。严禁提交 `.data/`、`.env`、本机 `.mcp.json`、API Key、OAuth 凭证、真实账本、个人投资记忆和日志。示例配置只使用占位符。

## 账户边界

- 个人版使用本地 CLI 或 stdio，不需要项目 API Key。未配置凭证时默认进入个人工作区，`--personal` 可明确指定该工作区。服务器版使用 `auth login` 或环境凭证，HTTP 每次请求都必须通过认证。禁止在验证失败时自动切换工作区。
- 切换 CLI 和 MCP 前核对 `mode` 和 `user_id` 一致。禁止使用工具参数、用户提供的路径或账户名称绕过认证。不得跨工作区读取或写入。
- 各工作区分别向同花顺授权。券商通道只允许查询，禁止委托交易。所有操作建议仅供用户人工决策参考。
- 发生账户减少或替换时先展示差异。只有用户明确确认后，才可提交本次变更的确认码。保留失败前的完整快照，不得把旧数据当成最新持仓。

## 投资相关任务

1. **先阅读技能。** 涉及持仓查询、盘后复盘、个股或 ETF 研判、操作建议及历史决策讨论时，必须先阅读并遵循 [stock-copilot 技能](.agents/skills/stock-copilot/SKILL.md)。
2. **核实数据。** 通过 `copilot_status` 或 `.venv/bin/stock-copilot status` 核对工作区。回答前使用 `copilot_get_daily_brief`、`copilot_get_stock_dossiers` 或等价的 CLI `brief`、`dossier` 取得确定性数据与历史记忆。说明数据日期、缺失项和同步异常。不得编造价格、成本、盈亏、技术指标或财务数字。
3. **结构化写回。** 每轮产生实质性投资分析、投顾问答结论或买卖计划调整后，回复结束前必须调用 `memory_record_turn` 或 `.venv/bin/stock-copilot memory record-turn --stdin` 保存决策。偏好或持有逻辑、目标价、止损位变化时，按需调用 `memory_update_profile` 和 `memory_upsert_thesis`。
4. **核对写入结果。** 投资偏好、`StockThesisCard` 与 `TurnDecisionRecord` 由服务写入当前工作区的 SQLite 台账和 `memory/`。个人版默认位于 `.data/personal/`，服务器版位于 `.data/users/<user_id>/`。若写入失败，明确说明未保存的内容。
