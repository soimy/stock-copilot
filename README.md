# Stock-Copilot

Stock-Copilot 通过同花顺投资账本官方 MCP 只读同步股票和场内 ETF，合并多个账户的持仓与当日买卖流水。你可以在终端查看盘后简报，也可以让支持 MCP 的客户端接着上次的投资讨论继续复盘。

- **多账户复盘**。汇总跨账户持仓、成本和仓位，保留每日快照。账户缺失或市值异常时保留上次完整数据。
- **工作区隔离**。每位用户有独立的 API Key、同花顺 OAuth 授权、SQLite 台账和投资记忆。适合本机使用或小规模单机部署。
- **客户端接入**。支持 CLI、stdio MCP 和 Streamable HTTP MCP。基础功能无需大模型 API Key，第三方搜索可选。

项目处于早期开发阶段，仅提供查询和记录功能，不提供交易委托。部署前请阅读[数据存储与访问边界](docs/multi-user.md#存储与边界)。

## 本机首次使用

需要 Git、Python 3.11 或更高版本和 [uv](https://docs.astral.sh/uv/)。在 macOS 或 Linux 终端执行以下命令。

```bash
git clone https://github.com/soimy/stock-copilot.git
cd stock-copilot
uv sync --locked
export PATH="$PWD/.venv/bin:$PATH"
stock-copilot auth create-key
```

妥善保存只显示一次的 API Key。执行 `auth login` 时在隐藏输入提示中粘贴它。每次 `create-key` 都会创建新工作区，后续使用无需重复签发。

```bash
stock-copilot auth login
stock-copilot broker connect
stock-copilot sync
stock-copilot brief
```

`auth login` 选择 Stock-Copilot 工作区。`broker connect` 在本机默认浏览器打开同花顺授权页，请确认当前登录的是自己的账户。每个新工作区需单独授权。OAuth 自动刷新失败时可再次执行 `broker connect`。

已有服务器的用户请直接执行 `stock-copilot auth login --server https://stocks.example.com/mcp`，再执行 `broker connect`。服务端签发 Key、代理配置及凭证存储见[多用户部署与认证](docs/multi-user.md)。

## 常用命令

| CLI | MCP 工具 | 作用 |
|---|---|---|
| `status` | `copilot_status` | 查看工作区、授权文件状态、最近同步结果和时间 |
| `sync` | `copilot_sync_portfolio` | 同步全部股票账户，按北京时间记录当前快照 |
| `brief` | `copilot_get_daily_brief` | 读取最新快照、跨账户敞口、买卖流水及记忆。可加 `--sync` |
| `dossier ALL` | `copilot_get_stock_dossiers` | 获取持仓的行情和历史讨论，支持指定代码 |
| `memory show` | `memory_query` | 检索画像、计划和讨论记录 |
| `memory set-profile --stdin` | `memory_update_profile` | 更新投资偏好 |
| `memory set-thesis --stdin` | `memory_upsert_thesis` | 更新个股逻辑卡 |
| `memory record-turn --stdin` | `memory_record_turn` | 记录决策 |
| `search` / `fetch-url` | `copilot_web_search` / `copilot_fetch_url` | 可选的第三方搜索与正文抓取，见 [.env.example](.env.example) |

读取历史快照用 `brief --date YYYY-MM-DD` 或 `dossier ALL --date YYYY-MM-DD`。日期只选择本地持仓快照，行情仍按查询时点获取。实时同步不接受日期，`brief --sync` 也不能加 `--date`。

## 同步结果与账户变更

用 `stock-copilot status` 查看最近一次同步。首次同步请核对账户列表。之后每次同步都与本工作区最近一次成功的账户集合比较，跨日也会检查。新增账户自动纳入。

| `status` | 含义与处理 |
|---|---|
| `complete` | 校验通过。真实空仓时 `dossier ALL` 返回 `count: 0`。仍需查看各账户的券商同步时间和告警。 |
| `partial` | 账户减少、被替换或市值无法核对。保留原快照，先核实差异。 |
| `failed` | 授权、拉取、校验或写入失败。查看 `last_error` 并处理后重试。 |
| `no_snapshot` | 尚无快照或指定日期没有快照。`brief` 和 `dossier ALL` 返回错误，CLI 退出码为 1。 |

若报告包含 `missing_accounts` 和 `added_accounts`，先在同花顺核对账户类型和 ID。若属漏报，恢复后直接执行 `stock-copilot sync`。**只有确认确实解绑或换户后**，才将报告中的 `confirmation_token` 传给 `stock-copilot sync --confirm-accounts <确认码>` 或 MCP 工具的 `confirm_accounts`。服务会重新拉取并校验。确认码只用于该工作区下一次同步，账户差异变化时失效，不能跳过市值校验。

同步失败时 CLI 返回非零退出码。此时仍可用 `brief` 读取上次成功的快照，`stale: true` 表示沿用旧数据。核对 `snapshot_date`、`last_success_at`、各账户的 `last_broker_sync_at` 和 `issues`。账本显示名可能不含券商名称，流水可能缺少逐笔时间。若实际有操作但账本未更新，请在同花顺投资账本同步券商数据后再执行 `sync`。

## 接入 Agent

本机 stdio 使用 [配置模板](.mcp.example.json)，替换绝对路径后存为 `.mcp.json`，进程读取本机 CLI 登录凭证。远程连接请配置 Stock-Copilot 的 `/mcp`，每个请求带 `Authorization: Bearer <API_KEY>` 或 `X-API-Key: <API_KEY>`。

同花顺的 [TZZB 服务](https://tzzb.10jqka.com.cn/mcp) 也可单独添加到 Codex。直连授权由 Codex 保管。Stock-Copilot 只使用当前工作区通过 `broker connect` 取得的授权。Agent 投顾流程见 [AGENTS.md](AGENTS.md) 和 [stock-copilot 技能](.agents/skills/stock-copilot/SKILL.md)。

## 开发与限制

运行 `uv run --locked pytest -q` 即可使用临时工作区和合成数据验证实现，无需实盘凭证。设计设想见[系统设计](docs/design.md)，当前可用功能以本文和[部署说明](docs/multi-user.md)为准。

当前版本仍有几项已知限制。分时数据不完整时需核对尾盘时间窗口，资金流缺失时可能出现非标准 JSON 数值。重复写入同一决策可能在 JSONL 镜像中产生重复行，同时按代码和关键词检索时请复核结果。

提交问题时请使用合成数据复现。请勿上传 `.data/`、`.env`、本机 MCP 配置、授权回调地址或真实账本输出。

## 许可证

本项目使用 [MIT License](LICENSE)。
