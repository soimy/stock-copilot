# 2026-12-28 行情数据源审计报告、付费评估与 P0/P1 落地进展

> 日期：2026-12-28
> 关联规格：[行情数据源、多源降级与分层缓存策略](../specs/2026-12-28-market-data-resilience.md)

---

## 1. 问题起因

盘后复盘出现数据缺口：个股/ETF `1_price_and_technicals`（均线、MACD、RSI14、ATR14、Alpha）及 `risk`（波动率、最大回撤、Beta）整体缺失；而收盘报价、尾盘 30m、官方公告、ETF IOPV 等维度完整。

经排查定位：
- `src/stock_copilot/market/risk.py` 中 `daily_history()` 原本仅请求东方财富 `https://push2his.eastmoney.com/api/qt/stock/kline/get`，无备源降级。
- 实测 `push2his.eastmoney.com` 对该接口在服务端直接断连（Python `requests`、`curl` HTTP/2、HTTP/1.1 与明文 HTTP 均稳定返回上游 `EOF`），且 `push2.eastmoney.com` 的个股基本面（`/api/qt/stock/get`）与盘中资金流（`/api/qt/stock/fflow/kline/get`）同样存在高频 `EOF`。

---

## 2. 仓库数据源全景审计报告

> 以下数据基于 2026-12-28 盘后（16:13–16:45 CST）在临时隔离工作区对源码链路与公网接口的实测结果，不涉及任何实盘账本或个人记忆。

| 业务模块 | 源码位置 | 改造前主源 / 域名 | 实测状态 | 发现的风险与缺陷 |
| :--- | :--- | :--- | :--- | :--- |
| **历史日线 / 个股与组合风险 / 决策复盘** | `src/stock_copilot/market/risk.py` | 东财 `push2his.eastmoney.com/api/qt/stock/kline/get` | **100% `EOF` 失败** | 单点无降级；无域名冷却；盘后重复查询无本地日线缓存 |
| **实时报价 / 五档盘口 / ETF IOPV** | `src/stock_copilot/market/dossier.py` | 腾讯 `qt.gtimg.cn/q=...` | 0.08s 正常 | 批量查询快，但 `dossier` 整包 30m 缓存在盘中过粗 |
| **尾盘 30m 异动** | `src/stock_copilot/market/dossier.py` | 东财 `ef.stock.get_quote_history(klt=15)` → 新浪 `quotes.sina.cn` 1m | 东财 `EOF`，新浪 0.26s 正常 | `efinance` 全局 `CustomedSession` 默认 `timeout=180s`，黑洞超时会阻塞整次调用 |
| **日度 / 5 日主力资金流** | `src/stock_copilot/market/dossier.py` | `ef.stock.get_history_bill()`（`http://push2his.eastmoney.com/.../fflow/daykline/get`） | **高频 `EOF`** | 与日线共用 `push2his` 集群，无降级，且无短超时保护 |
| **个股基本面（行业/ROE/利润率/净利润）** | `src/stock_copilot/market/dossier.py` | `ef.stock.get_base_info()`（`push2.eastmoney.com/api/qt/stock/get`） | **高频 `EOF`** | 仅有本地旧值缓存 `base_<symbol>.json`，新标的首次拉取基本面全 `null`；ETF 也会无谓触发一次 `push2` 请求 |
| **ETF 十大重仓** | `src/stock_copilot/market/dossier.py` | `ef.fund.get_invest_position()`（`fundmobapi.eastmoney.com`） | 0.08s 正常 | 独立移动端域名，未受 `push2` 影响；此前无冷缓存，`force_refresh` 重复拉取 |
| **官方公告 & 媒体新闻** | `src/stock_copilot/market/dossier.py` | `np-anotice-stock.eastmoney.com` / `search-api-web.eastmoney.com` | 0.07–0.08s 正常 | 独立域名稳定；此前无独立冷缓存 |
| **7×24 财经快讯** | `src/stock_copilot/market/alerts.py` | `ak.stock_news_global_cls()`（`cls.cn`） | 0.09s 正常 | 已有 60s 缓存；`akshare` 内部 `max_retries=10` 在源异常时偏慢 |
| **盘中脉冲：分钟线 / VWAP** | `src/stock_copilot/market/pulse.py` | 新浪 `quotes.sina.cn/.../getKLineData` | 正常（1.5s 超时） | 已有 60s 缓存 |
| **盘中脉冲：前 20 日高低点** | `src/stock_copilot/market/pulse.py` | 腾讯旧接口 `web.ifzq.gtimg.cn/.../fqkline/get` | 沪深正常，**北交所异常** | 北交所 `920xxx` 仅返回 1 条 bar；ETF 当日 bar 价格被截断至 2 位小数 |
| **盘中脉冲：两市成交额 / 市场广度** | `src/stock_copilot/market/pulse.py` | 腾讯 `web.ifzq.gtimg.cn/.../day/query` / `legulegu.com` | 0.11–0.14s 正常 | `legulegu` 依赖 HTML 表格解析，页面改版存在脆性 |
| **盘中脉冲：盘中资金流 / 所属板块** | `src/stock_copilot/market/pulse.py` | `push2.eastmoney.com/.../fflow/kline/get` 与 `slist/get` | `slist` 正常，**`fflow` `EOF`** | 缺少冷却机制，频繁盯盘时每次均重复撞 `push2` |
| **交易日历** | `src/stock_copilot/market/session.py` | `akshare` 静态 `calendar.json` | 零网络依赖，正常 | 跨年需升级 `akshare` 包 |
| **增强搜索 / 持仓账本** | `web_search.py` / `tzzb_adapter.py` | 博查 & DeepSeek API / 同花顺投资账本 OAuth MCP | 正常 | 架构完备，非本次瓶颈 |

