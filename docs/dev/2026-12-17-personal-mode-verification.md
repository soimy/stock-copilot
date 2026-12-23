# 2026-12-17 个人版 MCP / CLI 初步实测验证与缺口记录

> 说明：本文仅记录工程侧的功能可用性验证、接口行为观察与待改进缺口，不包含任何个人账户标识、真实持仓/资产金额、投资记忆或密钥凭证。

## 一、验证范围与环境

- **验证日期**：2026-12-17（A 股盘中时段 14:00–14:15）
- **验证模式**：个人版（`mode: personal`，`user_id: personal`，工作区 `.data/personal/`）
- **验证入口**：
  - 本地 stdio MCP（`stock-copilot`）
  - 本地 CLI（`.venv/bin/stock-copilot --personal ...`）
- **实测覆盖链路**：
  1. 工作区状态与身份核对（`copilot_status` / `status` / `auth whoami`）
  2. 同花顺投资账本 OAuth 只读授权（`broker connect`）与多账户持仓同步（`copilot_sync_portfolio` / `sync` / `brief`）
  3. 公开市场四维盘面与公告快讯拉取（`copilot_get_stock_dossiers` / `dossier`，以公开科创板个股作为验证样本）
  4. 进阶消息面联网搜索与研报正文抓取（Bocha + DeepSeek Search / Fetch：`copilot_web_search` / `search` / `copilot_fetch_url` / `fetch-url`）
  5. 持久化记忆只读检查（`memory_query` / `memory show`）

---

## 二、验证结果矩阵

| 能力模块 | MCP 工具 | CLI 命令（个人版） | 验证结果 | 备注 |
| :--- | :--- | :--- | :---: | :--- |
| 身份与工作区核对 | `copilot_status` | `--personal status` / `--personal auth whoami` | 通过 | 双端 `mode` / `user_id` 及同步诊断状态完全一致 |
| 同花顺 OAuth 只读授权 | — | `--personal broker connect` | 通过 | 本机浏览器回调完成授权，返回 `broker_credentials_saved: true` |
| 账本同步与持仓简报 | `copilot_sync_portfolio` / `copilot_get_daily_brief` | `--personal sync` / `--personal brief` | 通过 | 多账户快照、跨账户共持合并、勾稽 `INFO` 提示正常落库，MCP 与 CLI 输出一致 |
| 盘面走势与五档盘口 | `copilot_get_stock_dossiers` | `--personal dossier <symbol>` | 通过 | 日线技术指标、五档盘口、内外盘、量比、换手率可盘中实时刷新；CLI 可命中本地缓存 |
| 主力资金流 | 同上 | 同上 | 部分通过 | 盘中拉取到的是前一交易日（T-1）日度数据，非实时盘中资金流 |
| 尾盘 30 分钟异动 | 同上 | 同上 | 存在口径偏差 | 盘中未到 14:30 时仍以最近两根 15 分钟线填充 `change_1430_to_1500_pct` |
| 基本面估值 | 同上 | 同上 | 偶发缺失 | 多次连续刷新时，部分财务字段（行业、ROE、毛利率、净利率、净利润）偶发降级为 `-` / `null` |
| 官方公告与媒体快讯 | 同上（内置免费源） | 同上 | 通过 | 稳定获取上交所公告与东方财富/证券时报网快讯（媒体快讯以榜单汇总为主） |
| 联网搜索（Bocha） | `copilot_web_search(provider="bocha")` | `--personal search --provider bocha` | 可用但噪音大 | API 连通且双端共享 6h 本地缓存，但个股精准检索易出现实体漂移 |
| 联网搜索（DeepSeek） | `copilot_web_search(provider="deepseek")` | `--personal search --provider deepseek` | 通过 | 配置 `DEEPSEEK_API_KEY` 后精准命中个股三季报与卖方研报，相关性显著优于 Bocha |
| 研报/新闻正文抓取 | `copilot_fetch_url` | `--personal fetch-url` | 通过 | 依赖 `DEEPSEEK_API_KEY`，配置后可将新闻与研报网页转为完整 Markdown（含表格） |
| 持久化记忆读取 | `memory_query` | `--personal memory show` | 通过 | 双端一致指向个人工作区 `memory/` 目录（本次仅只读验证，未写入测试日志） |

---

## 三、发现的缺口与改进项

### P1 — 功能与数据准确性缺口

1. **缺少“历史多日交易流水”拉取与查询能力**
   - **现状与定位**：`src/stock_copilot/sync/tzzb_adapter.py` (`_trades`, L82-L94) 在同步时固定以 `startDate=day, endDate=day` 调用同花顺 `queryMoneyHistory`，且 `src/stock_copilot/context_builder.py` (L95-L104) 仅按单一快照日查询 `trade_records`。首次同步或非当日成交场景下，无法通过现有 CLI/MCP 回溯查看过往历史交易记录。
   - **建议**：基于同花顺 `queryMoneyHistory` 已支持的 `startDate`/`endDate` 参数，新增只读历史成交拉取/查询入口（例如 CLI `trades --start YYYY-MM-DD --end YYYY-MM-DD` 与对应 MCP 工具），并明确区分“已落库历史流水”与“当日实时流水”。

