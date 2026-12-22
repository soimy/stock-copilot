# 微信股票助理 · 公开行情

已添加股票助理的好友，等管理员启用公开行情后，在自己的微信私聊里直接提问即可。无需注册 Stock-Copilot 投资工作区，也无需授权同花顺。

- 「大盘怎么样？列出主要指数和数据时间。」
- 「帮我分析宁德时代最近的走势和公告。」有重名或代码不确定时，请补充六位证券代码。
- 「对比 510300 和 510500 的盘口和资金流。」
- 「最近有哪些新能源快讯？」

目前支持 A 股和场内 ETF。行情一次最多三只，详细研究一次一只。大盘含主要指数、涨跌家数和成交额。快讯在最近一批财联社电报中筛选，最多展示八条。新闻和公告可能缺失。请核对数据日期，休市、延迟和缺失数据不能当成实时行情。

**目前不能做全市场条件选股。** 例如，无法列出近 7 天有 3 次涨停的全部 A 股。大盘涨停家数没有逐只股票的涨停历史。给出候选代码后，可以查询各自走势和公告。

**公开行情不读取你的账户。** 它不能查询成本、持仓和交易流水，也不读写投资记忆。微信和模型仍会处理你的提问，请勿发送账户截图、密码或验证码。股票助理不代为交易。

## 本人已有账本的统一工具试点

管理员启用统一工具后，预先登记的本人可以直接在原私聊问自己的仓位或资产。尚未接入时，助理会主动问是否现在接入，按自己的习惯回答即可。也可以直接提出接入或重连。无需记住指令。

同意接入后，请看清单独送达的工作区说明，同意授权时单独回复“确认”，也可以回复“取消”。旧只读连接升级需要这一次确认。已有同花顺只读账本直接复用，不用重新扫码。**接通后可使用全部投资工具，包括持仓、流水、记忆读写和盯盘计划，无需再分别开通。** 助理可将相关信息交给模型处理，不能向券商下单。

- 可以问“我有多少总资产、可用资金和持仓市值，数据是什么时候的？”现金按同花顺可用资金口径。也可以问“还记得我以前的投资偏好吗？”
- 若账户减少或替换，先核对助理单独发来的差异。确认后才重新同步，不确定就取消。旧快照不能当作最新持仓。
- 可以说“帮我断开整个投资工作区”。确认后助理停止访问，已存账本和记忆保留。重连时仍需本人确认。如需撤销同花顺授权，请在同花顺管理。

本阶段不开放新手机账本或好友账本。以下两节仅适用于仍在使用旧版流程的会话。

## 可选的投资记忆

只查行情不用开通。想让助理参考你的偏好、自选和近期讨论，在原微信私聊发「投资接入」。首次使用会先询问是否连接 Stock-Copilot 的独立工作区，回复「确认」继续。**看到单独的投资记忆说明后，再回复「确认」才会开启。** 任一步都可以回复「取消」。不用安装同花顺。

- 发「偏好 偏稳健，长期定投」设置或替换自己的偏好。发「关注 510300」添加自选，发「取消关注 510300」移除。
- 正常聊天即可。助理会从识别出的投资问答中自动摘取问题和回复要点。发「我的记忆」查看偏好、自选和最近五条摘要。摘要可能遗漏或不完整，不能作为成交记录。
- 内容保存在助理服务器，个性化咨询时可交给模型参考。请勿发送隐私或凭证。发「关闭记忆」停用后，助理停止读写这份记忆，已存记录保留。聊天历史仍由微信和 OpenClaw 各自管理。

## 已有账本试点

仅适用于预先登记、在原微信私聊已有账本的本人。其他好友仍可查行情和使用可选记忆。试点不提供新的同花顺授权，也不要求重新扫码。

1. 发「开启账本分析」，看清同步和模型分析说明。愿意继续时，在 5 分钟内单独回复「确认」，否则回复「取消」。无需开启投资记忆。
2. 发「我的持仓」查看总资产、可用资金和持仓。多个账户会先列合计，再列各账户金额。现金按同花顺返回的可用资金展示，不能据此判断可取金额。发「今日流水」单看成交，发「盘后复盘」一起查看并了解集中度。想听分析可另问「请根据我的账本分析持仓集中度，写明数据日期和局限」。
3. 先核对快照日期和券商更新时间。如果助理只提示账户发生变化，发「同步账本」查看差异。已经收到差异卡就直接核对。本轮试用建议回复「取消」，保留原快照。
4. 发「关闭账本分析」停止读取，再发「我的持仓」应提示未开启。已存账本及同花顺侧授权保留。已开启的投资记忆和原私聊历史分别管理。

## 管理员启用

**本人统一工具试点**依赖[已有账本部署](dev/2026-12-21-openclaw-weixin-handoff.md)和同版本投资服务。先备份原代码、配置及提示词，保持服务端 `contacts.owner_portfolio=true` 且不配置 `mobile`，网关保持 `contacts.ownerPortfolio=true` 与 `contacts.ledger=false`。只在原配对私聊启用。

1. 用 `uv run --locked python integrations/openclaw/build_workspace.py /path/to/new-plugin` 构建到全新私有目录。插件及工具参数从当前提交生成。不要覆盖已安装的插件。
2. 保留原 MCP 配置。复制本人 `stock-investor` 条目为 `stock-workspace`，仅将新条目的 `oauth.scope` 设为 `workspace`，沿用相同回环地址、本人传输凭证和 `per-requester`。不可复用其他人的传输凭证。
3. 将管理插件路径切换到新目录的 `weixin-admin/index.mjs`。在原有 `personal=true` 上启用 `plugins.entries.stock-weixin-admin.config.workspace`。只给股票助手的 `tools.alsoAllow` 追加生成的 `workspace-tools.json` 中的工具名，保留原工具。更新工作指南。验证配置、插件加载及配对，安全重启，然后由本人验收。实际调用仍由服务逐请求验证。

