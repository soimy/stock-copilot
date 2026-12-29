# 2026-12-28 行情数据源、多源降级与分层缓存策略

> 适用模块：`src/stock_copilot/market/{sources,risk,dossier,pulse}.py`

## 1. 背景与目标

Stock-Copilot 默认以零额外 API Key 运行。东方财富 `push2.eastmoney.com` / `push2his.eastmoney.com` 行情集群频繁出现服务端主动断连（`RemoteDisconnected` / `EOF`）与限流，而东财其他业务域名（公告、F10、基金重仓、新闻搜索）以及腾讯、新浪、财联社相对稳定。

本地 CLI、远程 CLI、stdio MCP 和 HTTP MCP 共用以下规则。

1. 东财行情按 `secid` 直连，避免全局会话补丁、代码搜索缓存和隐式重试。日线请求的连接和读取超时各为 4 秒，风险与复盘批量任务最多等待 30 秒。
2. `sources.py` 按上游维护进程内熔断器。连续两次连接失败、超时、HTTP 429 或 5xx 触发 180 秒冷却。单标的空数据、字段缺失、停牌和代码错配不计入。已在途的成功请求不能提前解除冷却。
3. 日线及复权因子出现代码或市场错配时停止降级，向技术面、风险和复盘调用方返回明确的 `日线标的不匹配` 错误。
4. 由当前认证工作区确定 `market_cache/`。进入线程池前绑定目录并传给任务。写入时短暂持有文件锁，比较请求发起时间，使用同目录临时文件原子替换。网络请求期间不持锁。

---

## 2. 数据源优先级与降级矩阵

| 数据维度 | `TUSHARE_TOKEN` 已配置 | 默认（零密钥）主备顺序 | 备注 |
| :--- | :--- | :--- | :--- |
| **历史日线（前/后/不复权）** | `Tushare Pro` (`daily`/`fund_daily`/`index_daily` + `adj_factor`/`fund_adj`) → 东财 `push2his` → 腾讯 `newfqkline` | 东财 `push2his`（熔断则跳过） → 腾讯 `proxy.finance.qq.com/.../newfqkline/get` | 腾讯每次请求 640 根，向前翻页。指数允许原始日线。ETF 仅在独立核验无分红拆分后允许用原始日线满足前复权请求。港股不套用内地收盘缓存 |
| **前 20 日高低点（`pulse`/`watch`）** | 同右 | 腾讯 `newfqkline`（24h 缓存） | 核验市场、代码、日期、价格与成交量，排除当日，前 20 个交易日缺一则不出高低点 |
| **实时报价 / 五档 / ETF IOPV** | 同右 | 腾讯 `qt.gtimg.cn`（批量请求） | 单次批量拉取全部标的与指数 |
| **尾盘 30m 异动** | 同右 | 东财 15m（熔断则跳过） → 新浪 1m（`quotes.sina.cn`） | `source` 字段标明 `eastmoney_15m` 或 `sina_1m` |
| **日度 / 5 日主力资金流** | `Tushare Pro` (`moneyflow`，仅个股) → 东财 `push2his` → 新浪 `MoneyFlow` | 东财 `push2his`（熔断则跳过） → 新浪 `vip.stock.finance.sina.com.cn/.../MoneyFlow.ssl_qsfx_lscjfb` | 新浪同时覆盖个股与 ETF；`source` 字段标明 `tushare` / `eastmoney` / `sina`（大单口径略有差异） |
| **个股基本面（行业/ROE/利润率/净利润）** | `Tushare Pro` (`stock_basic` + `fina_indicator` + `income`) → 东财（Tushare 无数据时尝试 `push2`，F10 补缺） → `base_<symbol>.json` | 东财 `push2`（熔断则跳过） → 东财 F10（`emweb.securities.eastmoney.com`） → `base_<symbol>.json` 历史字段回退 | 腾讯报价优先提供 PE-TTM、PB、总市值和流通市值，估值不进基本面冷缓存 |
| **ETF 十大重仓** | 同右 | 东财移动端 `fundmobapi.eastmoney.com` | 独立于 `push2`，仅在缺失市值时才尝试 `push2` |
| **公告 / 新闻 / 7×24 快讯** | 同右 | 东财公告 `np-anotice-stock` / 东财搜索 `search-api-web` / 财联社 `cls.cn` | 均不经过 `push2`/`push2his` |
| **盘中分时资金流（`pulse`）** | 同右 | 东财 `push2`（带独立冷却 `eastmoney_push2_flow`） | 失败时独立降级，不影响报价、分钟线与板块 |

---

### 数据口径

- 日线及日度资金流用 `source_errors` 按来源给出失败原因，组合风险和复盘按标的放入 `price_sources`。脉冲数据失败用 `reason`，区分超时、网络异常、字段缺失和解析异常。只输出稳定分类，不透传上游异常文本。
- 日度资金流的 `unit=wan_cny` 用于净额字段，`methodology` 说明计算方法。`is_fallback` 相对配置的首选源判断，`source_changed` 比较上次完整盘后缓存。不同来源的净额不可拼接或推导方向反转。切源或使用备源时附带口径提示。

