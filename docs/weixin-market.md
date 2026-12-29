# 微信股票助理

已添加的好友和本人使用相同的投资工具，各自的账本、记忆和盯盘计划分开保存。在原微信私聊里直接提问即可。

## 没有投资账本也可以问

- “大盘怎么样？列出主要指数和数据时间。”
- “对比 510300 和 510500 的走势，最近有哪些相关快讯？”
- “我还没装投资账本，先看看这只 ETF 的风险。”

公开行情、公告和快讯不要求开通账本。全市场条件选股仍需要候选代码或相应数据源。行情可能延迟或缺失，留意来源和更新时间。联网检索和网页全文依赖已配置的服务。

保存投资偏好、讨论记录或管理盯盘计划，可以只连接自己的 Stock-Copilot 工作区。按单独收到的说明确认后即可使用，无需先接入同花顺。**计划已保存不代表有人在持续盯盘。** 需另行确认外部调度和通知渠道已启用。

## 自动盯盘

安装支持此功能的宿主后，在已连接的原私聊要求“开启自动盯盘”，核对当前计划、将来启用的计划、资料范围和期限。单独回复“确认”或“取消”。只需行情时无需接入账本。委托最晚到本次工作区授权截止时刻，最长 7 天。倒计时以核对卡为准，不自动续期。要求“关闭自动盯盘”并确认即可停止整个工作区的后台任务。到期、断开或关闭后重新开启需重新确认，保留历史，不补发停用期间旧信号。

问“现在在盯吗”应分别核对计划、委托、宿主、最近实际扫描、行情时间及通知和复核能力。尚未部署配套服务时无法后台运行。宿主只将专用委托和原私聊路由存入 `investorFile` 旁的私有 `.watch` 目录，不复制私聊 OAuth 令牌。撤回前先关闭委托，切勿用备份覆盖撤销记录。

## 接入自己的账本

首次询问个人仓位时，助理会先询问是否接入。可以直接答应，也可以说“暂时不用”或“我还没有投资账本”。拒绝后助理会记住你的选择，之后缺少持仓时说明能分析到哪一步。以后按自己的说法申请接入即可。操作见[手机授权与账户核对](mobile-ledger.md#微信用户怎么操作)。

- “我的总资产、可用资金和持仓市值是多少？券商什么时候更新的？”现金按同花顺可用资金口径，缺失不当作零。
- “结合这周的流水和上次的计划帮我复盘。”授权后相关数据会交给模型处理。券商只读，助理不能代你下单。
- 账户减少或替换时，先核对单独送达的差异，确定无误才确认。怀疑漏报时取消，保留原快照。
- 需要断开时直接告诉助理，确认后停止访问，保留已存账本和记忆。同花顺侧的授权由本人在官方入口管理。

## 管理员启用

1. 备份网关、投资服务和助手工作区配置。按[好友通道配置](dev/2026-12-22-weixin-contacts.md)核对微信配对及逐请求人 OAuth。网关只监听回环，`session.dmScope=per-account-channel-peer`，使用账户级路由。需手机授权时另配[回调服务](mobile-ledger.md#由本机部署者启用)。
2. 在仓库执行 `uv run --locked python integrations/openclaw/build_workspace.py /absolute/path/to/new-plugin`。完整保留输出目录，加载其中的 `weixin-admin/index.mjs`。启用 `stock-weixin-admin`，配置原有 `bridgeFile`、`investorFile` 和 `workspace: true`。移除原独立行情插件、`personal` 及旧版分项授权开关。
3. 只给股票助手的 `tools.alsoAllow` 加入 `weixin-admin/workspace-tools.json` 里的全部工具名和 `skills_read`。移除旧 `stock_market`、`stock_context`。保持其他助手的权限和全局限制。工具随注册表生成，每次更新时一起核对。
4. 按下方步骤安装技能。验证完整候选配置后再切换。需要重载时执行 `openclaw gateway restart --safe`，复查已应用配置、微信通道及工具目录。撤回版本时只恢复代码和配置，不覆盖账本、凭证、记忆和授权数据库。

## 微信股票助手的提示词

[工作区提示词](../integrations/openclaw/weixin-assistant/)只负责让股票助手加载[仓库技能](../.agents/skills/stock-copilot/SKILL.md)。工具目录、调用示例和接入对话统一维护在技能中。实际可调用的工具由当前会话与服务授权决定。

1. 核实 `agents.entries.stock-copilot.workspace` 是专用工作区，备份配置和现有文件。保留微信绑定、私聊历史和 `USER.md` 中的用户偏好。若旧配置要求用户复述固定口令，移除这条过时指引。
2. 将 `instructions.md` 安装为工作区 `AGENTS.md`，更新 `SOUL.md` 和 `IDENTITY.md`。将仓库 `.agents/skills/stock-copilot/` 下的 `SKILL.md` 和整个 `references/` 一起安装到工作区 `skills/stock-copilot/`。更新、回退均以同一版本的完整目录为单位，核对当前加载路径，避免误用全局同名副本。
3. 合并 `agent.patch.json`，仅给股票助手选择 `stock-copilot` 技能，在其 `tools.alsoAllow` 保留通用工具并追加 `skills_read`。全局禁用优先于单个助手的允许列表。若 `group:openclaw` 包含 `skills_read`，按安装版本核对组成员，仅为技能读取移除冲突，保留其余禁用项。升级时复查，不要为读技能授予通用文件读取或终端权限。
4. 用 `openclaw config validate --json` 和 `openclaw skills list --agent stock-copilot --eligible --json` 核实配置及技能可见性。在隔离会话用 `skills_read({"name":"stock-copilot"})` 验证入口，再用 `skills_read({"name":"stock-copilot","relativePath":"references/analysis.md"})` 验证专题，依次检查 `watchlist.md` 和 `cli.md`。仅能读取入口时保留原部署，检查技能安装位置。真人验收覆盖首次询问、拒绝后不再追问及以后主动接入。单独送达的授权提示仍由本人确认。