**审计核心发现**：
1. 故障高度集中在东财 `push2.eastmoney.com` 与 `push2his.eastmoney.com` 两个实时行情域名；东财其他业务域名（`emweb.securities.eastmoney.com`、`datacenter-web.eastmoney.com`、`np-anotice-stock.eastmoney.com`、`fundmobapi.eastmoney.com`、`search-api-web.eastmoney.com`）与腾讯、新浪、财联社均表现稳定（40–150ms）。
2. 可直接替代/兜底的免费接口经实测可用：
   - **日线**：腾讯 `https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get`（0.08–0.13s，覆盖沪深主板/创业板/科创板/北交所 `920xxx`/ETF 3 位小数/指数/港股，含换手率与万元成交额，空 `end_date` 包含当日 bar，单次最多 641 条且支持向前翻页）。
   - **日度资金流**：新浪 `https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_qsfx_lscjfb`（0.14s，同时支持个股与 ETF，含超大单/大单/中单/小单净额）。
   - **个股基本面**：东财 F10 `emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/ZYZBAjaxNew`（0.09s，含 ROE/毛利率/净利率/净利润）+ `CompanySurvey/PageAjax`（0.04s，含所属行业）。

---

## 3. 同类产品做法与收费接口评估

### 同类开源项目参考（`daily_stock_analysis`、`TradingAgents-CN` 等）
- **多源优先级链 + 短熔断**：主源连续失败后短时熔断，避免每个标的重复超时拖垮整条流水线。
- **按温度分层缓存 + 本地历史日线缓存**：区分秒级实时报价、收盘后不变的日线/资金流、以及季度级基本面/持仓。
- **免费零门槛默认 + 可选 Token 升级位**：未配 Token 零成本可用；配置 `TUSHARE_TOKEN` 后自动提权。

