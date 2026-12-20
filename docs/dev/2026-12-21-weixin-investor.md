# 2026-12-21 微信私聊接入独立投资用户

## 适用范围

本机单独为已核实的微信用户开通一个新投资工作区。即使本人同时是[管理员](2026-12-20-openclaw-weixin-invites.md)，也要单独登记投资身份和完成 OAuth。没有个人版回退、管理员代授权、共享登录或自动复制历史。仍需保持好友邀请关闭。

## 本人操作

1. 在原微信 Bot 私聊单独发「投资接入」。核对新工作区、访问范围和数据用途。要继续，在原私聊发送 Bot 显示的「确认连接」和本次短语。5 分钟内有效。可发「取消连接」，过期后重发「投资接入」。
2. 看到「独立投资工作区已连接」后可发「初始化进度」。此时仅连接助理，同花顺需单独授权。用户不需要操作主机或复制任何回调地址。[手机账本授权设计](2026-12-21-mobile-ledger-consent.md)仍待实测。
3. 撤销助理连接时发「解绑」并按提示二次确认。撤销立即阻断此授权访问，保留独立工作区。券商授权独立管理。

## 部署边界

- 服务使用独立的数据目录和独立回环端口，执行 `stock-copilot mcp --transport http --host 127.0.0.1 --port <port> --openclaw-investor <private-json>`。配置包含 `account_sha256` 和 `sender_sha256`（已核实的规范机器人账号和原始发件人），以及各自独立的 `bridge_sha256`、`transport_sha256`、`gateway_port`。摘要是相应 UTF-8 原值的 SHA-256 小写十六进制。启动即为该登记身份分配独立用户，重复启动保留原用户。身份变动不能复用旧工作区。禁止使用管理员服务或演练配置、目录和秘密。
- 配置 [OpenClaw 逐请求人 OAuth](https://docs.openclaw.ai/cli/mcp/transports)，`gateway.publicOrigin` 是本机网关回环地址。服务器名为 `stock-investor`，目标为本机投资服务的 `/mcp`，使用 `streamable-http`、`auth=oauth`、`oauth.identity=per-requester`、`portfolio.read memory.read`，`X-Stock-Transport` 来自本机独立的随机传输凭证。仅公开初始化状态工具。微信操作由已验证私聊触发，不给普通模型开放管理权限。
- 在原插件目录一并部署 `investor.mjs`，新增 `config.investorFile`。私有文件限当前运行用户读取，包含 `accountHash`、`senderHash`、`secret`（独立的渠道凭证）、`port`、`gatewayPort`、`identityModule`、`oauthModule`。两个模块路径分别固定到已核验的 OpenClaw 发行包中导出请求人身份和 OAuth 函数的文件。当前微信插件不投递原生登录按钮。适配器按入站身份取得原生授权请求，服务只向同一次受信请求返回确认提示。授权码在用户确认后生成，适配器限定回调到同机 OpenClaw，再按请求人访问受保护的状态工具。函数属于版本相关的内部接口，升级后须重验。任何身份或配置不匹配时停止连接。
- 使用独立 HOME、数据目录、回环模拟微信服务和模拟用户验证。OpenClaw 2026.12.16 与微信插件 2.4.10 完成请求人登录、原私聊确认、网关回调及真实 MCP 状态调用。未打开主机浏览器，未触发模型。另测拒绝未认证的确认页请求、错误会话、错配短语和二次消费。未验证多位真人共享同一网关。
