# 2026-12-22 微信同花顺真实授权前核查

**一名预登记用户已在原微信私聊完成公网只读授权和首次保存。** 上午仅核对回调、换票和只读范围，下午经本人同意在全新的独立测试工作区接入账本。已恢复原投资服务和 `ffca5eb` 演练站点，好友入口仍关闭。

## 核查结果

| 项目 | 本次证据 | 目前结论和待确认项 |
| --- | --- | --- |
| 同花顺授权服务器 | 匿名读取[授权元数据](https://tzzb.10jqka.com.cn/.well-known/oauth-authorization-server)返回 200。声明授权码、刷新、S256、动态注册、公共客户端认证方式 `none`。 | 已按用户许可仅注册一次，回执确认唯一回调 `https://stock.nanoo.app/broker/oauth/callback`，见下文。复用已登记的客户端，不要重新注册。 |
| 资源和范围 | [根路径资源元数据](https://tzzb.10jqka.com.cn/.well-known/oauth-protected-resource)返回 200，资源标识为站点根地址，未列出范围。带 `/mcp` 后缀的发现路径返回 404。当前客户端使用 `/mcp` 和 `tools.read`，与上次[本人私网联调](2026-12-21-mobile-ledger-consent.md)一致。 | 上午以 `/mcp` 为资源换票，令牌响应明确返回 `tools.read`。下午复用同一公共客户端重新授权并成功读取首批账本。 |
| 部署 | 自定义域名有效，只有生产 Pages 绑定原 SQLite Durable Object。Worker 无公开子域、预览 URL、已启用的可观测日志、Logpush 或尾随消费者。网关和原配置核对一致。当日网关日志按固定格式查找，未命中完整票据、核对指令或含参回调地址。 | 不能据此断言平台、微信或浏览器不保留记录。[Pages 实时日志](https://developers.cloudflare.com/pages/functions/debugging-and-logging/)和 [Worker 日志](https://developers.cloudflare.com/workers/observability/logs/workers-logs/)需分别核对，关闭调试采集。 |
| 网络错误上报 | 不带凭证访问入口、回调与失败页，均返回 `no-store`、`no-referrer`，也有 Cloudflare 的 `NEL` 和 `Report-To`。成功采样为 0，策略有效期 7 天。当前账户未找到根域或子域的可管理 Zone。 | [NEL 报告](https://developers.cloudflare.com/network-error-logging/)可包含 URL。已记录风险，本阶段暂不处理。 |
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

用户明确许可后，执行一次动态注册，返回 HTTP 201。回执中的唯一地址精确匹配，认证方式为 `none`，没有客户端密钥，响应类型为 `code`，授权类型为 `authorization_code` 和 `refresh_token`。未返回 `scope` 或客户端管理地址。已在管理机仓库外的 `~/.local/share/stock-copilot-mobile-registration/receipt.json` 保存必要字段，回读核对标识及 `0600` 权限。仅临时验证期间为回调服务配置已登记的公共客户端，恢复演练后停用。

## 同花顺 form_post 核查

**尚不能确认同花顺支持 `response_mode=form_post`，继续使用 GET 回调。** [授权元数据](https://tzzb.10jqka.com.cn/.well-known/oauth-authorization-server)声明 `response_types_supported=["code"]`，未列出 `response_modes_supported`。[RFC 8414 第 2 节](https://www.rfc-editor.org/rfc/rfc8414.html#section-2)规定该项缺省值为 `query` 和 `fragment`，不含 `form_post`。未找到同花顺公开文档确认这项扩展。

复用已登记的公共客户端，用独立无登录会话对比默认请求和带 `response_mode=form_post` 的请求。两者都返回 302，指向同花顺站内同一路径。后者的跳转地址保留了该参数。另一组加 `prompt=none` 的对照也只收到站内 302。均未携带用户 Cookie、跟随跳转或提交表单。参数得到转发，最终的授权响应方式仍未知。

按[表单回传规范](https://openid.net/specs/oauth-v2-form-post-response-mode-1_0.html)，需确认浏览器将授权结果通过表单 POST 到已登记回调，且回调 URL 不带授权码。即使上游支持，当前 Pages 和独立回调服务仅接收 GET，显式设置的 [SameSite=Lax](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Set-Cookie#lax) Cookie 通常也不会随跨站 POST 发送。未改动回调路由或浏览器身份校验。

## NEL 风险记录

公网复查仍有 NEL 上报头。[W3C 上报算法](https://www.w3.org/TR/network-error-logging/#deliver-a-network-report)对 DNS 和连接阶段错误清除路径和查询串，对其他阶段没有同样保证。[Cloudflare 隐私说明](https://developers.cloudflare.com/network-error-logging/#privacy)指出报告由其接收。没有证据表明微信实际发送过含参报告。不能把关闭 Worker 日志等同于关闭浏览器上报。

部分错误报告可能包含入口票据或真实回调的 `code` 和 `state`。即使改用表单回调，入口链接的票据仍在查询串中。按本阶段决定，保留现有 DNS 和 Cloudflare 设置，暂不处理 NEL，不将关闭 NEL 作为下一步的前提。

## 微信真实授权验证与恢复

1. 用户授权范围仅限真实回调、换票及只读权限核对。版本 `70a0ded` 使用[仅验证真实授权](../cloudflare-mobile.md#仅验证真实授权)模式，复用原微信请求人身份、回环端口和授权绑定。暂停演练入口超过 5 分钟，两端使用本次专用安装凭证。公网先验证创建、打开和取消，核对同花顺授权端点、精确回调、`tools.read`、`/mcp` 与 S256，未跟随运营测试票据的外部跳转。
2. 首次真机点击「前往同花顺」后，用户报告本站显示 `{}`。核实验证表单误用了 `no-referrer`，移动视口 Chromium 实际提交时发送 `Origin: null`，公网复现 403。未采集真机请求头。修复 `2b9fed8` 按是否包含提交表单设置 `strict-origin`，浏览器的 `Referer` 只带站点来源，不带票据。结果页继续使用 `no-referrer`。缺失、空或错误来源仍返回 403，改为可读的重试提示。参见 [Fetch 来源头规则](https://fetch.spec.whatwg.org/#append-a-request-origin-header)。
3. 更新临时 Worker 后，用户重新发起，确认原微信收到「授权验证通过，同花顺已确认只读权限」。[验证分支](../../src/stock_copilot/openclaw/mobile_ledger.py)须匹配原请求人、回执和状态，使用本机 PKCE 校验值换票，[权限检查](../../src/stock_copilot/sync/oauth.py)仅在明确返回 `tools.read` 时给出该成功提示。依据为用户反馈及对应代码路径，核查记录不含微信私聊记录、回调参数或令牌。未记录当次手机网络类型。
4. 当日 11:28（北京时间）恢复原投资服务、演练 Worker 和演练入口。回读确认原网关配置、插件、启动定义、绑定和两环境超额策略保持一致。已移除临时服务、恢复任务及本机临时凭证文件。原演练凭证已通过创建、取消、模拟拒绝、同意、领取和重放拒绝复测。没有请求撤销同花顺侧授权。

本地 Python 全量 128 项、Cloudflare 互通 33 项、Worker 与微信演练 12 项、OpenClaw 11 项通过。已有工作区的防覆盖测试使用合成数据。上午的验证未查询或保存账本，也未留存换得的令牌。

## 独立测试账本首次保存

1. **范围**　本人选择用原微信私聊和全新测试目录。版本 `bc31606` 复用原请求人身份和绑定，[临时投资服务](../cloudflare-mobile.md#独立测试账本)仅允许本人，微信与 MCP 都指向 `trial-users/<uid>`。切换前确认测试目录不存在。暂停演练超过 5 分钟，启用临时安装凭证和定时恢复任务。北京时间 17:43 核实公网授权页、同花顺跳转参数及取消后测试票据失效，再切换本机投资服务。
2. **本人核对**　本人发「授权账本」，在手机上完成同花顺授权并把核对指令发回原私聊。[投资服务](../../src/stock_copilot/openclaw/mobile_ledger.py)主动领取回执、换票，用[适配器](../../src/stock_copilot/sync/tzzb_adapter.py)只读查询账户、持仓及当日流水。待确认批次留在内存。用户报告收到「已核验并保存」，对应代码要求原私聊发回本批确认指令，保存前复核会话和有效期。没有收集账号、持仓明细或核对指令作为验收记录。
3. **读回与恢复**　确认前未见测试目录。切回前后均核实测试凭证和快照库独立且权限为 `0600`，SQLite 只读检查通过，状态为 `complete` 且存在账户快照。日常凭证和数据库的文件标识、大小、权限与修改时间未变，未读取日常账本内容。17:47 恢复原投资服务、演练 Worker 和微信演练入口，核对绑定、启动配置、插件和公网版本，移除临时恢复任务及本机临时安装密钥文件。模拟拒绝、同意、领取和拒绝重放复测通过。保留独立测试账本和凭证，未撤销同花顺侧授权。

**SQLite 复查**　此次测试库按普通只读方式连同 WAL 读取正常。仅以 `immutable=1` 打开主文件时看不到快照表，请保留整个目录，勿单独搬动主库或删除配套文件。合成测试复现了改名时暂存库连接仍可用。后续修复 `35728fa` 保留事务提交与回滚，并在退出时关闭连接。新增测试验证移动前所有暂存连接都已关闭，移动后单独主库可读。Python 全量 132 项、本地 Cloudflare 互通 37 项通过。修复未重新部署到日常服务，未改写已保存的测试库。

本次未记录手机网络类型，未验证持续同步、券商数据时效或同花顺令牌刷新。真实拒绝、两名获批微信用户分别使用蜂窝网络完成接入及跨用户隔离仍待验收。
