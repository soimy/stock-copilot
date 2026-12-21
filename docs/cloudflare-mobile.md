# 手机回调演练与 Cloudflare 部署

仅供部署者使用。普通用户仅操作手机。保留 Name.com 托管和 `stock` 指向 `stock-nano.pages.dev` 的 CNAME。原 Pages 项目为 `stock-nano`，授权只允许 `https://stock.nanoo.app`。无需改动原 Worker、开放本机入站、启用好友或更换本人账本。

## 先做本地预检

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
   (cd pages && zip -X ../dist/stock-nano-pages.zip index.html _worker.js)
   ```

3. 在原 **Pages 项目**的生产设置中选 Settings → Bindings → Add → Durable Object。变量名 `RECEIPTS`，选择 `stock-nano-receipts` 下的 `Receipts`。预览环境不绑定。按[官方说明](https://developers.cloudflare.com/pages/functions/bindings/)保存后重新部署。使用原项目的 Create deployment 上传 `dist/stock-nano-pages.zip`，先核对压缩包只有上述两个文件。不要上传 Worker 目录、源码仓库和本机配置。

4. 确认 [探针](https://stock.nanoo.app/probe)返回 `STOCK-NANOO-OK-v1`、匿名 POST `/start` 返回 401、`/_worker.js` 和 `/mcp` 返回 404。匿名请求返回 503 时检查 Worker secret 和运行状态，404 时检查绑定、域名和部署版本。

5. 仍在上述子目录运行 `uv run --locked python drill.py phone`。运营者在自己的手机微信内通过蜂窝网络打开一次性链接，见到「手机回调演练」后选「模拟同意」。只在发起设备的私有终端输入 8 位数字，保留开头的零。演练页只复制数字，不生成微信指令。应看到回执匹配和重复领取被拒绝。另发起一次选「模拟拒绝」，看到「演练未完成」后在终端回车。若有真实登录提示，立即停止。不要将数字或链接发给机器人、第三方或协作聊天。此步骤不测试同花顺跨站跳转或真实微信私聊。

6. 回滚时先用 `npx wrangler secret delete RELAY_CONFIG` 停用专用 Worker，恢复 Pages 到核对过的探针版本，移除生产绑定并重新部署探针。勿删除账本或更改 DNS。回执最多有效 5 分钟。不要恢复旧的回执数据库。

## 真实授权前

只有获准使用公共客户端、核查日志和限流并完成手机演练后才切换。精确回调为 `https://stock.nanoo.app/broker/oauth/callback`。回到仓库根目录，按[站点配置](mobile-ledger.md#由站点运营者配置)前两步准备**新安装凭证**。先停用演练并等待旧票据过期。将下方配置作为 Worker 的 RELAY_CONFIG，保留本机密钥原文。

```json
{
  "mode": "broker",
  "origin": "https://stock.nanoo.app",
  "client_id": "<同花顺公共客户端标识>",
  "installations": ["<新安装凭证的64位小写十六进制摘要>"]
}
```

正式与演练模式只能由运营者配置，手机不能切换。Cloudflare 能看到短时授权码，数据库仅保存加密后的授权码，备份保留期可能超过回执有效期。先使用隔离投资服务验证真实跨站登录、拒绝、失效、原私聊领取和账号归属。不要为测试改动日常 OpenClaw 配置或本人已保存账本。
