# Stock-Copilot：多券商盘后持仓诊断与持续投顾 Agent 系统设计方案

> 盘中策略监控参见[面向 Agent 的多阶段盯盘工具设计](superpowers/specs/2026-12-21-watch-plan-design.md)。该方案拟通过通用 CLI、MCP 和事件回调提供盯盘能力，调度、模型复核和用户通知由外部宿主负责。

> 本文包括后续研发设想。当前实现支持本机个人工作区和服务器 API Key 工作区，共用同花顺官方 MCP、SQLite 和 Markdown 记忆的实现。多智能体编排、消息推送和向量库属于规划。运行步骤见 [README](../README.md) 和[多用户部署说明](multi-user.md)。

---

## 一、 现成开源项目与行业参考案例调研

以下是可供设计参考的开源项目。实际依赖见 [pyproject.toml](../pyproject.toml)。

### 1.1 AI 股票复盘与多智能体投研项目

| 项目名称 | GitHub 仓库 | 核心能力与亮点 | 本方案可复用/借鉴点 |
| :--- | :--- | :--- | :--- |
| **daily_stock_analysis** | `ZhuLinsen/daily_stock_analysis` | 高星 A/港/美股盘后智能复盘系统。集成 `AkShare`/`Tushare`/`efinance`，聚合日线走势、筹码与实时新闻，输出结构化决策看板，支持飞书/企微/Telegram/邮件推送。 | **盘后定时流水线、多源行情降级策略、推送通知模板**。局限是偏单次静态复盘，缺少实盘券商自动同步与长周期对话记忆。 |
| **TradingAgents-CN** | `hsliuping/TradingAgents-CN` (源自 `TauricResearch/TradingAgents`) | 模拟机构投研团队的多智能体（LangGraph）框架，深度适配 A 股（对接 AkShare、Tushare、通达信 `pytdx`）。内置技术面、基本面、舆情分析师 + **多空辩论（Bull/Bear Debate）** + 风控审批机制。 | **多视角分工与多空辩论机制**，有效避免单一 LLM 顺从用户持仓偏见（“死多头幻觉”）。 |
| **FinRobot** | `AI4Finance-Foundation/FinRobot` | AI4Finance 基金会出品的金融 Agent 平台，采用 **Financial Chain-of-Thought (CoT)**，擅长财报拆解、估值建模与深度基本面研报生成。 | **公司基本面与财报分析 Prompt 链设计**。 |
| **OpenBB Platform** | `OpenBB-finance/openbb` & `workspace` | 统一金融数据网关 + Copilot 工作台架构，强调将标准化确定性数据卡片注入 Agent 上下文。 | **“确定性指标计算与 LLM 解读分离”的插件化架构**。 |
| **ValueCell** | `ValueCell-ai/valuecell` | 隐私优先的本地化多智能体金融终端，支持 macOS/Windows 本地存储敏感凭证与多 Agent 路由。 | **本地隐私存储与桌面/Web 交互工作台形态**。 |

### 1.2 股票账户数据源

