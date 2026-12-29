# 多用户部署与认证

> 本文记录已可用的 API Key 接入方式。只通过手机私聊开通的流程见[OpenClaw 用户接入评审稿](dev/2026-12-17-openclaw-onboarding.md)，目前尚未上线。

适用于一台服务器和少量独立工作区。仅在自己的电脑使用时可直接按照[本机个人版](../README.md#本机个人版)设置，无需部署 HTTP 服务。

每个服务器工作区只有一个有效 API Key。持有者可查询自己的账本、修改自己的投资记忆、绑定或断开自己的同花顺授权。没有注册、密码、角色或用户管理页面。

## 服务主机

管理员以专用系统账号执行以下命令。使用专属的本地持久化目录，签发密钥和运行服务必须指向同一目录。

```bash
uv sync --locked
export PATH="$PWD/.venv/bin:$PATH"
export STOCK_COPILOT_DATA_DIR=/srv/stock-copilot/data
stock-copilot auth create-key
stock-copilot auth list
stock-copilot mcp --transport http --host 127.0.0.1 --port 8000 \
  --allowed-host stocks.example.com
```

- 每执行一次 `auth create-key` 就创建一个新的空白工作区。请通过安全渠道分发输出中的 `api_key`。只在签发时显示完整密钥。`auth list` 仅展示编号、时间和状态。
- `auth rotate <user_id>` 更换密钥并保留同一工作区和账本授权。`auth revoke <user_id>` 禁止后续访问。已开始的操作可能执行完毕。撤销后仍保留数据，管理员可通过轮换恢复访问。这些管理命令仅限可信的主机账号。
- HTTP 服务在启动时检查可用 Key。所有请求都要通过认证，包括本机回环地址上的请求、MCP 初始化和授权回调提交。HTTP 无法选择个人目录。`--personal` 与 `mcp --transport http` 不能一起使用。
- 通过反向代理提供 HTTPS，转发 **`/mcp` 和 `/mcp/broker`**，保留原 Host、认证头和 MCP 协议头。为代理配置超时、限流和网络访问范围，禁用缓存，禁止记录请求头、请求体和响应正文。外部 Host 含端口时应加入相应的 `--allowed-host`。参考 [MCP 传输规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)。

## 用户电脑

使用安装了 CLI 的电脑登录。浏览器和临时回调都在这台电脑上，服务器无需安装桌面环境。

```bash
stock-copilot auth login --server https://stocks.example.com/mcp
stock-copilot auth whoami
stock-copilot broker connect
stock-copilot status
stock-copilot sync
stock-copilot brief
```

1. `auth login` 隐藏输入 Key，也可通过 `--stdin` 从可信管道读取。省略 `--server` 验证本机密钥库。远程地址要求 HTTPS，回环地址允许 HTTP。
2. `broker connect` 动态注册公共客户端，在系统默认浏览器申请同花顺 `tools.read`。注册请求不传 scope，浏览器授权时才传入。程序使用 PKCE S256、一次性 state 和随机回环端口，等待回调 5 分钟。参见 [MCP 授权规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization) 与 [RFC 8252](https://datatracker.ietf.org/doc/html/rfc8252#section-7.3)。
3. 远程 CLI 通过带 Key 的 `POST /mcp/broker` 提交一次性授权码及 PKCE 验证信息，由服务主机向同花顺换取令牌。该接口仅供 CLI 使用，不暴露为模型工具。服务发往同花顺的请求只使用该工作区的 OAuth 凭证。
4. `status` 读取已保存的凭证状态和上次同步报告，不访问同花顺。通过 `sync` 或 `brief --sync` 验证在线连接。到期前或遇到 401 时尝试刷新。授权失效后再次执行 `broker connect`。远程同步返回组合简报，本机可用 `sync --json` 查看完整批次。
5. `broker disconnect` 删除当前工作区保存的令牌，保留历史快照和记忆。如需在同花顺侧撤销授权，请使用同花顺的授权管理入口。`auth logout` 只清除这台电脑的 CLI 凭证。不同人员应签发不同工作区，切勿把同一工作区改绑给另一人。

## MCP 和自动化

HTTP MCP 使用无状态 Streamable HTTP。每个请求只提供 `Authorization: Bearer <API_KEY>` 或 `X-API-Key: <API_KEY>` 中的一项。缺失、重复、冲突、无效或已撤销的密钥返回 401。连接后调用 `copilot_status` 核对工作区。不要把密钥放在 URL、提示词或工具参数中。

远程 MCP 客户端直接连接服务器 HTTPS 地址。若要同时使用本机个人版，可在客户端另加一个使用 [stdio 模板](../.mcp.example.json)的连接。两者的 `copilot_status` 分别报告 `server` 和 `personal`。同一客户端使用两个连接时请给它们不同名称。

本机 CLI 和 stdio 默认沿用已配置的 Key。省略远程地址时，Key 由本机密钥库验证，stdio 在每次调用时重新验证启动时的 Key。已有远程登录时，启动本地 stdio 需要显式选择 `--personal mcp`，或先退出登录并清除环境凭证。切换 stdio 身份需重启进程。

自动化可注入 `STOCK_COPILOT_API_KEY`，远程访问同时注入 `STOCK_COPILOT_SERVER`。环境变量优先，程序不会把缓存的本机密钥发往环境变量指定的服务器。执行交互式登录前请移除这两个变量。共享服务器的 `.env` 不要写入用户密钥。

显式传入 `--personal` 会忽略环境凭证和保存的登录，仅对本次本地命令生效。未配置任何凭证时也默认进入个人工作区。服务器自动化应核对 `auth whoami` 返回的 `mode` 与 `user_id`。已配置的凭证无效时命令直接失败。

## 同步检查与恢复

每个工作区通过自己的文件锁串行同步。在 SQLite 事务中，完整批次同时替换当日账户、持仓、流水和同步报告。被拒绝的批次只更新报告。报告只保留最近一次尝试，`last_attempt_at` 记录本次结果时间，`last_success_at` 记录最近成功时间。券商数据可能更早，见 `last_broker_sync_at`。读取历史持仓请核对 `snapshot_date` 和 `queried_at`。

若单项份额乘现价与该项市值的差额超过 1 元和该项市值 0.2% 中的较大值，或持仓市值之和与账户总市值的差额超过 2 元和总市值 0.5% 中的较大值，本次同步返回 `partial`。明细为空时总市值必须为零。汇率换算或其他资产也可能产生差额，请检查 `issues`。仅现金、负债和总资产之间存在构成差异时会提示，仍可入库。

自动化任务应检查 MCP 结果中的 `error`、`status` 和 `stale`。遇到账户减少或替换时，向用户展示差异，禁止自动提交确认码。具体操作见[同步结果与账户变更](../README.md#同步结果与账户变更)。

## 存储与边界

源码运行默认使用仓库 `.data/`，非可编辑安装默认使用 `~/.local/share/stock-copilot/`，可通过 `STOCK_COPILOT_DATA_DIR` 覆盖。

```text
<data-root>/
  personal/                     # 仅本机个人版使用，内部文件布局与单个工作区相同
  auth.sqlite3                  # 随机工作区 ID 和 API Key 的 SHA-256 摘要
  users/<user_id>/
    tzzb.json                   # 该工作区 OAuth 凭证
    tzzb.lock                   # 串行化授权、刷新和同步
    portfolio_ledger.db         # 同步报告、持仓、流水、画像、逻辑卡、决策及 FTS
    memory/                     # Markdown、JSON、JSONL
    market_cache/
    search_cache/
```

只使用个人版不会创建密钥库和服务器用户目录。两种模式不会自动迁移或共享授权、记忆和快照。服务器模式下管理员的本机系统账号可以管理所有 Key，切勿向普通用户开放该系统账号。

请将数据根和工作区权限设置为 0700。OAuth 凭证和本机 CLI 登录文件以 0600 权限原子写入，文件内容为明文。默认 CLI 文件为 `$XDG_CONFIG_HOME/stock-copilot/<数据根目录摘要>.json`，未设置 XDG 时使用 `~/.config`。可指定仓库外的 `STOCK_COPILOT_AUTH_FILE`。请保护主机、磁盘和备份。备份请停服或使用 SQLite 一致性备份。

每个用户的行情缓存、搜索缓存和用量独立，付费搜索凭证和额度由部署方共享。服务主机不直接抓取用户指定的任意 URL。