仅在已核对版本和权限的专用网关上操作。已验证组合为 OpenClaw 2026.12.16 和腾讯微信插件 2.4.10。每个机器人账号单独绑定到 `stock-copilot`，使用 `per-account-channel-peer` 私聊和回环网关。新扫码后先核对实际新增的账号，登录输出可能仍显示默认账号。绑定前自动启动的连接可能继续使用旧路由，需单独重启该账号并核实新消息归属。

1. 备份网关配置，限制备份仅本人可读。为行情安装创建全新的私有目录。不要使用个人投资环境或复制其缓存。仓库根目录执行以下命令，按实际情况指定新的安装路径。
   ```sh
   umask 077
   market_home="$HOME/.local/share/stock-copilot-market"
   mkdir "$market_home" &&
   UV_PROJECT_ENVIRONMENT="$market_home/env" uv sync --locked --no-dev --no-editable --link-mode copy &&
   cp -R integrations/openclaw/weixin-market integrations/openclaw/weixin.mjs "$market_home/"
   ```
2. 将 `$market_home/weixin-market/index.mjs` 的绝对路径追加到 `plugins.load.paths`，把 `stock-weixin-market` 追加到 `plugins.allow`。为 `plugins.entries` 新增以下条目。Python 路径来自上一步，账号模块使用当前已核验的腾讯插件安装路径。
   ```json
   {
     "stock-weixin-market": {
       "enabled": true,
       "config": {
         "python": "/absolute/path/to/stock-copilot-market/env/bin/python",
         "accountsModule": "/absolute/path/to/openclaw-weixin/dist/src/auth/accounts.js"
       }
     }
   }
   ```
3. 仅适用于原来所有工具关闭、只有 `main` 和 `stock-copilot` 的网关。全局保留 `tools.profile=minimal`，禁用提权、工具搜索、跨助理调用和文件访问。给 `main` 保留 `tools.deny=["*"]`，给 `stock-copilot` 设置 `tools.alsoAllow=["stock_market"]`。全局 `deny=["*"]` 会阻止这项工具，在同一次配置变更中替换为 `["group:openclaw","session_status","gateway","message","presence"]`。保留其余设置。其他部署需单独验证[工具权限](https://docs.openclaw.ai/gateway/config-tools/tool-policy)，切勿直接覆盖原配置。
4. 用 `openclaw config patch --file <补丁文件> --dry-run` 校验，确认数组包含原有项目后再应用。若热重载未识别新插件，用 `openclaw gateway restart --safe` 等待任务结束后重启。执行 `openclaw config validate` 和 `openclaw channels status --channel openclaw-weixin --probe`。检查默认助理禁用工具、股票助理微信私聊仅启用 `stock_market` 的配置。若权限不符，恢复备份并重载。升级后重新核对。
5. 让好友在原私聊查询大盘，确认回复带数据时间。Codex 会话的工具预览可能为空，要结合实际调用判断。核对专属缓存更新即可，无需收集聊天正文。插件按机器人与原发件人隔离缓存，位于网关状态目录下的 `stock-weixin-market/`。仅允许精确的配对用户或显式名单成员，授权账本另见[微信账本](mobile-ledger.md)。

行情进程只接收固定查询类型、证券代码或本地筛选关键词。行情源会收到请求的证券代码。插件不发送微信身份或私聊原文给行情源，不提供网页抓取、通用搜索或券商凭证。详细研究可能使用 30 分钟内的缓存。安装中已有应用环境文件或 efinance 共享搜索缓存时，进程会拒绝启动。

## 微信股票助手的提示词

[工作区提示词](../integrations/openclaw/weixin-assistant/)只负责让股票助手加载[仓库技能](../.agents/skills/stock-copilot/SKILL.md)。工具目录、调用示例和接入对话统一维护在技能中。实际可调用的工具由当前会话与服务授权决定。

1. 核实 `agents.entries.stock-copilot.workspace` 是专用工作区，备份配置和现有文件。保留 `USER.md`、微信绑定及私聊历史。
2. 将 `instructions.md` 安装为工作区 `AGENTS.md`，更新 `SOUL.md` 和 `IDENTITY.md`。将仓库 `.agents/skills/stock-copilot/SKILL.md` 原样安装为工作区 `skills/stock-copilot/SKILL.md`。更新技能时一并同步，仅复制技能目录所需文件。
3. 合并 `agent.patch.json`，仅给股票助手选择 `stock-copilot` 技能，在其 `tools.alsoAllow` 保留现有工具并追加 `skills_read`。全局禁用优先于单个助手的允许列表。若 `group:openclaw` 包含 `skills_read`，按安装版本核对组成员，仅为技能读取移除冲突，保留其余禁用项。升级时复查，不要为读技能授予通用文件读取或终端权限。
4. 用 `openclaw config validate --json` 和 `openclaw skills list --agent stock-copilot --eligible --json` 核实配置及技能可见性。在隔离会话用 `skills_read({"name":"stock-copilot"})` 验证能读取完整技能。真人验收先问仓位，未连接时应主动询问，回答“好啊”后才发起接入。单独送达的授权提示仍由本人确认。