2. **盘中 `late_session_30m` 口径失真（时间切片未校验）**
   - **现状与定位**：`src/stock_copilot/market/dossier.py` (`_fetch_capital_flow_and_late_session`, L456-L482) 直接取当日 15 分钟 K 线的 `day_bars.tail(2)` 计算 `change_1430_to_1500_pct` 和 `volume_share_of_day_pct`。在 14:30 之前（如 14:06 盘中）调用时，实际计算的是午后盘中最近两根 15 分钟线，却仍以 `change_1430_to_1500_pct` 输出，容易误导盘中分析。
   - **建议**：校验 `day_bars` 时间戳是否覆盖 `14:30`–`15:00`；未到尾盘时段时显式返回状态标记（如 `status: "not_in_late_session"` 或 `null`），不要复用盘中 bar 伪装尾盘异动。

3. **个股基本面刷新偶发静默降级为 `null`**
   - **现状与定位**：`src/stock_copilot/market/dossier.py` (`_fetch_fundamentals_or_etf_profile`, L560-L566) 调用 `ef.stock.get_base_info(code)` 时使用静默 `except Exception: pass`。实测连续两次拉取同一标的（14:03 与 14:06），首次返回完整行业/ROE/毛利率/净利率/净利润，第二次刷新时上述字段全部变为 `"-"` 或 `null`，但整体返回中无任何 warning/error 提示。
   - **建议**：
     - 对 `get_base_info` 增加轻量重试或字段级缓存回退（刷新失败时保留最近一次有效基本面并标明时间戳）；
     - 降级时在返回结果中显式附带诊断告警，避免下游误判财务数据缺失。

4. **盘中主力资金流字段命名与实际数据日期（T-1）存在歧义**
   - **现状与定位**：`src/stock_copilot/market/dossier.py` (L427-L445) 使用 `ef.stock.get_history_bill(code)`，盘中最新一行日期为前一交易日（T-1），但返回字段名为 `today_main_net_inflow_wan`、`today_super_large_net_wan` 等。虽然同对象内包含 `date` 字段，但键名带 `today_` 仍容易造成误读。
   - **建议**：增加 `is_latest_trading_day` 或 `as_of_date` 显式提示，或在盘中同时对接当日实时资金流接口 / 在键名和说明中区分“最近已结算交易日”。

### P2 — 体验与配置缺口

5. **联网搜索默认路由与 Bocha 个股相关性漂移**
   - **现状与定位**：
     - `src/stock_copilot/market/dossier.py` (L538-L545) 在 `include_web_search=True` 时以 `provider="auto"`、`need_content=False` 调用搜索；
     - `src/stock_copilot/market/web_search.py` (L135-L146) 在 `auto` + `need_content=False` 下默认优先走 Bocha；
     - 实测 Bocha 对个股查询（如股票简称 + 代码）容易出现严重相关性漂移（命中形近非上市公司新闻、重复稿或无关个股），而 DeepSeek Search 的 `rerank_score` 与卖方研报/财报命中质量明显更高。
   - **建议**：当同时配置 Bocha 与 DeepSeek 时，针对个股研报/业绩类查询（尤其是 `dossier --web-search` 的个股分支）优先路由 DeepSeek，或对 Bocha 结果做股票名称/代码关键词二次过滤；同时可考虑在未配置 DeepSeek Key 时为 `fetch-url` 提供轻量静态网页抓取降级或更明确的配置提示。

6. **常驻 MCP 进程不支持 `.env` 热加载**
   - **现状与定位**：`src/stock_copilot/config.py` (L12-L30) 仅在模块首次导入时调用 `load_dotenv_file()`。向 `.env` 新增 `DEEPSEEK_API_KEY` 后，CLI 立即生效，但已启动的 MCP stdio 进程持续报 `未配置 DEEPSEEK_API_KEY`，必须重启 MCP 进程后才生效。
   - **建议**：在 `FinancialWebSearchService` 读取密钥未命中环境变量时，支持按需重新检查 `.env`（不覆盖已有非空环境变量），或在文档中明确说明修改 `.env` 后需重启 MCP 服务。

7. **受限沙箱环境下默认 CLI（未带 `--personal`）报错信息不够直观**
   - **现状与定位**：`src/stock_copilot/auth.py` (`credentials`, L214-L222) 在未传 `--personal` 时会 `lstat` `~/.config/stock-copilot/<scope>.json`；在限制访问宿主家目录的沙箱终端中会触发 `OSError` 并返回 `"无法检查 CLI 凭证，请核对文件权限"`，用户不易第一时间意识到应显式附加 `--personal`。
   - **建议**：保留严格防降级安全边界的前提下，在错误提示中补充说明：“若需使用本机个人工作区，请使用 `stock-copilot --personal ...`”。

---

## 四、后续建议排期

1. **优先修复数据口径类问题**：修复 `late_session_30m` 盘中时间窗口校验、`get_base_info` 失败回退与告警、以及 `main_capital_flow` 的 T-1 日期提示。
2. **补齐高频需求能力**：设计并实现基于同花顺 `queryMoneyHistory` 的历史区间交易流水只读查询（同步覆盖本地 CLI、远程 CLI、stdio MCP 与 HTTP MCP）。
3. **优化消息面检索质量**：调整 `dossier --web-search` 在双引擎并存时的默认路由策略，并为 Bocha 返回结果增加标的名称/代码相关性校验。