### 是否建议购买收费接口（当前结论：暂不升级）
- **个人 / 少量账户盘后复盘 + 轻度盘中盯盘（当前阶段）**：**不建议付费**。完成免费多源降级 + 短熔断 + 分层缓存即可满足 95%+ 需求，延迟在 0.4–0.9s。
- **可选付费源**。按实际需要分别核对 Tushare Pro 各接口权限。[基金日线](https://tushare.pro/document/2?doc_id=127)与[基金复权因子](https://tushare.pro/document/2?doc_id=199)的门槛不同，单有因子权限无法保证 ETF 复权日线可用。
- **商业级实时 API（如 TickFlow）**：仅在升级为多用户高并发服务器版、共享出口 IP 面临免费源封禁或需要毫秒级 WebSocket 推送时才值得投入。
- **重型终端 API（Wind / Choice / iFinD）** 或 **Windows 客户端依赖型（QMT/MiniQMT）**：与本仓库轻量化跨平台定位不匹配，不建议。

---

## 4. 本次已落地进展（P0 + P1 + `TUSHARE_TOKEN`）

### 新增与变更文件
- 新增 [src/stock_copilot/market/sources.py](../../../src/stock_copilot/market/sources.py)：
  - 线程安全熔断器（`is_cooling` / `record_success` / `record_failure` / `trip` / `reset_breakers`，默认连续 2 次失败冷却 180s）。
  - 审查后改为按 `secid` 直连东财，行情请求单独设超时。已移除 `efinance` 及其全局补丁，项目直接声明 `requests` 并更新锁文件。
  - `tushare_token()` / `tushare_enabled()` / `tushare_query()`：纯 `requests.post` 接入 `https://api.tushare.pro`（无新增 SDK 依赖），支持按需从 `.env` 热加载 `TUSHARE_TOKEN`。
- 修改 [src/stock_copilot/market/risk.py](../../../src/stock_copilot/market/risk.py)：
  - `daily_history()` 路由：`Tushare Pro`（配置 `TUSHARE_TOKEN` 时优先，覆盖 `daily`/`fund_daily`/`index_daily` + `adj_factor`/`fund_adj`）→ 东财 `push2his`（受熔断保护）→ 腾讯 `newfqkline`（校验 `qt[0]`/`qt[2]`、支持 `qfq`/`hfq`/不复权、超 640 交易日向前翻页）。
  - 盘后日线缓存 `market_cache/daily/<symbol>_adj<n>.json`：在请求发起前锁定 `session_at`（防止 14:59 在途未收盘价误写为收盘缓存），`dossier`/`risk`/`review` 共享复用。
- 修改 [src/stock_copilot/market/dossier.py](../../../src/stock_copilot/market/dossier.py)：
  - 日度资金流：`Tushare moneyflow`（配置 Token 且为个股时）→ 东财 `push2his` → 新浪 `MoneyFlow`（覆盖个股与 ETF，标明 `source`）。
  - 尾盘 30m：复用 `eastmoney_push2his` 冷却，熔断期内直接走 `sina_1m`。
  - 个股基本面：`Tushare stock_basic + fina_indicator + income`（配置 Token 时）→ 东财 `push2` → 东财 F10（`emweb.securities.eastmoney.com`）→ `base_<symbol>.json` 历史兜底；ETF 跳过冗余 `push2` 调用。
  - 冷热分层缓存：盘中整包缓存上限 15s（盘后 1800s）；盘后 `warm_flow_*.json` 当日复用；完整基本面/ETF 十大重仓 `cold_fund_*.json` 24h 缓存（`force_refresh` 时 6h 内复用且始终叠加实时估值/IOPV）；公告与新闻 `cold_news_*.json` 30m 缓存。
- 修改 [src/stock_copilot/market/pulse.py](../../../src/stock_copilot/market/pulse.py)：
  - `prior_levels` 切到腾讯 `newfqkline`，修复北交所与 ETF 小数精度问题。
  - 东财盘中资金流加入独立冷却 `eastmoney_push2_flow`。
- 修改 [.env.example](../../../.env.example)、[README.md](../../../README.md)、[docs/dev/README.md](../README.md)，新增规格 [docs/dev/specs/2026-12-28-market-data-resilience.md](../specs/2026-12-28-market-data-resilience.md)。
- 测试与隔离：[tests/conftest.py](../../../tests/conftest.py)（隔离 `TUSHARE_TOKEN` 并重置熔断器）、[tests/test_risk_review.py](../../../tests/test_risk_review.py)、[tests/test_market_quality.py](../../../tests/test_market_quality.py)、[tests/test_pulse.py](../../../tests/test_pulse.py)。

---

## 5. 验证记录与遗留待查项

### 初版验证记录（修复前）
- **单元测试**：`uv run --locked pytest -q -k "not test_oauth_loopback_and_registration"` → **283 passed, 1 deselected**（5.02s）。
- **临时工作区实盘联调（未配置 `TUSHARE_TOKEN`）**：
  - `600519.SH`（首次 1.56s / 强刷 0.46s）、`510300.SH`（0.40s）、`920001.BJ`（0.75s）四维数据均完整，日线走腾讯、资金流走新浪、个股基本面走东财 F10。
  - `prior_levels("920001.BJ", "2026-12-28")` 返回 `{'high': 11.5, 'low': 8.67}`。
  - 东财 `push2his`/`push2` 自动触发冷却，后续 `price_panel`（4 标的 × 61 日）命中日线缓存耗时 **0.013s**，零缺失。

### 审查修复与复验

- 日线响应和因子先验证券身份，再验日期、价格及因子有效性。错配经 [risk.py](../../../src/stock_copilot/market/risk.py) 和 [review.py](../../../src/stock_copilot/review.py) 传回调用方。腾讯复权请求缺少对应序列时仅指数可用原始日线。跳过无效价格时保留交易日缺口。
- 使用请求起始阶段和真实末日校验盘后数据。日线、尾盘及资金流迟到时继续尝试备源。跨交易阶段、过期报价、基本面核心字段缺失、新闻部分失败均不写整包。分层缓存使用工作区内文件锁及原子替换，较早发起的慢响应不能覆盖更新结果。
- 归母净利润统一取 `income.n_income_attr_p` 或 `PARENTNETPROFIT`，按同报告期匹配并转换为亿元。公告与媒体新闻独立重试。CLI 和 MCP 刷新说明已同步。
- [数据源测试](../../../tests/test_market_sources.py) 覆盖热加载、权限与认证错误隔离、在途响应、异常返回和熔断恢复。[行情测试](../../../tests/test_market_quality.py) 与 [风险复盘测试](../../../tests/test_risk_review.py) 覆盖收盘边界、缓存有效期、并发覆盖和两名 HTTP 用户隔离。
- 在临时工作区用合成数据对比本地 CLI、远程 CLI、stdio MCP 和 HTTP MCP。`dossier`、`risk`、`review`、`pulse` 的结构化结果一致。
- 本机独立虚拟环境执行 `uv sync --locked --offline` 和 `uv run --locked pytest -q`，**323 项全部通过**，包含 `test_oauth_loopback_and_registration`。该用例单独复跑也通过。
- 真实付费令牌的账户权限与线上报文仍未实测。东财 `push2` 和 `push2his` 的可用性仍取决于上游。市场广度备源、跨年交易日历自动更新、F10 缺少 `board_code` 的展示优化仍列为后续项。
