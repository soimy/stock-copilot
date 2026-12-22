# 2026-12-22 微信同花顺真实授权前核查

**公网回调已注册，继续保留模拟模式。** 一名预登记用户已完成微信演练。防护升级后，Pages 和回执 Worker 运行 `ffca5eb`，原微信插件保持不变。没有登录同花顺、换票、读取账本或开放好友。

## 核查结果

| 项目 | 本次证据 | 真实授权前还要做什么 |
| --- | --- | --- |
| 同花顺授权服务器 | 匿名读取[授权元数据](https://tzzb.10jqka.com.cn/.well-known/oauth-authorization-server)返回 200。声明授权码、刷新、S256、动态注册、公共客户端认证方式 `none`。 | 已按用户许可仅注册一次，回执确认唯一回调 `https://stock.nanoo.app/broker/oauth/callback`，见下文。复用已登记的客户端，不要重新注册。 |
| 资源和范围 | [根路径资源元数据](https://tzzb.10jqka.com.cn/.well-known/oauth-protected-resource)返回 200，资源标识为站点根地址，未列出范围。带 `/mcp` 后缀的发现路径返回 404。当前客户端使用 `/mcp` 和 `tools.read`，与上次[本人私网联调](2026-12-21-mobile-ledger-consent.md)一致。 | 不自动切换资源或扩大范围。需确认新客户端的资源参数和授权页只读范围。旧客户端成功不能证明新客户端可用。 |
| 部署 | 自定义域名有效，只有生产 Pages 绑定原 SQLite Durable Object。Worker 无公开子域、预览 URL、已启用的可观测日志、Logpush 或尾随消费者。网关和原配置核对一致。当日网关日志按固定格式查找，未命中完整票据、核对指令或含参回调地址。 | 不能据此断言平台、微信或浏览器不保留记录。[Pages 实时日志](https://developers.cloudflare.com/pages/functions/debugging-and-logging/)和 [Worker 日志](https://developers.cloudflare.com/workers/observability/logs/workers-logs/)需分别核对，关闭调试采集。 |
| 网络错误上报 | 不带凭证访问入口、回调与失败页，均返回 `no-store`、`no-referrer`，也有 Cloudflare 的 `NEL` 和 `Report-To`。成功采样为 0，策略有效期 7 天。 | [NEL 报告](https://developers.cloudflare.com/network-error-logging/)可包含 URL。未确认含参回调失败时的查询串处理，也无证据显示已发生泄露。当前账户查询根域及子域，均未找到可管理的 Zone，无法使用区域开关。待确认该 Pages 域名能否单独关闭上报或保证查询串脱敏。 |
| 超额与存储 | 生产、预览均已从 `fail_open=true` 切到 `false`。[Pages 免费请求](https://developers.cloudflare.com/pages/functions/pricing/)与 Workers 共享额度，[DO 请求与 SQLite 写入](https://developers.cloudflare.com/durable-objects/platform/pricing/)另计。DO 保留短时密文，5 分钟过期不等于物理清除，[SQLite 恢复历史](https://developers.cloudflare.com/durable-objects/api/sqlite-storage-api/)最长可回溯 30 天。 | 已回读两环境 [Fail closed](https://developers.cloudflare.com/pages/functions/routing/) 和旧版本可用性。确认平台前置流量防护。未在公网压测或耗尽配额。 |

## 防护版本与验证

- 手机注册在向固定端点提交前检查域名、路径和发现元数据。回执必须确认精确的唯一 HTTPS 回调、公共客户端、授权码和刷新令牌。返回范围时只允许 `tools.read`。不能确认则停止并查明是否已创建客户端。CLI 原有本机回环流程单独验证。参见 [RFC 7591](https://www.rfc-editor.org/rfc/rfc7591.html) 与 [OAuth 安全最佳实践](https://www.rfc-editor.org/rfc/rfc9700.html)。
- Pages 在请求进入 DO 前拒绝缺少授权头或带浏览器来源头的主机 API 请求。两种回调实现均沿用每个安装同时最多 32 张的限制，另加从首次签发起每 60 秒最多签发 32 张。用完或取消不会返还额度。DO 计数随 SQLite 保留，独立 Python 服务重启会清空内存计数。该限制只约束已认证的创建请求，不防止匿名流量耗尽公网额度。
- 用本地 Wrangler 单独启动静态文件，验证没有动态逻辑时 `/open`、回调、`/done` 和 `/failed` 返回 404，不回显查询串、不加载脚本、不提供跳转，响应包含禁止缓存和隐藏来源的头。[静态 404](https://developers.cloudflare.com/pages/configuration/serving-pages/) 和 [静态响应头](https://developers.cloudflare.com/pages/configuration/headers/)不替代 Fail closed。未在公网主动耗尽额度。

## 公网演练复测

- 独立审核后保留原域名、安装凭证和 SQLite 命名空间。生产绑定仍只有 `RECEIPTS`，预览无绑定。确认两环境除 `fail_open` 外其余部署配置未变，旧版 Pages 和 Worker 均可回滚。未改 DNS、OpenClaw 配置和本人工作区。
- 探针返回 200，匿名新建、领取和取消均返回 401。`/_worker.js`、`/mcp` 及默认 Pages 域名下的 `/start` 和 `/failed` 返回 404。模拟拒绝使票据作废，模拟同意后能领取一次。两套浏览器会话互换回调或核对指令均失败，并发领取各只有一次成功。
- 同一模拟用户先打开有效入口，等待超过 5 分钟。第 306 秒复查时，旧链接 GET、POST 均跳至失败页，取消旧票据返回 404。重新发起获得不同链接，主动取消后无法再使用。
- 独立进程加载与仓库一致的已安装微信演练模块，使用合成身份连接公网，完成拒绝、取消、重试、同意、核对及重放拒绝。未向微信发消息，未复测真人手机或验证两个真实工作区。

## 公共客户端注册

用户明确许可后，执行一次动态注册，返回 HTTP 201。回执中的唯一地址精确匹配，认证方式为 `none`，没有客户端密钥，响应类型为 `code`，授权类型为 `authorization_code` 和 `refresh_token`。未返回 `scope` 或客户端管理地址。已在管理机仓库外的 `~/.local/share/stock-copilot-mobile-registration/receipt.json` 保存必要字段，回读核对标识及 `0600` 权限。未向公网演练服务提供该客户端标识。

## 真实授权前的限制

公网复查仍有 NEL 上报头。[W3C 上报算法](https://www.w3.org/TR/network-error-logging/#deliver-a-network-report)对 DNS 和连接阶段错误清除路径和查询串，对其他阶段没有同样保证。[Cloudflare 隐私说明](https://developers.cloudflare.com/network-error-logging/#privacy)指出报告由其接收。没有证据表明微信实际发送过含参报告。不能把关闭 Worker 日志等同于关闭浏览器上报。

下一步先核实回调查询串的处理和边缘流量保护。若保留外部 DNS，优先确认平台能否对该主机关闭上报或保证脱敏。同花顺发现信息没有声明 `form_post`，不能假定可将授权码移出查询串。按[部署说明](../cloudflare-mobile.md#真实授权前)准备隔离测试身份后，分别验收真实登录、拒绝、换票、首次保存与跨用户隔离。
