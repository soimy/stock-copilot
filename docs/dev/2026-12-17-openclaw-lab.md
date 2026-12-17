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