- 腾讯缺少 `qfqday` 时，仅对代码与基金档案标题均指向 ETF 的标的，核对天天基金分红送配页。两张表须分别明确显示无分红、无拆分，且腾讯每根原始日线的事件字段均为空对象。任一校验失败时保留缺口。此路径不用于后复权。技术面、组合 `price_sources` 和盯盘高低点标明 `source=tencent`、`adjustment_basis=raw_no_actions`。日线缓存保留来源，按收盘日失效。
- 市场广度读取乐咕乐股的涨跌概览卡片，兼容旧表格。核对当日时间、卡片样本总数与涨跌停家数，收盘后拒绝盘中快照。

- 日线日期须严格递增且唯一。盘中仅保留上一收盘日及以前的数据。交易日历未知或港股缺少独立日历时排除当天，禁用收盘缓存。腾讯翻页去掉重叠日期，无法向前推进时报错。不复权日线在除权事件缺乏基准价时将涨跌幅留空。
- Tushare 交易日与因子按日期匹配，因子须为有限正数。前复权用当日因子除以末日因子，后复权乘当日因子。指数跳过复权。日线成交额统一为元，腾讯万元乘 10,000，Tushare 千元乘 1,000。
- 新浪主力净额取 `r0_net + r1_net`（元），四档总额缺项时不计算占比。Tushare [moneyflow](https://tushare.pro/document/2?doc_id=170) 以万元计，取超大单与大单买卖差额。五日累计要求五个不同交易日均有值。
- `latest_net_profit_yi` 取同报告期 [income](https://tushare.pro/document/2?doc_id=33) 合并报表 `n_income_attr_p` 或 F10 `PARENTNETPROFIT`，元除以 1 亿。扣非利润 `profit_dedt` 不参与填充。ROE 优先取 [fina_indicator](https://tushare.pro/document/2?doc_id=79) 的 `roe_waa` 或 F10 `ROEJQ`，缺失时才用普通 ROE。银行毛利率留空，非银行缺毛利率时不写完整冷缓存。
- 同一请求使用发起时的交易阶段。跨阶段时标记 `session_changed`。收盘报价时间早于当日 15:00、日线或资金流日期落后、尾盘不完整时不写整包。迟到数据保留真实日期，下一次查询继续尝试更新。

## 3. 分层缓存策略（工作区 `market_cache/`）

| 温度 | 文件路径 | 缓存策略 | 说明 |
| :--- | :--- | :--- | :--- |
| **整包快捷层** | `<symbol>_<YYYYMMDD>_<SESSION>[_ws]_v4.json` | 连续交易、集合竞价和开盘前 5 分钟上限 **15 秒**，其他已知阶段 **1800 秒** | 盘中同时验证请求起点和报价时间。冷缓存已过期或已更新时重建整包 |
| **温层：已收盘日线** | `daily/<symbol>_adj<0\|1\|2>.json` | 仅在 `CLOSED` / `NON_TRADING_DAY` 读写；按最新收盘日 `as_of` 与起始日期 `start` 命中 | `dossier`、`risk`、`review` 共享，末行须为最新收盘日，覆盖所需区间才命中。强刷重拉已有完整区间，成功后更新 |
| **温层：尾盘与日度资金流** | `warm_flow_<symbol>.json` | 仅在 `CLOSED` 且尾盘完整、主力净额有效、两者日期均为当天时复用 | 盘中不落盘。强刷重新采集。备源在温层和整包中均最多复用 180 秒 |
| **分源记录** | `flow_<source>_<symbol>.json` | 保留各来源最近一份有效盘后日度资金流及抓取时间 | 仅用于核对，历史值不填入新结果 |
| **冷层：基本面 / ETF 重仓** | `cold_fund_<symbol>.json` | 常规 **24 小时**；`force_refresh=True` 时若核心字段完整且 **6 小时内**仍复用 | 仅当核心字段完整时写入；读取时始终叠加最新实时估值/IOPV |
| **冷层：公告与媒体新闻** | `cold_news_<type>_<symbol>.json` | **30 分钟**；`force_refresh=True` 跳过 | 公告用 `ann`，媒体用资产类型。独立缓存成功项，失败项标记 `unavailable`。增强搜索保留独立 6 小时缓存 |
| **字段级兜底** | `base_<symbol>.json` | 保留基本面字段最近一次成功值与时间，忽略旧版利润缓存 | 回填字段在 `degraded_fields` 标明原始时间，回填不重置冷缓存时效 |

---

## 4. `TUSHARE_TOKEN` 配置说明

- 进程环境变量优先。未设置时按需读取项目 `.env`，修改或移除令牌无需重启。切换令牌后清除旧的 Tushare 冷却状态。未配置时不请求 Tushare。
- 通过 `https://api.tushare.pro` 调用 HTTP API。明确的认证失败触发全局冷却，参数错误不会。权限或配额不足只冷却对应接口，其他接口继续使用。
- 以各接口的实际权限为准，尤其要分别确认 [fund_daily](https://tushare.pro/document/2?doc_id=127) 与 [fund_adj](https://tushare.pro/document/2?doc_id=199)。更换令牌不清空已验证行情，优先级在下次拉取时生效。
