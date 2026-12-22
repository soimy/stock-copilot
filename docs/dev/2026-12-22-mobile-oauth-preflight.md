# 2026-12-22 微信同花顺真实授权前核查

**保留模拟模式。** 一人微信演练已通过。还没有向同花顺注册这个公网回调，没有换票、读取账本或改变好友准入。本次只读核查线上配置，并在本地验证候选版本。公网当前是 `7d8fa8b` 的演练 Worker 和微信插件，Pages 保留原部署。

## 核查结果

| 项目 | 本次证据 | 真实授权前还要做什么 |
| --- | --- | --- |
| 同花顺授权服务器 | 匿名读取[授权元数据](https://tzzb.10jqka.com.cn/.well-known/oauth-authorization-server)返回 200。声明授权码、刷新、S256、动态注册、公共客户端认证方式 `none`。 | 确认允许为项目注册 `https://stock.nanoo.app/broker/oauth/callback`。动态注册会创建外部客户端，仅在获准后执行一次。必须核对注册回执。 |
| 资源和范围 | [根路径资源元数据](https://tzzb.10jqka.com.cn/.well-known/oauth-protected-resource)返回 200，资源标识为站点根地址，未列出范围。带 `/mcp` 后缀的发现路径返回 404。当前客户端使用 `/mcp` 和 `tools.read`，与上次[本人私网联调](2026-12-21-mobile-ledger-consent.md)一致。 | 不自动切换资源或扩大范围。需确认新客户端的资源参数和授权页只读范围。旧客户端成功不能证明新客户端可用。 |
| 部署 | 自定义域名有效，只有生产 Pages 绑定原 SQLite Durable Object。Worker 无公开子域、预览 URL、已启用的可观测日志、Logpush 或尾随消费者。网关和原配置核对一致。当日网关日志按固定格式查找，未命中完整票据、核对指令或含参回调地址。 | 不能据此断言平台、微信或浏览器不保留记录。[Pages 实时日志](https://developers.cloudflare.com/pages/functions/debugging-and-logging/)和 [Worker 日志](https://developers.cloudflare.com/workers/observability/logs/workers-logs/)需分别核对，关闭调试采集。 |
| 网络错误上报 | 不带凭证访问入口、回调与失败页，均返回 `no-store`、`no-referrer`，也有 Cloudflare 的 `NEL` 和 `Report-To`。成功采样为 0，策略有效期 7 天。 | [NEL 报告](https://developers.cloudflare.com/network-error-logging/)可包含 URL。未确认含参回调失败时的查询串处理，也无证据显示已发生泄露。核实当前外部 DNS 接入能否关闭或获得脱敏保证。不能假定有根域的区域设置权限。 |
| 超额与存储 | 生产、预览均为 `fail_open=true`。[Pages 免费请求](https://developers.cloudflare.com/pages/functions/pricing/)与 Workers 共享额度，[DO 请求与 SQLite 写入](https://developers.cloudflare.com/durable-objects/platform/pricing/)另计。DO 保留短时密文，5 分钟过期不等于物理清除，[SQLite 恢复历史](https://developers.cloudflare.com/durable-objects/api/sqlite-storage-api/)最长可回溯 30 天。 | 按[路由策略](https://developers.cloudflare.com/pages/functions/routing/)改为 Fail closed 并核实生产、预览及回滚影响。确认平台前置流量防护。未在公网压测或耗尽配额。 |

## 候选版本与验证

- 手机注册在向固定端点提交前检查域名、路径和发现元数据。回执必须确认精确的唯一 HTTPS 回调、公共客户端、授权码和刷新令牌。返回范围时只允许 `tools.read`。不能确认则停止并查明是否已创建客户端。CLI 原有本机回环流程单独验证。参见 [RFC 7591](https://www.rfc-editor.org/rfc/rfc7591.html) 与 [OAuth 安全最佳实践](https://www.rfc-editor.org/rfc/rfc9700.html)。
- Pages 在请求进入 DO 前拒绝缺少授权头或带浏览器来源头的主机 API 请求。两种回调实现均沿用每个安装同时最多 32 张的限制，另加从首次签发起每 60 秒最多签发 32 张。用完或取消不会返还额度。DO 计数随 SQLite 保留，独立 Python 服务重启会清空内存计数。该限制只约束已认证的创建请求，不防止匿名流量耗尽公网额度。
- 用本地 Wrangler 单独启动静态文件，验证没有动态逻辑时 `/open`、回调、`/done` 和 `/failed` 返回 404，不回显查询串、不加载脚本、不提供跳转，响应包含禁止缓存和隐藏来源的头。[静态 404](https://developers.cloudflare.com/pages/configuration/serving-pages/) 和 [静态响应头](https://developers.cloudflare.com/pages/configuration/headers/)不替代 Fail closed。线上尚未发布这批改动。

下一步按[部署说明](../cloudflare-mobile.md#真实授权前)逐项核实。真实登录、拒绝、换票、首次保存与跨用户隔离仍须在隔离测试身份下分开验收。
