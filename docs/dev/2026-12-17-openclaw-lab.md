# 2026-12-17 OpenClaw 本地联调

[接入设计](2026-12-17-openclaw-onboarding.md) · [待验收用例](2026-12-17-openclaw-acceptance.md)

## P0 与 P1a　独立 TUI 验证准入

仅在本机用合成数据演练。OpenClaw 2026.12.14 的 Gateway TUI 主会话向插件传入 `webchat`、`agent:main:main` 和 `isAuthorizedSender`，本次没有 `senderId`。因此一套 Gateway 只能代表一个预先核实的测试身份。共享网关、多个会话或共享令牌均不能证明用户隔离。不要转发端口、启用外部渠道、共享主会话或接入真实账户。管理网关不配投资工具。生产渠道继续按 G1–G3 验收。

1. 运维在仓库外为用户、管理员各建一个全新的本地 Gateway 配置，隔离 HOME、状态目录、工作目录、端口和网关令牌。各用独立的随机 32 字节以上秘密作为进程环境变量 `STOCK_COPILOT_LAB_BOT`。在试点配置存其 UTF-8 字节的 SHA-256 小写十六进制摘要。测试代号仅用于已经核验的固定身份，禁止复用。不要把秘密发给模型。
2. 将下列试点配置存到私有目录并替换占位符。用单独的临时 `STOCK_COPILOT_DATA_DIR` 执行 `uv run --locked stock-copilot mcp --transport http --port 31940 --openclaw-lab /path/to/lab.json`。服务只监听 IPv4 回环，数据放在 `openclaw-lab/`。不读取个人工作区，不签发项目 Key。

```json
{"peers":[
  {"name":"alice","role":"user","bot_sha256":"<user-bot-sha256>"},
  {"name":"reviewer","role":"admin","bot_sha256":"<admin-bot-sha256>"}
]}
```