统一使用[同花顺投资账本官方 MCP](https://tzzb.10jqka.com.cn/mcp)。Stock-Copilot 作为上游的只读客户端，同时向用户提供 CLI 和 MCP 服务。每个工作区独立向同花顺授权，不需要部署浏览器。

## 二、 系统总体架构设计

下图展示当前数据入口和规划中的投研功能。

```mermaid
flowchart TB
    subgraph Brokers["1. 投资账本与工作区"]
        Local["个人 CLI 或 stdio MCP"] --> Personal["本机 personal 目录"]
        Client["服务器 CLI 或 HTTP MCP"] --> Auth["API Key 校验"]
        Auth --> User["users 下的独立工作区"]
        Personal --> AdapterA["同花顺 MCP 只读适配器"]
        User --> AdapterA
        AdapterA <-->|"工作区 OAuth"| TZZB["同花顺投资账本"]
    end

    subgraph Market["2. 多维行情与投研数据层 (Market & Fundamental Engine)"]
        M1["走势与技术面<br/>AkShare / Tushare / xtdata<br/>(日/周/分时K线, MA/MACD/RSI/ATR)"]
        M2["买卖盘与资金博弈<br/>pytdx / xtdata L1-L2 / 东财接口<br/>(尾盘五档盘口, 内外盘, 主力大单, 龙虎榜, 两融)"]
        M3["消息面与催化剂<br/>巨潮官方公告 + 财联社电报 + 个股研报"]
        M4["公司基本面<br/>财报核心指标 + 行业对比 + PE/PB历史分位"]
    end

    subgraph Storage["3. 每个工作区独立的账本与记忆库"]
        DB[("SQLite / PostgreSQL<br/>多账户持仓快照、交易流水、盈亏台账")]
        Mem1["长期画像记忆<br/>风险偏好 / 多账户定位 / 交易纪律"]
        Mem2["个股逻辑卡片 (ThesisCard)<br/>买入逻辑 / 目标止损位 / 历史建议执行追踪"]
        Mem3["对话与决策向量库 (pgvector / LanceDB)<br/>按股票代码+时间检索历史沟通上下文"]
    end

    subgraph Agents["4. 多智能体投研与投顾引擎 (LangGraph Orchestrator)"]
        Quant["Python 确定性计算引擎<br/>(零幻觉计算盈亏、仓位暴露、技术信号)"]
        A1["技术与盘口分析师"]
        A2["基本面与消息分析师"]
        Debate["多空辩论室 (Bull vs Bear)<br/>破除持仓禀赋效应"]
        PM["组合风控官<br/>(多账户汇总仓位、行业集中度、T+1可卖约束)"]
        Copilot["首席投顾 Copilot Agent<br/>(融合用户沟通历史，输出建议 & 持续对话)"]
    end

    subgraph UI["5. 交互与触达层 (Touchpoints)"]
        Push["每日 15:35 盘后报告主动推送<br/>(飞书 / 企业微信 / Telegram)"]
        Chat["沉浸式对话与看板<br/>(IM 直接追问 / 本地 Web 工作台)"]
    end

    AdapterA --> DB
    DB --> Quant
    M1 & M2 & M3 & M4 --> Quant
    Quant --> A1 & A2
    A1 & A2 --> Debate --> PM --> Copilot
    Mem1 & Mem2 & Mem3 <--> Copilot
    DB <--> Copilot
    Copilot --> Push
    Copilot <--> Chat
```

---

## 三、 核心模块详细设计

### 3.1 官方 MCP 持仓同步

| 工具 | 处理方式 |
|---|---|
| `promptAccountSelection` | 区分普通、融资融券和手工股票账本。按账户类型和 ID 去重，保留显示名和最后同步时间。场外基金账本不在范围内。 |
| `queryStockPosition` | 使用对应分组的账户参数读取资产、可用资金、股票与场内 ETF 持仓，排除零份额仓位后统计持仓盈亏。 |
| `queryDayProfitSummary` | 依据表头按代码匹配单日盈亏。无数据时保留空值。 |
| `queryPnlSummary` | 读取当日账户盈亏和收益率。 |
| `queryMoneyHistory` | 分页读取当日资金流水，只汇总可识别的买卖记录。记录数按流水行计算，不能推断逐笔成交时间。 |

每次同步以北京时间确定日期。所有账户完成采集和校验后，在单个 SQLite 事务中替换当日批次。工具失败、账户列表为空或校验失败时保留既有快照。历史查询只读取真实保存过的日期。

账本显示名可能无法确定券商，不能根据返回顺序推断券商归属。持仓更新与券商交割单同步的时间可能不同，请结合 `last_broker_sync_at` 核实。当日有交易但未显示时，请先在同花顺投资账本中同步。

### 3.2 模块二：多维市场数据采集与确定性特征工程

**设计铁律：绝不让大模型做算术。** 所有原始行情先由 Python 计算出确定性数值与状态标签，组装为高密度 JSON 卡片后再交给 Agent。

| 维度 | 数据源选型（主 / 备） | Python 预计算核心特征（注入 Agent 上下文） |
| :--- | :--- | :--- |
| **1. 近期走势 (Price & Technicals)** | `xtdata` / `AkShare` / `Tushare Pro` | 近 5/20/60 日涨跌幅、相对沪深300及所属申万行业超额收益（判断是个股走弱还是板块普跌）；均线排列状态（MA5/10/20/60 多空头）、MACD 背离信号、RSI(14) 超买超卖、ATR(14) 真实波幅（用于动态测算止损位）、近 60 日筹码密集支撑/压力区。 |
| **2. 买卖盘与资金面 (Order Book & Flow)** | `xtdata` (L1/L2 Tick) / `pytdx` (通达信免费直连) / 东财资金流接口 | **盘口微观结构**：14:30–15:00 尾盘抢筹/跳水幅度、收盘五档买卖挂单委比及压单/托单异常、全天内外盘主动买卖比；<br>**主力资金博弈**：超大单/大单净流入额及占成交额比、近 5 日主力资金连续流向、融资净买入变化、是否登上当日**龙虎榜**（机构/北向/知名游资席位净买卖）。 |
| **3. 消息面与催化 (News & Catalysts)** | 巨潮资讯网公告接口 + 财联社电报 + 东方财富个股资讯 + Tavily/Web 搜索 | **分级过滤机制**：<br>- **S级（硬公告）**：财报/业绩预告、股东增减持、回购、立案/监管函、限售股近 30 日解禁预警；<br>- **A级（行业/政策）**：产业链上下游涨价、部委政策催化、最新券商研报评级变动；<br>- **B级（市场传闻）**：股吧/快讯热度异动（明确标注为未证实情绪面信息）。 |
| **4. 公司基本面 (Fundamentals)** | `Tushare Pro` / `AkShare` (按季缓存于 DuckDB/SQLite) | 最新财报营收与扣非归母净利同比/环比增速、毛利率与 ROE 变化趋势、经营现金流净额/净利润比值（排雷指标）、当前 PE-TTM / PB / 股息率及其所处**近 5 年历史分位数**与同行排名。 |

---

### 3.3 模块三：多智能体（Multi-Agent）盘后研判工作流

针对**“已有持仓股票”**的评判与空仓选股完全不同——必须结合用户的**成本安全垫、仓位轻重、今日是否刚做过交易、以及当初买入逻辑是否依然成立**。

采用 **LangGraph** 构建有状态编排流水线（每日 15:30 定时触发）：

```mermaid
sequenceDiagram
    participant Cron as 定时调度器 (15:30)
    participant Sync as 持仓台账与行情引擎
    participant Parallel as 并行专项分析 Agent
    participant Debate as 多空辩论节点 (Bull/Bear)
    participant Risk as 多账户组合风控官
    participant Advisor as 首席投顾 Copilot (含记忆)
    participant User as 用户 (飞书/企微/Web)

    Cron->>Sync: 1. 拉取当前工作区各账户持仓与今日成交，核对盈亏
    Sync->>Sync: 2. 拉取每只持仓股的走势、盘口资金、公告新闻、基本面特征
    Sync->>Parallel: 3. 按持仓股并发分发结构化数据包 (StockContextPacket)
    par 专项客观分析
        Parallel->>Parallel: 技术与买卖盘分析师：评估趋势强弱、尾盘承接与关键支撑阻力位
        Parallel->>Parallel: 消息与基本面分析师：核查公告排雷、催化持续性与估值性价比
    end
    Parallel->>Debate: 4. 汇总客观事实，结合【个股历史逻辑卡片 ThesisCard】
    Debate->>Debate: 多头研究员(继续持有/加仓理由) vs 空头研究员(减仓/止损风险警告)
    Debate->>Risk: 5. 提交各股多空评判结论
    Risk->>Risk: 6. 全局校验：多账户总仓位、单票/单行业集中度(>25%预警)、成本垫厚度
    Risk->>Advisor: 7. 注入【用户沟通历史记忆】与【今日交易行为点评】
    Advisor->>User: 8. 推送《多账户盘后复盘与次日操作预案》并开启交互会话
```

#### 单股投资建议的标准结构化输出规范
为避免 AI 输出模棱两可的“建议谨慎观望、逢低关注”废话文学，强制约束首席投顾对每只持仓股输出五要素：
1. **今日表现与归因**：一句话说清今日涨跌核心驱动（板块贝塔带动 / 个股公告催化 / 尾盘主力资金抢筹或出货）及今日交易点评（若今日有买卖，评价买点/卖点质量）。
2. **多维信号仪表盘**：走势面 `[强/中/弱]` ｜ 买卖盘与资金 `[净流入/分歧/出逃]` ｜ 消息与基本面 `[利好强化/中性/逻辑受损]`。
3. **核心逻辑校验**：对照用户当初买入逻辑（从记忆库读取），判断逻辑是 **增强 / 维持 / 弱化 / 证伪**。
4. **明确操作评级**：`坚定持有` / `逢高分批止盈` / `回踩支撑加仓` / `反弹减仓控险` / `破位严格止损`。
5. **次日条件触发预案（Actionable Levels）**。记录经用户确认的观察条件和失效条件，标注数据来源与时间。

---

### 3.4 模块四：三层记忆架构与持续对话投顾能力（核心差异化设计）

为了让 Agent 真正具备**“私人老投顾”的连续陪伴感**（记住用户每一笔操作背后的想法、情绪与承诺），设计三层协同记忆机制：

#### 第一层：用户画像与多账户策略记忆（`UserProfileMemory` - 全局常驻）
以结构化 JSON/YAML 存储并在对话中增量演进：
- **整体风格**：风险承受度（如最大可容忍单票回撤 -8%）、看盘频率（上班族盘中少看盘 vs 全职盯盘）。
- **多券商账户定位区分**：
  - 示例账户 A 用于记录长期配置。
  - 示例账户 B 用于记录短期观察计划。

#### 第二层：个股投资逻辑与跟踪卡片（`StockThesisCard` - 持仓状态记忆）
只要某只股票在任一券商有持仓（或刚清仓 7 天内），系统为其维护一张实时更新的活卡片：
```json
{
  "symbol": "600XXX.SH",
  "name": "示例股份",
  "accounts": ["示例账户 A", "示例账户 B"],
  "entry_thesis": "看好Q3海外订单放量+行业涨价周期，计划拿中线波段",
  "user_mental_anchors": {
    "target_price": 32.0,
    "hard_stop_loss": 23.5,
    "planned_holding_horizon": "1-3个月"
  },
  "recent_agreements": [
    {
      "date": "2026-12-15",
      "user_intent": "跟踪示例标的下一次公告",
      "ai_advice": "公告发布后重新核实持有逻辑",
      "actual_execution_check": "等待下一次复盘核实"
    }
  ]
}
```
> **价值点**：每天盘后 Agent 对照 `recent_agreements` 与 `今日实际成交记录`，不仅能看盘，还能帮用户做**交易纪律监督与心理按摩**（例如提醒用户避免“原本说好短线破位止损，被套后被动装死变长线”）。

#### 第三层：对话历史与情景检索记忆（`EpisodicMemory` - 混合 RAG）
- **近期对话滑窗**：保留最近 10～15 轮原始对话上下文；
- **历史沟通语义归档**：每次与用户对话结束后，后台异步触发轻量总结任务（Memory Extractor），提取关键观点、顾虑与决策，打上 `symbol`（关联股票）、`account`、`date`、`topic` 元数据标签存入向量库（`LanceDB` 或 `PostgreSQL + pgvector`）。
- **盘中/盘后按需对话工具集（Tool-Calling）**：当用户随时发消息提问时，Copilot Agent 可自主调用工具：
  - `get_latest_portfolio(account="all")`：查询多账户最新持仓、成本与盈亏；
  - `get_stock_realtime_quote_and_orderbook(symbol)`：实时拉取最新五档买卖盘、分时资金流；
  - `search_stock_news_and_filings(symbol, days=7)`：实时检索最新公告与快讯；
  - `recall_conversation_history(symbol, query)`：检索过往与用户关于该股票的讨论记录；
  - `update_stock_thesis_card(symbol, patch)`：将对话中达成的新止盈止损计划写回记忆卡片。

---

## 四、 核心数据库表结构设计（精简版）

使用本地 `SQLite`（单机零运维，配合 `LanceDB` 存向量）或 `PostgreSQL + pgvector`（容器化部署）：

1. **`accounts`（券商账户表）**。`account_key`, `account_type`, `display_name`, `broker_tag`, `updated_at`
2. **`daily_account_snapshots`（账户每日资产快照）**：`date`, `account_id`, `total_asset`, `market_value`, `cash_available`, `daily_pnl`, `daily_pnl_pct`, `cumulative_pnl`
3. **`daily_position_snapshots`（每日持仓明细快照）**：`date`, `account_id`, `symbol`, `name`, `total_shares`, `sellable_shares`, `cost_price`, `close_price`, `market_value`, `position_weight`, `daily_pnl`, `daily_pnl_pct`, `cumulative_pnl`, `cumulative_pnl_pct`
4. **`trade_records`（当日及历史成交流水）**：`trade_id`, `date`, `trade_time`, `account_id`, `symbol`, `direction` (`BUY`/`SELL`), `price`, `shares`, `amount`, `fee`, `source` (`tzzb_mcp`)
5. **`stock_thesis_cards`（个股投资逻辑与计划卡）**：`symbol`, `status` (`active`/`closed`), `entry_thesis`, `target_price`, `stop_loss_price`, `agreements_json`, `updated_at`
6. **`daily_ai_reviews`（每日盘后 AI 评判归档）**：`date`, `symbol`, `tech_score`, `flow_score`, `fundamental_score`, `bull_points`, `bear_points`, `action_rating`, `full_markdown_report`
7. **`chat_messages` & `memory_chunks`（对话记录与向量记忆表）**：`session_id`, `role`, `content`, `related_symbols`, `embedding`, `created_at`

---

## 五、 推荐技术栈与部署方案

以下选型供后续版本评估。

- **后端与 Agent 核心**：**Python 3.12** + **FastAPI** + **LangGraph**（多智能体编排与持久化 Checkpointer）
- **大模型选型建议**：
  - **主力推理与首席投顾**：Claude 4.6 Sonnet/Opus、Gemini 3.1 Pro 或 DeepSeek-R1/V3（金融逻辑严密、指令遵循强）；
  - **多模态截图识别（若用方案 B）**：Gemini Pro/Flash 或 Qwen2.5-VL；
  - **高频记忆提取与新闻摘要**：轻量 Flash 级模型（大幅降低每日 Token 成本，按持仓 10 只股票测算，每日盘后全套深度分析成本仅约 ¥0.3～¥1.5）。
- **行情与金融数据**：`AkShare`（免费主力：行情、资金流、龙虎榜、公告） + `pytdx`（直连券商行情服务器获取高速分笔与五档买卖盘） + `Tushare Pro`（可选，高稳定性财报与估值分位数据，年费低廉）。
- **存储引擎**：`SQLite`（事务台账） + `DuckDB`（本地高速历史行情/财报缓存） + `LanceDB`（嵌入式无服务向量数据库，无需额外部署重型向量库）。
- **交互入口**：
  - **主力日常入口**：**飞书机器人（推荐，支持富文本互动卡片+长连接免公网 IP）** 或 **Telegram Bot / 企业微信应用**；
  - **本地可视化工作台**：**Next.js + TailwindCSS + TradingView Lightweight Charts**（展示多账户收益曲线、K 线买卖点标记、记忆卡片编辑与 AI 侧边栏对话）。

---

## 六、 分阶段落地路线图（MVP -> 完整体）

| 阶段 | 周期建议 | 交付目标与核心内容 |
| :--- | :--- | :--- |
| **Phase 1：投资账本接入与盘后自动复盘 MVP** | 第 1 周 | 1. 通过同花顺官方 MCP 拉取当前工作区的持仓、盈亏与买卖流水，保存到独立 SQLite 台账；<br>2. 接入 `AkShare` + `pytdx` 获取持仓股走势、尾盘五档买卖盘、主力资金流、公告新闻与基础估值；<br>3. 实现单股+多账户盘后诊断报告生成与飞书/Telegram 自动推送。 |
| **Phase 2：三层记忆与持续投顾 Agent** | 第 2 周 | 1. 接入 `LangGraph` 多空辩论工作流与 `StockThesisCard` 个股逻辑卡片；<br>2. 打通聊天机器人双向对话（Tool-Calling 实时查账本/盘口/公告 + `LanceDB` 历史沟通检索 + 对话后自动更新次日操作计划与止损锚点）；<br>3. 增加“昨日建议 vs 今日实际交易”自动复盘对比模块。 |
| **Phase 3：本地 Web 投顾工作台与体验打磨** | 第 3 周 | 1. 上线本地 Web 投顾工作台（多账户净值曲线、K 线历史买卖点可视化标注、记忆卡片管理界面、投资账本 OAuth 授权状态监控与重新授权）；<br>2. 评估其他只读数据源。 |

---

## 七、 合规与安全设计红线

1. **读写权限物理隔离**：系统仅获取券商账户的**只读查询权限**（持仓、资金、成交明细），**不接入任何自动委托下单接口**，所有投资建议由用户人工确认后在官方 App 自行决策执行。
2. **工作区隔离**。账本和 OAuth 凭证由服务主机按工作区存储，使用文件权限限制访问。数据库和凭证文件均未做应用层加密。部署方须保护磁盘和备份。
3. **事实防幻觉护栏**：所有价格、涨跌幅、盈亏金额、估值指标均由 Python 代码计算并加注数据时间戳；若当日某数据源（如某公告接口）抓取失败，明确标记 `数据缺失` 而严禁大模型凭记忆编造财务数字。
