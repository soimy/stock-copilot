# 手机回调与 Cloudflare 部署

日常好友接入使用 [真实授权配置](#真实授权前)和[微信用户步骤](mobile-ledger.md#微信用户怎么操作)。演练、仅验证和独立测试账本是隔离测试模式，旧版测试口令不适用于当前助手。

手机演练全程使用微信私聊和微信内网页，用户无需扫描电脑二维码或操作终端。保留 Name.com 托管和 `stock` 指向 `stock-nano.pages.dev` 的 CNAME。原 Pages 项目为 `stock-nano`，授权只允许 `https://stock.nanoo.app`。无需改动原 Worker、开放本机入站、启用好友或更换本人账本。

## 手机用户怎么演练

仅供已开通演练的本人私聊使用。演练不登录同花顺，不访问账本。

1. 给微信里的投资助理发「授权演练」，点助理回复的一次性链接。
2. 选「模拟同意」，点「复制整条指令」。如果无法复制，长按整行复制。
3. 回刚才的助理私聊，粘贴并发送「核对演练 …」整行。收到「微信演练通过」才算完成。全程 5 分钟有效。

选择「模拟拒绝」后，在同一私聊发「取消演练」。需要重试再发「授权演练」。不要转发、引用消息、单发数字或发送网页地址。如出现真实登录提示，立即停止。

## 部署者先做本地预检

使用 Node.js 22.19 以上、Python 3.11 以上和 uv。从仓库根目录运行，无需登录云端。

```sh
uv sync --locked
(cd integrations/mobile-relay/cloudflare && npm ci && npm test && npm run check)
STOCK_TEST_CLOUDFLARE=1 uv run --locked pytest -q tests/test_mobile_ledger.py
```

## 部署演练

1. 核对 Cloudflare 账户、原 Pages 项目和可回滚的探针版本。确认没有同名的其他 Worker。检查 [Free 配额](https://developers.cloudflare.com/durable-objects/platform/pricing/)，关闭 Worker 和 Pages 的访问日志、实时跟踪、请求采样及第三方分析。核查平台日志政策并限制重复请求。不要记录 URL、Cookie、请求头、响应内容或聊天全文。站点仍是受信方。

2. 在有 Wrangler 部署权限的管理机新建一个无公网路由、无 workers.dev 或预览地址的独立 Worker。第一次部署建立 SQLite 类 `Receipts`。init 只创建新的私有演练密钥 `~/.stock-nano-drill.key`，已有时跳过这一步。管道仅把含安装摘要的 JSON 存入 Worker 的 `RELAY_CONFIG` secret。不要上传本机密钥。

   ```sh
   cd integrations/mobile-relay/cloudflare
   npx wrangler whoami
   npx wrangler deploy
   uv run --locked python drill.py init > /dev/null
   uv run --locked python drill.py config | npx wrangler secret put RELAY_CONFIG
   mkdir -p dist
   (cd pages && zip -X -FS ../dist/stock-nano-pages.zip index.html 404.html _headers _worker.js)
   ```

3. 在原 **Pages 项目**的生产设置中选 Settings → Bindings → Add → Durable Object。变量名 `RECEIPTS`，选择 `stock-nano-receipts` 下的 `Receipts`。预览环境不绑定。按[官方说明](https://developers.cloudflare.com/pages/functions/bindings/)保存后重新部署。使用原项目的 Create deployment 上传 `dist/stock-nano-pages.zip`，先核对压缩包只有上述四个文件。不要上传 Worker 目录、源码仓库和本机配置。

4. 确认 [探针](https://stock.nanoo.app/probe)返回 `STOCK-NANOO-OK-v1`、匿名 POST `/start` 返回 401、`/_worker.js` 和 `/mcp` 返回 404。匿名 401 只证明边缘入口拒绝请求。另查 `/failed` 是否显示「演练未完成」，再从微信验证一次完整演练。若返回 503，检查 Worker secret 和运行状态。404 时检查绑定、域名和部署版本。

5. 部署同一版本的微信插件文件，包含 `weixin-admin/drill.mjs`。在插件主机上使用已登记的演练安装密钥，执行下列命令。路径替换为原插件的 `investorFile`。只会在旁边新建 `investor.json.drill.json`，权限为 `0600`，不覆盖原文件。演练仅对原预登记投资身份启用，好友和其他会话不能参与。未配置时关闭。

   ```sh
   uv run --locked python drill.py weixin --investor-file /private/investor.json
   ```

   加载新版插件后，按上方微信步骤验证同意、拒绝、取消和重试。测试结束移除该演练专用文件即可关闭入口，无需改动原配置。核对指令不能用于真实授权，手机不接触安装密钥。不要记录微信消息、临时链接或核对数字。

6. **升级回滚**时，在 [Pages](https://developers.cloudflare.com/pages/configuration/rollbacks/) 和 [Worker](https://developers.cloudflare.com/workers/versions-and-deployments/rollbacks/) 分别选取升级前记录的生产版本。单独核对两环境的超额策略及绑定。保留原 `RELAY_CONFIG` 和回执数据库，复查演练结果页和原私聊流程。恢复旧数据库可能让已用回执重新生效。

仅在**撤出演练并停用整个回调服务**时，先用 `npx wrangler secret delete RELAY_CONFIG` 停用专用 Worker，恢复 Pages 到核对过的探针版本，移除生产绑定并重新部署探针。勿删除账本或更改 DNS。

## 仅验证真实授权

此模式只供临时验证，使用已连接的预登记微信私聊。用户发「授权账本」，确认回复及网页都写有「不查询或保存账本」后，再到同花顺官网核对只读权限。登录后点「复制整条指令」，回原私聊粘贴发送。若提示正在验证，稍后发「账本进度」。5 分钟内有效。发「取消账本」可结束本次验证。同花顺侧的授权如需撤销，请在官网管理。

投资服务使用独立的临时私有配置，`mobile` 内显式设置 `"verify_only": true`，不启用好友。回调站使用下方已登记客户端和新的安装凭证。Cloudflare 将 `mode` 设为 `verify`，独立 Python 回调站则设 `verify_only` 为 `true`。两端用途须匹配，入口只允许原微信本人核对。继续执行下方上线前检查，保留原配置和回滚版本。

验证成功时只报告换票响应是否明确给出 `tools.read`。省略范围时单独提示，返回额外权限或异常字段时验证失败。服务不留存同花顺令牌，不查询或保存账本，也不接受保存指令。验证结束后停用临时服务和凭证，恢复演练版本与原配置，核对演练入口和原工作区仍受保护。

## 独立测试账本

已保存日常账本的本人可在原微信私聊测试首次接入。运营者在临时投资服务配置顶层明确设置 `"trial_workspace": true`，使用真实只读授权的 `mobile` 配置、新安装凭证和下方 `broker` 模式。关闭好友、审批和仅验证模式。保持原身份、授权库、回环地址和传输凭证，核对绑定一致。日常和临时服务不可同时运行。

测试时确认助理回复以「【独立测试账本】」开头。本模式保留旧版指令。发「授权账本」并完成同花顺授权，复制整条核对指令回原私聊发送。核对本人账户后才发送助理给出的整行「确认账本 …」。待确认数据仅在内存中。确认后，凭证和首批快照仅保存到 `openclaw-investor/trial-users/<uid>`。该目录独立于日常 `users/<uid>`。测试目录已存在时不会覆盖，不能通过聊天指定目录。结束后恢复原服务和演练站点，保留已确认的测试账本。恢复配置不会自动撤销同花顺侧授权。

## 真实授权前

先按[上线前核查记录](dev/2026-12-22-mobile-oauth-preflight.md)确认以下事项。

- 在 Pages 项目 Settings → Runtime 选择 Fail closed，并回读生产及预览设置。当前站点两者已关闭超额静态回退。静态错误页只用于兜底。
- 禁止平台日志和实时调试采集含参回调地址，核实边缘流量保护和免费配额。浏览器网络错误上报可能含敏感查询串，已在[核查记录](dev/2026-12-22-mobile-oauth-preflight.md#nel-风险记录)中单列风险，本阶段暂不处理。
- 使用模拟用户复测同意、拒绝、过期和重新发起。每套安装从首次成功新建起，60 秒内最多新建 32 张票据。达到上限后等待窗口结束，不要循环重试。已发出的有效票据仍能领取或取消。
- 本项目已登记唯一 HTTPS 回调。复用已核对的公共客户端，跳过重复注册。核对资源地址和只读范围。新建隔离测试身份，保留本人现有工作区。

完成核查后，先关闭微信演练入口。精确回调为 `https://stock.nanoo.app/broker/oauth/callback`。回到仓库根目录，按[站点配置](mobile-ledger.md#由站点运营者配置)第 2 步准备**新安装凭证**。先停用演练并等待旧票据过期。将下方配置作为 Worker 的 RELAY_CONFIG，保留本机密钥原文。

```json
{
  "mode": "broker",
  "origin": "https://stock.nanoo.app",
  "client_id": "<同花顺公共客户端标识>",
  "installations": ["<新安装凭证的64位小写十六进制摘要>"]
}
```

正式与演练模式只能由运营者配置，手机不能切换。Cloudflare 能看到短时授权码，数据库仅保存加密后的授权码，备份保留期可能超过回执有效期。先使用隔离投资服务验证真实跨站登录、拒绝、失效、原私聊领取和账号归属。不要为测试改动日常 OpenClaw 配置或本人已保存账本。