3. 两个 Gateway 分别设置 `gateway.bind=loopback`、`gateway.auth.mode=token`、`commands.text=true`。在 `plugins.allow` 加 `stock-admission`，在 `plugins.load.paths` 加本仓库 [index.mjs](../../integrations/openclaw/index.mjs) 的绝对路径，`plugins.entries.stock-admission` 设为 `{"enabled":true,"config":{"port":31940}}`。启动各自的 Gateway 和 TUI。插件使用 OpenClaw 的 [registerCommand](https://docs.openclaw.ai/plugins/sdk-overview/tools-and-commands) 直接处理，不经过模型。
4. 用户发 `/stock 开通`、`/stock 确认申请`。管理员发 `/stock 待处理`、`/stock 通过 申请号`。用户发 `/stock 进度`。也可退回、拒绝、停用或由本人撤回。待审有效期 24 小时，退回重提换新申请号以拒绝旧审批。事件 ID 只去重同一 HTTP 事件，重复的 TUI 消息由申请状态约束。

已在两套本地 Gateway 和真实 TUI 验证申请、查待办、批准与进度查询，模型用量为零。回归命令为 `uv run --locked pytest -q` 和 `node --test integrations/openclaw/command.test.mjs`。尚未验证真实渠道投递或手机回调。

## 2026-12-18 P1b　逐用户 MCP OAuth

只在用户的试点配置项中增加 `gateway_port` 和 `transport_sha256`，分别是该 Gateway 的回环端口和独立传输秘密的 SHA-256 摘要。管理身份不允许配置。每个测试身份独占 Gateway、传输秘密和 Bot 秘密。服务仅运行单实例。禁止将配置和状态目录置于仓库，切勿复用代号。传输证明仅用于本地测试，生产环境仍需可信路由和独立的双向 TLS 身份。

Gateway 的 `gateway.publicOrigin` 使用该 Gateway 的 `http://127.0.0.1:端口`。在 `mcp.servers` 中配置如下服务，替换占位符。仅使用隔离的本地模拟模型，禁用文件、Shell 和外发工具。

```json
{
  "stock-copilot": {
    "url": "http://127.0.0.1:31940/mcp",
    "transport": "streamable-http",
    "auth": "oauth",
    "oauth": {"identity":"per-requester","scope":"portfolio.read memory.read"},
    "headers": {"X-Stock-Transport":"<independent-random-transport-secret>"}
  }
}
```

完成审批后，先发 `/stock 连接`，5 分钟内通过原生个人登录动作打开授权页。在发起连接的原会话回复页面显示的 `/stock 确认连接 匹配短语`，再回原页面点击同意。可发 `/stock 取消连接` 或 `/stock 解绑`。解绑需要再次确认。仅支持整个只读权限集合，工具仅允许 `copilot_status` 和 `memory_query`。资源服务逐次比对令牌与传输身份，完全独立于常规 Key 入口。

已用 OpenClaw 2026.12.14 发行包的原生请求人凭证存储及授权函数完成两名合成用户的注册、授权码与 PKCE、状态查询、互换凭证拒绝。测试脚本模拟浏览器确认与回调传递。单独使用 token 登录的 TUI 未向测试模型提供个人连接工具，禁止改用共享登录。

### 已验证的 TUI 登录路径

本机另起独立测试反向代理，在 WSS 升级前校验客户端专用秘密，清除外部身份头并只向专属 Gateway 传递核实的单一测试身份。TUI 通过 [gateway.remote.edgeAuth](https://docs.openclaw.ai/gateway/remote) 访问这一代理。测试 CA 仅交给该 TUI 进程。Gateway 使用 [trusted-proxy](https://docs.openclaw.ai/gateway/trusted-proxy-auth) 和已配对的测试设备。插件要求代理地址仅有 `127.0.0.1`、显式 `allowLoopback`、唯一的 `allowUsers` 身份，并且插件配置的 `profileId` 与宿主解析的发送者完全一致。该值来自已核验的 Gateway 用户档案，不能从聊天输入。回环代理模式下，同机其他进程也可能提交身份头。仅用于隔离的测试机，禁止照搬到多人主机。不要将试验的代理、模型或网关视为生产依赖。

使用 OpenClaw 2026.12.14 真实 TUI、Gateway、本地模拟模型、合成身份和脚本模拟的浏览器完成以下步骤。未改动 OpenClaw 发行代码。

1. 在已批准用户的 TUI 发 `/stock 连接`，再发“连接股票助理”。模拟模型调用 `stock-copilot__connect`。原生 TUI 显示登录链接。
2. 脚本打开登录页。在同一 TUI 回复匹配短语，脚本提交同意。Gateway 实际接收 `/oauth/mcp/callback` 并返回 200。
3. 下一轮 TUI 查询连接状态，模型收到 `copilot_status` 的结构化响应，`mode=server`、`environment=lab`、`connected=true`。两位用户分别有独立的 OAuth 凭证，自动测试另外交错执行 16 次记忆读取。

## 2026-12-18 P2　合成账本核验

已通过 OAuth 的用户先让助理调用 `copilot_status`。在 TUI 发送 `/stock 授权账本`，按提示发 `/stock 同意只读 操作号`，逐项核对合成账户数量、持仓条数、券商时间和变更差异。发 `/stock 确认账本 操作号` 后才保存，也可以用 `/stock 账户不符 操作号` 取消。发 `/stock 账本` 恢复未完成的核对。断开需要先发 `/stock 断开账本` 再明确确认。通过新增的只读工具 `copilot_get_daily_brief` 查看已核对快照。模型无法提交确认码。

本阶段使用本地合成批次，操作号只在发起人的当前授权和当前步骤有效，有效期 5 分钟。复用现有存储校验，账户减少或替换后重拉，差异变化需要再次确认。正式快照和模拟连接状态由同一工作区 SQLite 事务提交。未实现生产手机回调和真实凭证切换，G3 尚未通过。此处的“同意只读”仅模拟用户在官方页面授权，不生成任何同花顺凭证。

## 2026-12-18 P3　画像与逐标的逻辑卡

连接并查过状态后，在原 TUI 私聊里发送以下命令。命令由插件处理，模型没有长期记忆写权限。

- `/stock 画像` 开始访谈。用 `/stock 回答 内容` 或 `/stock 跳过` 逐项填写。可先填画像后接入账本。
- `/stock 稍后继续` 保留未确认草稿，7 天内用 `/stock 继续初始化` 恢复。每个工作区一次编辑一份草稿。可用 `/stock 放弃草稿` 清除未提交内容。
- `/stock 修改 1 五年内不用` 修订第一项。核对摘要后，只有本人发 `/stock 确认保存 版本号` 才写入。旧版本和旧连接的确认失效。写入中断时保留待修复记录，按原版本重试补齐镜像。
- `/stock 继续建卡` 查看已核验、有持仓且未建卡的标的。用 `/stock 建卡 510001.SH` 逐只访谈。合并同标的，分别问账户用途。没有评估的健康度保持 UNASSESSED，不写目标价、止损或买卖决策。已存在的卡片不覆盖。

实测在真实 TUI 核验两个模拟账户、保存修改后的画像和一张跨账户 ETF 逻辑卡，后续模型通过 `memory_query` 读回确认内容与日志。模拟模型仅负责调用工具，用例未涉及真实投资判断。仍未验证跨渠道合并、微信钉钉投递、自动化委托和真实同花顺授权。

## 2026-12-20　双用户 TUI 与 Chromium 回调复验

使用 OpenClaw 2026.12.16，两个合成用户和一名管理员各用独立的临时 Gateway 和 TUI。按上面的代理登录步骤为两个用户分别启用原生 `per-requester` OAuth。模型由本地模拟服务代替，实际工具调用、表单提交和 Gateway 回调均走本机回环。未接入微信、手机浏览器或真实券商。

此前脚本手填了 `Origin`，遗漏了浏览器行为。Chromium 在授权页采用 `no-referrer` 时提交表单会发送 `Origin: null`，即使本人已在 TUI 确认也会收到 403。按 [Fetch 的 Origin 规则](https://fetch.spec.whatwg.org/#append-a-request-origin-header)，仅对成功返回的授权表单使用 `strict-origin`。复验时直接点击浏览器按钮，检查 POST 带有本服务的源，`Referer` 不含流程参数。回调重定向仍使用 `no-referrer`。服务端继续拒绝缺失、空源和异源请求。

| 操作 | 实测结果 |
| --- | --- |
| A、B 各自申请，管理员批准，分别在原会话确认并在原浏览器同意 | 两次回调均返回 200，`copilot_status` 均为已连接，两个工作区和授权独立。 |
| 在会话确认前提交、换用户确认、换浏览器提交、重复提交 | 均未获得授权。未确认或换浏览器提交返回 403，已用表单重放返回 400。 |
| 只有 A 核验账本，B 尝试使用 A 的确认码 | B 无法代确认。A 的简报包含两个模拟账户、一个合并标的，B 的 `brief` 为空。 |
| A 暂停、恢复、跳过风险偏好、修改画像并确认，再为跨账户持仓建卡 | 确认前读不到草稿，旧版本失效。确认后 A 读回修订后的画像、一张包含两个账户用途的卡片和两条无交易决策的日志。B 无保存记录。 |
| A 确认解绑后双方再次查询 | A 的工具刷新返回 `invalid_grant`，访谈要求重新连接。B 仍可查询连接状态。 |
