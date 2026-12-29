# Stock-Copilot

Stock-Copilot 通过同花顺投资账本官方 MCP 只读同步股票和场内 ETF，合并多个账户的持仓与当日买卖流水。你可以在终端查看盘后简报，也可以让支持 MCP 的客户端接着上次的投资讨论继续复盘。

- **多账户复盘**。汇总跨账户持仓、成本和仓位，保留每日快照。账户缺失或市值异常时保留上次完整数据。
- **工作区隔离**。个人版使用本机独立目录。服务器版按用户隔离同花顺 OAuth 授权、SQLite 台账、投资记忆和缓存。
- **客户端接入**。支持 CLI、stdio MCP 和 Streamable HTTP MCP。基础功能无需大模型 API Key，第三方搜索可选。

项目处于早期开发阶段，仅提供查询和记录功能，不提供交易委托。部署前请阅读[数据存储与访问边界](docs/multi-user.md#存储与边界)。

[微信股票助理](docs/weixin-market.md)和个人版共用同一份 MCP 工具注册表。已添加好友可直接查行情，按需连接自己的工作区使用投资记忆和盯盘。本人可在私聊申请[手机接入同花顺只读账本](docs/mobile-ledger.md)，也可暂不接入。两名好友在普通移动网络上的全流程仍待真人验收。

## 选择部署方式

| | 本机个人版 | 服务器多用户版 |
|---|---|---|
| 适用场景 | 个人电脑，可信的本机系统账号 | 一台服务器服务多位用户 |
| MCP | 客户端启动 stdio 进程，不监听网络端口 | Streamable HTTP，逐请求验证 API Key |
| Stock-Copilot 身份 | 无需注册、签发 Key 或登录 | 管理员为每位用户签发独立 Key |
| 数据目录 | `<data-root>/personal/` | `<data-root>/users/<user_id>/` |
| 投资账本 | 个人工作区授权一次 | 各工作区分别授权 |

两种方式共用同一套工具。源码运行时 `<data-root>` 默认为仓库中的 `.data/`。个人版依赖本机系统账号的访问权限，同一账号下能启动该程序的应用也能使用个人数据。多人共用机器时请使用独立系统账号或服务器版。

## 安装

需要 Git、Python 3.11 或更高版本和 [uv](https://docs.astral.sh/uv/)。在 macOS 或 Linux 终端执行以下命令。

```bash
git clone https://github.com/soimy/stock-copilot.git
cd stock-copilot
uv sync --locked
export PATH="$PWD/.venv/bin:$PATH"
```

## 本机个人版

新安装默认进入个人工作区。执行 `broker connect` 后，在系统浏览器中完成同花顺的只读授权。只使用本地记忆时可跳过账本授权。

```bash
stock-copilot status
stock-copilot broker connect
stock-copilot brief --sync
```

**接入 MCP 客户端**。复制 [stdio 配置模板](.mcp.example.json)，把 `command` 改成仓库中 `.venv/bin/stock-copilot` 的绝对路径。客户端会自动启动进程。配置中的 `--personal` 固定选择个人工作区，连接后调用 `copilot_status` 应返回 `mode: personal`。

**已登录过服务器或使用过本机 Key** 的用户，原登录和数据继续保留。使用 `stock-copilot --personal broker connect` 和 `stock-copilot --personal brief --sync` 即可单独启用个人版。已有 Key 工作区的账本、记忆和同花顺凭证不会自动复制。配置过 `STOCK_COPILOT_DATA_DIR` 时请确保 CLI 和 MCP 客户端使用同一目录。

## 服务器多用户版

管理员按照[多用户部署与认证](docs/multi-user.md)为每位用户签发独立 Key，使用 `stock-copilot mcp --transport http` 启动服务并配置 HTTPS 反向代理。用户在自己的电脑上执行以下命令，在隐藏输入提示中粘贴 Key。

```bash
stock-copilot auth login --server https://stocks.example.com/mcp
stock-copilot status
stock-copilot broker connect
stock-copilot brief --sync
```

远程 MCP 客户端直接连接服务器的 `/mcp`，每个请求带 `Authorization: Bearer <API_KEY>` 或 `X-API-Key: <API_KEY>`，调用 `copilot_status` 核对 `mode: server` 和工作区编号。

### 同一台电脑切换工作区

CLI 依次检查本次命令的 `--personal`、环境变量、保存的登录。三者都没有时进入个人工作区。凭证配置异常、Key 失效或服务器不可用时直接报错。`auth logout` 只清除保存的登录，环境变量仍然有效。用 `stock-copilot auth whoami` 查看当前选择。切换 stdio 身份需要重启客户端中的 MCP 进程。

## 常用命令

| CLI | MCP 工具 | 作用 |
|---|---|---|
| `status` | `copilot_status` | 查看工作区、授权文件状态、最近同步结果和时间 |
| `sync` | `copilot_sync_portfolio` | 同步全部股票账户，按北京时间记录当前快照 |
| `brief` | `copilot_get_daily_brief` | 读取最新快照、跨账户敞口、买卖流水及记忆。可加 `--sync` |
| `trades --start YYYY-MM-DD --end YYYY-MM-DD` | `copilot_get_trades` | 只读查询区间买卖流水，`--local` 仅查已保存日期 |
| `watch --once` | `copilot_get_alerts` | 扫描最近持仓的行情条件 |
| `watchlist preview --stdin` | `copilot_preview_watch_plan` | 只读校验并预览执行范围 |
| `watchlist put --stdin` | `copilot_put_watch_plan` | 按明确要求创建或替换多阶段计划 |
| `watchlist automation [status/enable/disable]` | `copilot_watch_automation` | 查看委托或申请由可信宿主办理，未接入宿主时返回 unavailable |
| `watchlist list [--plan-id ID]` | `copilot_list_watch_plans` | 检查阶段、行情时刻、回调故障和当日扫描统计 |
| `watchlist pause/resume/cancel --plan-id ID --revision N` | `copilot_control_watch_plan` | 暂停、恢复或取消指定版本 |
| `watchlist run --once` | `copilot_scan_watchlist` | 推进当前工作区所有生效计划一次 |
| `watchlist events --after 0 --limit 100` | `copilot_get_watch_events` | 按游标补取事件，检查 active |
| `watchlist resolve --stdin` | `copilot_resolve_watch_review` | 回传一次外部研判结果 |
| `flash [关键词,关键词]` | `copilot_get_flash` | 过滤财联社最近 20 条电报 |
| `memo --stdin` | `copilot_execution_memo` | 只在本工作区登记或核销执行备忘 |
| `pulse ALL` | `copilot_get_intraday_pulse` | 读取持仓标的或指定代码的盘口、分时、资金流和指数 |
| `dossier ALL` | `copilot_get_stock_dossiers` | 获取持仓的行情和历史讨论，支持指定代码 |
| `risk` | `copilot_get_portfolio_risk` | 按最近完整快照估算组合波动、相关性和风险贡献 |
| `review [--symbol 600001.SH] [--limit 50]` | `copilot_get_decision_review` | 查看决策后表现、同向流水和分组统计 |
| `memory show` | `memory_query` | 检索画像、计划和讨论记录 |
| `memory set-profile --stdin` | `memory_update_profile` | 更新投资偏好 |
| `memory set-thesis --stdin` | `memory_upsert_thesis` | 更新个股逻辑卡 |
| `memory record-turn --stdin` | `memory_record_turn` | 记录决策 |
| `search` / `fetch-url` | `copilot_web_search` / `copilot_fetch_url` | 可选的第三方搜索与正文抓取，见 [.env.example](.env.example) |

使用 `brief --redact-identifiers` 或 `copilot_get_daily_brief(redact_identifiers=true)` 可将结构化账户标识和显示名替换为本次结果内一致的别名。金额、持仓、合并权重和流水仍可见。别名不能跨请求追踪，自由文本中的个人信息需另行核对。接入完整工作区后，账本和投资记忆一起可用。某个账户缺少资产、市值或现金时，对应合计为 `null`。

读取历史快照用 `brief --date YYYY-MM-DD` 或 `dossier ALL --date YYYY-MM-DD`。日期只选择本地持仓快照，行情仍按查询时点获取。实时同步不接受日期，`brief --sync` 也不能加 `--date`。

## 风险与决策复盘

```bash
stock-copilot dossier 600001.SH
stock-copilot risk
stock-copilot review
stock-copilot review --symbol 600001.SH --limit 100
```

这两个新查询只读本工作区，拉取公开日线数据，不触发券商同步或写入记忆。配置 `TUSHARE_TOKEN` 时优先走 Tushare Pro，未配置或上游不可用时依次尝试东财和腾讯。日线或复权因子出现证券代码、市场错配时直接报错。日线实际覆盖最新收盘日才会写入本工作区缓存。批量日线单次请求超时设为 4 秒，整批最多等待 30 秒，超时项按缺失处理。按北京时间已收盘的内地交易日对齐，盘中截至上一个交易日。检查行情截止日 `as_of`、持仓日期 `snapshot_date` 和券商同步时间。所有 `_pct` 使用百分数，回撤以正数表示损失幅度。

**个股与组合风险**

- `dossier` 的 `1_price_and_technicals.risk` 基于前复权收盘价，给出 20/60 个交易日的日收益样本标准差、最大回撤、相对沪深300的 Beta 和假设无风险利率为零的区间 Alpha。原有 `alpha_vs_csi300_20d_pct` 仍是简单收益差。20 日波动率分位取此前 60 个滚动窗口中不高于当前值的比例。
- `risk` 用最近快照中各证券合并市值除以总资产，按这些固定权重估算 60 日风险，现金等剩余敞口按零波动处理。结果包括日波动率、Beta、两两收益相关性和各标的对组合波动率的贡献占比。负贡献表示对冲，零方差时相关性或贡献占比为 null。该估算不能用作历史账户业绩。
- 同步失败或部分完成时暂停组合估算。日历未知、日线缺口、停牌缺价或暂不支持的市场不会补零，也不会剔除标的重算。缺少沪深300或基准无波动时 Beta 和风险调整后的 Alpha 留空。

**历史决策与成交**

- `review` 默认读取最近 50 轮讨论，`--limit` 允许 1 至 200，`--symbol` 只看该代码。以讨论日期和记录创建日期较晚者之后的首个交易日收盘为起点，用后复权日线计算再过 5、20、60 个交易日的标的收益、最大回撤和相对沪深300的超额。最多涉及 100 个标的。未到期、记录时间无效或缺数据时单独标记。
- `conditional` 标识带触发条件的判断。统计包含这些判断，未验证条件是否触发。所有评级均按标的原方向展示，减仓后的负超额表示标的跑输。买入或减仓类判断还列出起点起五个交易日内可见的本地同向流水和首个成交日收盘后五日表现。多条判断可能对应同一笔流水。流水不能证明采纳了建议，缺少记录也无法证明未成交。
- `by_verdict` 按评级和期限汇总完整样本。检验按起点先后保留互不重叠的窗口，去掉零超额，用双侧精确符号检验考察跑赢概率是否偏离 50%，并按本次分组数做 Bonferroni 校正。样本仍可能相关，检验仅供探索，不能证明预测能力。
- 先检查 `ledger` 中的上次同步状态和快照日期，失败时沿用的历史快照可能已经过期。不指定代码时另列 `account_performance`。从最近收盘日向前取最多 60 个连续收益期，要求账户集合一致、查询及券商同步均在当日收盘后。以当日合计盈亏除以前一日合计总资产串联净值，假设出入金发生在日末。盘中资金变化会带来偏差。缺少连续快照或当日盈亏时停止回溯，样本不足时只给出原因。

## 盘中快照

`stock-copilot pulse 600001.SH,510300.SH` 可独立查询行情，`pulse ALL` 使用最近已保存的持仓，不调用同步、搜索或记忆写回。一次最多 100 个标的。指数请传完整市场后缀，裸代码 000001 按深圳股票处理。用 `--no-breadth` 或 `include_market_breadth=false` 跳过广度和两市成交额对比。

腾讯批量报价缓存 12 秒。新浪分钟线返回最近一分钟、滚动五分钟、分时均价和短时变化，乐咕广度和腾讯两市同期成交额与分钟线缓存 60 秒。东财分时资金流和所属板块缓存 90 秒，板块排名限该标的所属板块。各来源独立降级，超过 2.6 秒的任务不纳入本轮结果。仅连续交易时段 20 秒内有成交量的有效报价标为 `fresh`。分钟线缺口、过期或关闭交易时段不计算实时均价偏离。各来源日期以自身时间戳为准，缓存时间不代表交易时间。

## 策略盯盘

仅在用户要求时启用。每个计划观察一个代码，可以观察未持仓标的，也可为同一代码建立多个计划。保存逻辑卡、决策或 `WATCHING` 标签不会开启监控。宿主负责调度和用户通知，工具只处理行情与结构化事件，不下单、不调用模型、不自动同步账本。

[微信自动盯盘](docs/weixin-market.md#自动盯盘)需要在原私聊单独确认工作区委托。用 `watchlist list` 或 `copilot_list_watch_plans` 分别核实计划、宿主、实际扫描、行情时间、通知与复核能力。没有受信宿主时 `watchlist automation status` 返回 `unavailable`，不影响手动运行。

**启用前预览。** 给 `watchlist preview --stdin` 或 `copilot_preview_watch_plan` 传入 `{"plan": ...}`，不带请求 ID。预览不写入计划、不请求行情。检查 `expired` 和规范化的 `plan`，逐项核对全局 `guards`、复核问题和出口、超时及终止阶段。

- `scan_fields` 列出各非终止阶段常规扫描使用的字段，包含全局防守。复核确认时还会复查实际来源条件。
- `stage_notifications` 按条件和通知类型列出普通阶段直推。全局防守和复核出口另见 `plan`。`stage_limited` 提醒该直推只在列出的阶段检查。若要求等待复核和冷却时仍可直推，参考[独立直推示例](docs/dev/2026-12-21-watch-plan-design.md#独立直推)。
- `check_volume` 提醒摘要提到放量、缩量、量比或成交量，而这条直推条件未引用 `minute.volume_5m_vs_prior`。提示只供核对，不能证明语义一致。摘要不会自动生成规则。

下面用合成数据演示独立风险计划。首次观测到价格不高于阈值时提醒一次，观测到回升至阈值上方后才重新启用提醒。先核对工作区，再把有效期换成用户同意的北京时间范围。创建请求使用唯一 `request_id`，重试沿用同一 ID。替换时另传当前 `plan_id` 和 `revision`。

```sh
stock-copilot status
stock-copilot watchlist put --stdin <<'JSON'
{
  "request_id": "demo-001",
  "plan": {
    "symbol": "600001.SH",
    "valid_from": "2026-12-21T09:30:00+08:00",
    "valid_until": "2026-12-21T14:57:00+08:00",
    "initial": "observe",
    "states": {
      "observe": {"transitions": [
        {"when": {"lte": ["quote.price", 9.60]}, "to": "recovery", "notify": "risk"}
      ]},
      "recovery": {"transitions": [
        {"when": {"gt": ["quote.price", 9.60]}, "to": "observe"}
      ]}
    }
  }
}
JSON
stock-copilot watchlist list
stock-copilot watchlist run --interval 30
```

**等待行情与等待用户。** 等行情进一步确认时回传 `WAIT`。若防守规则未抢先跳转，工具执行该计划的 `WAIT` 分支。若只差用户决定，按授权暂停短期计划，避免冷却后反复唤起 Agent。暂停会关闭该计划的待复核和待通知事件，也会停止它的防守检查。用户决定继续时用 `resume` 从初始阶段重新观察，保留已消费的行情和尚未解除的全局 `guards` 触发记录。上例的 `recovery` 属于普通阶段，暂停后恢复会回到 `observe`。

**保持风险提醒。** 需要持续防守时，经用户同意为风险规则单独建立计划。暂停或替换短期计划前，核对独立计划的有效期、运行状态和最近成功扫描。各计划互不干预，同一阈值指定一份计划发风险通知。短期计划可用相同条件的无通知 `guards` 阻止机会信号，宿主转发机会前仍须核对相关风险。

**运行与恢复。** 最后一条命令在前台持续扫描，最短间隔 12 秒。无事件时标准输出静默，有事件时每行输出一条 JSON。默认从启动时的最新游标开始。宿主保存已处理的连续游标，重启时加 `--after 41` 从下一条补取。也可定时调用单次扫描，使用 `events` 读取其他进程产生的事件，按 `has_more` 和 `next_cursor` 分页。宿主停止调度后无新扫描，检查 `last_scan`、`missing`、`last_error` 和 `delivery_error`。两次采样之间的短暂触及可能漏掉。日历未知时暂停判断。单次扫描返回 `session=CALENDAR_UNKNOWN`，前台循环在每次进入该状态时向标准错误输出一次诊断，标准输出仍只包含 JSONL 事件。

**运行统计。** `watchlist run --once` 返回本轮耗时 `duration_ms`、检查的计划数 `scanned` 及其中缺少行情的计划数 `missing_plans`。用 `watchlist list` 查看北京时间当天的工作区汇总 `scan_stats`。例如一轮检查三份计划，其中一份缺行情，计一轮、三次检查，缺失率为 33.33%。即使用 `--plan-id` 筛选，汇总仍覆盖整个工作区。每份计划另有当前版本的累计检查次数 `scan_count` 和缺失次数 `missing_scan_count`，升级前的次数不回填。

**排查漏扫。** 查看 `scan_stats.first_scan_at`、`last_scan_at` 和 `max_scan_gap_seconds`。最大间隔按相邻有效扫描的判断时间计算，跨午休扣除 90 分钟。只有一轮时最大间隔为空。计划上的 `last_missing_at` 和 `last_missing_fields` 在行情恢复后仍保留，`max_consecutive_missing` 记录该版本连续缺行情的最多检查次数。复核取数不计入这些扫描指标。

**规则。** [完整多阶段示例和接口契约](docs/dev/2026-12-21-watch-plan-design.md#3-计划如何表达)展示了回踩、连续确认、复核、冷却与全局风险保护。按声明顺序先检查全局规则，再检查超时和阶段条件。支持 `all/any/not`、`time_in`、`lt/lte/gt/gte/eq/between` 和 `consecutive_1m`（1 至 120 根相邻已收盘线）。缺失和过期按未知处理。条件嵌套最多 32 层。跳转可进入复核，或发出通知，两者不能在同一条边上并用。

| 可比较字段 | 单位 |
| --- | --- |
| `quote.price`、`minute.vwap`、`levels.high`、`levels.low` | 价格，后两项为此前 20 个完整交易日高低点 |
| `bar.close`、`bar.vwap` | 价格，仅在连续分钟条件内使用，各自截至对应分钟 |
| `quote.change_pct`、`quote.etf_premium_discount_pct`、`minute.change_5m_pct`、`minute.change_15m_pct`、`minute.change_30m_pct` | 百分数，2 表示 2% |
| `minute.volume_5m_vs_prior` | 最近五分钟成交量相对前五分钟的倍数 |

**接收事件。** JSONL、Webhook 与查询共用 `event_id`，宿主按工作区和 ID 去重。仅处理有效期内仍生效的事件。复核截止时间不晚于本段连续交易结束。通知最长有效两分钟。补取时只处理 `active=true` 的记录，历史记录不代表用户执行了交易。

- `notify.requested` 交由宿主通知用户，明确风险可直接转发。
- `review.requested` 才唤起模型，参考 `question`、`evidence` 和原策略按需补查 `pulse`、`dossier`、记忆和快讯。用 `watchlist resolve --stdin` 回传 `{"event_id":"<事件ID>","revision":1,"result":"WAIT","rationale":"等待进一步确认"}`。结果可选 `CONFIRMED`、`WAIT`、`INVALIDATED` 或 `INSUFFICIENT_DATA`。等待期间继续检查风险。仅依据有效通知事件提醒用户。

**复核追溯。** `resolve` 和 `events` 中已处理的复核请求都可查看 `resolution`。对照 `submitted_result` 与 `effective_result`，用 `reason`、`evidence`、`missing` 和 `guards` 核实改判原因。例如价格离开区间后，提交的 `CONFIRMED` 可能按 `WAIT` 执行。若防守规则抢先跳转，实际复核结果为 `null`。旧记录没有此字段。

### 可选的 HTTP Webhook

由运行方在**实际保存账本的工作区根目录**创建 `watch-webhook.json`，仅限文件所有者读写（权限 0600）。默认不发送。远程模式配置在服务器对应用户目录，CLI 和 MCP 参数均不能指定收件地址或密钥。不要把配置提交到仓库。

```json
{"url":"https://hooks.example.org/events","secret":"whsec_<至少32个随机字节的标准Base64编码>"}
```

每个工作区只认该文件配置的 HTTPS 端点，禁止凭证、查询参数、片段、重定向和非公网地址。宿主按 [Standard Webhooks](https://github.com/standard-webhooks/standard-webhooks/blob/main/spec/standard-webhooks.md) 对原始请求体验签，校验 `webhook-id`、`webhook-timestamp`、`webhook-signature` 和时间窗，用事件 ID 去重，可靠接收后再返回 2xx。失败时以后续扫描驱动退避重试，可能重复投递。过期、撤销、密钥轮换或目标变化会阻止旧事件投递，宿主应保留游标用于核对。

## 预警和执行核对

`stock-copilot watch --interval 60` 在前台轮询，Ctrl+C 结束，最短间隔 12 秒。只在连续交易时段读取最近快照中的持仓，跳过已清仓逻辑卡。触发时输出一行 JSON，不调用大模型或下单。条件包括逻辑卡目标价或止损价、5 或 15 分钟涨跌至少 2%、5 分钟成交量翻倍、穿越均价、突破此前 20 个完整交易日高低点及 ETF 估算折溢价绝对值超过 1%。连续命中只提示一次，条件解除后可重新触发，进程重启会丢失去重状态。单次扫描只显示当前条件，均价穿越需比较两次结果。休市或日历未知时不会触发。用 `memory set-thesis` 的 `clear_target_price` 或 `clear_stop_loss_price` 传 true 可单独撤销阈值。快讯按需查询，缓存 60 秒，不作为确认异动原因的证据。

`trades` 默认通过本工作区同花顺授权分页查询，不回填快照。仅包含可识别的证券买卖流水，无法保证逐笔时间。相同内容按出现次数保留，生成的 ID 仅用于本系统匹配。旧快照 ID 不做迁移。`--local` 返回 `snapshot_dates`，缺日期不能推断无成交。

使用 `memo --stdin` 输入单个 JSON 对象，例如 `{"ref":"example-1","account_key":"common:example","symbol":"600001.SH","direction":"BUY","state":"FILLED","shares":100,"price":"10.00"}`。账户键必须来自最近完整快照，方向可选 BUY 或 SELL，状态可选 PENDING 或 FILLED。每条备忘使用独立编号，只保存在本工作区，与实际持仓独立。后续当日同步成功且该账户、代码、方向、数量、价格仅新增一笔匹配流水时，唯一对应的 FILLED 备忘会自动核销。挂单、部分成交及多条候选需核对后用 `{"resolve":"example-1"}` 手动核销。有待核对备忘时 `positions_recent` 为假，详见 `unmatched_memos`。持仓金额和可用资金仍是账本原值，未扣除在途挂单。备忘不会创建、撤销或修改券商订单。

## 同步结果与账户变更

用 `status` 或 `copilot_status` 核对工作区和最近同步。`broker_credentials_saved` 只表示凭证文件存在。`broker_auth` 来自本地检查，查询本身不会联网刷新。工作区已连接、已有凭证或 `connection_state=ready` 都不能证明持仓已更新。

| `broker_auth` | 下一步 |
| --- | --- |
| `missing` | 未找到凭证。按需接入，已有账本的微信工作区缺文件时请管理员核实。 |
| `saved` | 保存过只读授权。要查最新持仓，请同步并核对券商时间。 |
| `refresh_pending` | 下次向同花顺取数时尝试刷新。网络中断可稍后重试，避免重复申请。 |
| `needs_reauthorization` | 需要本人更新只读授权。本机或 API Key 用户执行 `stock-copilot broker connect`，微信用户在原私聊主动申请重连。无需先断开或删除原文件。 |
| `unavailable` | 凭证无法安全读取。保留原文件并核实安装和权限。 |

更新授权只更换凭证。随后用 `brief --sync` 或 `copilot_get_daily_brief` 的 `sync_first=true` 重新同步，按下方规则核对账户差异。认证失败时不能切换到其他工作区。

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

通过[仓库技能](.agents/skills/stock-copilot/SKILL.md)查看工具和调用示例。首次需要持仓且可接入时，Agent 主动询问。用户拒绝或没有账本时用 `defer` 记住偏好，之后仅由用户主动发起。用户答应或直接提出接入时调用 `copilot_connection`，无需复述固定指令。CLI 等价入口为 `stock-copilot connection [status|connect|connect_workspace|defer|cancel|disconnect|review_accounts]`。返回的 `state` 表示当前进度，`host_action` 是交给可信宿主的请求。仅发起请求时不能宣称已授权、已取消或已断开。

- 个人版和 API Key 模式沿用原有身份。由本人在本机通过 `broker connect` 或 `broker disconnect` 处理同花顺凭证，关闭授权窗口可放弃本次接入。工具不会打开远端浏览器或删除凭证。
- 逐请求人模式由宿主办理工作区连接、手机只读授权、核对及断开。连接工作区即启用全部工具，`connect_workspace` 可跳过同花顺授权。缺少持仓时可以用 `pulse MARKET`、指定标的、快讯和已有记忆。已有账本直接复用。账户减少或替换时调用 `review_accounts` 发起本人核对。确认前保留原快照，断开后保留数据。不得向 Agent 提供验证码、授权链接或确认凭据。

同花顺的 [TZZB 服务](https://tzzb.10jqka.com.cn/mcp) 也可单独添加到 Codex。直连授权由 Codex 保管。Stock-Copilot 只使用当前工作区独立取得的授权。Agent 投顾流程见 [AGENTS.md](AGENTS.md) 和 [stock-copilot 技能](.agents/skills/stock-copilot/SKILL.md)。

## 开发与限制

运行 `uv run --locked pytest -q` 即可使用临时工作区和合成数据验证实现，无需实盘凭证。[开发文档](docs/dev/2026-12-23-index.md)收录[系统设计](docs/dev/2026-12-16-design.md)、功能规格、实施计划和开发日志。当前可用功能以本文和[部署说明](docs/multi-user.md)为准。

`positions_recent` 需要当日完整快照和所有账户五分钟内的券商同步时间，缺失、过期或异常时为假。`broker_age_seconds` 按账户返回秒数。即使 `status=complete` 且 `stale=false`，也要检查 `brief`、`dossier` 和 `risk` 中的 `broker_warnings`。跨日或超过 5 分钟标记 `BROKER_SYNC_OLD`，时间缺失、无效或在未来标记 `BROKER_SYNC_UNKNOWN`。历史查询按所选快照中的账户和时间判断。风险权重取自 `snapshot_date`，`as_of` 只代表行情截止日。可卖数量仍未经券商确认，不能只凭持仓总数推断。

行情采用[多源降级与分层缓存](docs/dev/2026-12-28-market-data-resilience.md)。在进程环境或项目 `.env` 中设置 `TUSHARE_TOKEN` 后，内地日线、个股日度资金流和基本面会优先使用 Tushare Pro。接口权限不足时只回退受影响的接口。未配置时直接使用免费源。

- `dossier` 按 AKShare 本地交易日历判断交易阶段，超出范围显示 `CALENDAR_UNKNOWN`。连续交易和集合竞价期间整包最多复用 15 秒，其他已知阶段最多 30 分钟。查阅 `quote.as_of`、`latest_trade_date` 和资金流 `as_of_date`。跨阶段返回的结果带有 `session_changed`，报价过期时标记 `quote.fresh=false`。
- `dossier --refresh` 与 MCP 的 `force_refresh_market=true` 会重新拉取报价、日线和基准、资金流、公告及新闻。6 小时内的完整基本面或 ETF 重仓仍可复用。增强搜索独立缓存，强制重搜用 `search --refresh`。
- 尾盘指标仅在收盘后分时数据完整时产生。东财 15 分钟线不可用时尝试新浪当日分钟线，成交额占比用 `amount_share_of_day_pct`。历史资金流保留 `today_*` 字段，按 `source`、`methodology` 和实际日期解读。若 `is_fallback` 或 `source_changed` 为真，仅作参考，避免跨源比较净额或判断方向反转。日线缺失原因可查 `source_errors`，组合风险和复盘按标的查看 `price_sources`。
- `latest_net_profit_yi` 表示归母净利润，单位为亿元。银行毛利率留空。历史回填字段在 `degraded_fields` 标注原抓取时间，未取到时为 null。增强搜索优先用 DeepSeek 检索研报、财报和业绩。

当前版本仍有几项已知限制。重复写入同一决策可能在 JSONL 镜像中产生重复行，同时按代码和关键词检索时请复核结果。

提交问题时请使用合成数据复现。请勿上传 `.data/`、`.env`、本机 MCP 配置、授权回调地址或真实账本输出。

## 许可证

本项目使用 [MIT License](LICENSE)。
