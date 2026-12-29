# 2026-12-22 微信股票助手与个人 Codex 历史隔离验证

**日常网关已启用全局 SIWC（Sign in with ChatGPT）。** 默认助手和股票助手都通过 OpenClaw 内置运行时使用 ChatGPT 订阅，默认模型为 `openai/gpt-6.3-astra`，推理强度为 `high`。股票助手可在当前会话选择三个供应商的四款模型。接续[最初交接](2026-12-22-openclaw-codex-history-isolation.md)。

本次保留个人 Codex 登录、微信绑定、既有会话、工具权限、账本和投资记忆。未读取真实私聊正文、查询实盘、写入投资记忆或清理历史。以下先记录变更前的现场和隔离试验，后述[日常部署与验证](#日常部署与验证)。

## 部署前的只读基线

OpenClaw 与官方 Codex 插件均为 `2026.12.16`。运行中网关的子进程来自 ChatGPT 桌面应用。配置使用 `agents.entries`，共享模型配置 `agents.defaults.models["openai/gpt-6-astra"].agentRuntime.id` 明确指定 `codex`。股票助手只允许这一个模型，无备用模型。两个微信私聊对应不同 OpenClaw 会话，均为 Codex 运行时，未见 ACP。共享认证库与两个助手的本地认证库均未发现现成的 OpenAI 授权配置，个人 Codex 登录类型为 ChatGPT。

按交接文档聚合查询个人索引，14 条来源为 OpenClaw 的线程均未归档，其中 9 条命中微信标题特征。

| 工作目录 | 命中微信特征 | 仅确认来源为 OpenClaw |
| --- | ---: | ---: |
| 股票助手 | 6 | 3 |
| 默认助手 | 3 | 2 |

本人和好友各 3 条来自交接记录，本次没有重新按个人标识匹配。9 条候选未发现关联子线程或置顶。标题可改名，不能据此确定所有私聊。验证期间个人索引 14 条记录的 ID、更新时间、最近活动、用量及归档状态摘要未变，未发现指向临时目录的线程。对应文件的最晚修改时间在试验开始前。没有查看桌面会话列表或验证云端及其他设备。

## 隔离试验与结果

临时 HOME、单独的回环网关、同版官方插件、Codex CLI 0.179.0。未接入真实微信通道。通过 Gateway 传入合成的私聊会话键，模拟同账号不同联系人。使用合成认证、本机模拟模型响应及两个同名模拟工具。按请求检查不同用户的唯一标记、模拟工具结果和历史，按线程检查索引和合成记录。未用真实 OpenAI 账号推理。

1. **重现与迁移。** `user` 下两名测试用户和默认助手同写临时个人目录。改为 `agent` 后，线程落在各自的 `<agentDir>/codex-home/`。原个人线程没有续写。OpenClaw 会沿用会话，并将此前对话重新组装到新线程。不会保证原生线程 ID、完整上下文或所有工具事件原样延续。
2. **认证与默认助手。** 在模拟个人 ChatGPT 登录、只给股票助手配独立 OAuth 的条件下，`agent` 模式下股票助手成功，默认助手请求没有认证，模拟服务返回 401。仅为股票助手指定内置运行时后，两个用户均走 `openclaw`，默认助手仍走 `codex`，只有默认助手的对照请求增加了临时个人线程。参见 [Codex 认证与目录隔离](https://docs.openclaw.ai/plugins/codex-harness/auth)。
3. **上下文。** 两个既有会话交错、并发及重启后续聊，另两个新会话重启后续聊。检查到的 74 个带标记的模拟模型请求中未发现跨用户标记，计数包含对照、失败重试和回滚。工具分别返回各自的标记。Codex 重启续接测试使用合成 API Key，另测了模拟 OAuth 传递。未验证真实令牌刷新、长期记忆提取、上下文压缩和真实微信投递。每个助手一个目录，两名联系人仍共享助手进程与存储权限。
4. **SIWC 与 Codex OAuth。** 两者在内置运行时中分别选用 Responses API 和 ChatGPT 的 Codex Responses 接口。两种路径均未新增或续写临时 Codex 线程。SIWC 观察到 `store: false`，不能由此推断服务端零留存。只授予身份权限时模型请求被拒绝。只存在个人 ChatGPT 登录且无 OpenClaw 授权时，内置运行时也拒绝执行。另有共享 API Key 时曾尝试该凭证，切换前应复核有效认证来源。
5. **工具。** 保持原有权限限制。工具返回格式与现有插件相同，文本放在 `content`，`details` 为空对象。内置运行时自动启用 Code Mode 时，试验中的嵌套调用只传回 `{}`。仅在股票助手的模型上关闭 Code Mode 后，模型直接看到 `stock_context` 和 `stock_market`，结果正确。仓库现有行情工具 4 项、私聊授权和记忆相关 2 项合成测试均通过。实盘及真实记忆未接入。
6. **备选供应商。** DeepSeek 和 Shader 的已配置接口各用一个随机短码实测，均返回 HTTP 200 且精确复述。21:21 日常配置审计记录了一次外部变更，范围仅为 DeepSeek 凭证配置。使用当时更新后的配置复测 DeepSeek 也通过，未回写该字段。只验证接口可达和推理响应。试验阶段未向它们发送真实微信上下文。日常部署后仅允许手动选择。

## 日常部署与验证

1. **认证。** 用户在本机浏览器完成 [SIWC 授权](https://docs.openclaw.ai/providers/openai/setup)。网关保存一份共享的 `chatgpt-token-sharing` OAuth 授权，两个助手均继承它，没有复制个人 Codex 登录。两个助手的 OpenAI 调用返回同一授权标识。符合条件的请求可使用该授权对应的订阅额度，好友正式使用前应单独核对[订阅授权范围](https://developers.openai.com/siwc/token-sharing-open-source)。
2. **网络。** 本机 DNS 返回虚拟地址，首次令牌交换被拦截。仅在 OpenClaw 的 `.env` 增加 `HTTPS_PROXY` 和 `NO_PROXY`，经 HTTP CONNECT 访问 OpenAI，保留 TLS 校验。本机、指定私网地址和微信、DeepSeek、Shader 的相关主机设为直连。未更改系统代理。其他遵循此代理且未排除的 HTTPS 请求也可能经代理，代理中断可能影响推理和续期。
3. **运行时。** 先用原型号完成切换。共享的 `openai/*`、原型号及新默认型号均显式选择 `agentRuntime.id = "openclaw"`。Codex 插件的 `appServer.homeScope` 设为 `agent`，防止显式使用该插件时复用个人目录。网关安全重启后，旧的个人 Codex 子进程已退出。其他供应商沿用现有凭证。
4. **默认值。** 修改 `agents.defaults.model.primary` 和股票助手显式指定的主模型，在共享模型设置中仅给 `openai/gpt-6.3-astra` 设 [`params.thinking = "high"`](https://docs.openclaw.ai/tools/thinking)。[控制台新会话](https://docs.openclaw.ai/gateway/config-gateway)采用配置默认值，保留既有会话的显式选择。两个助手的实际网关目录都返回 `high`，未配置备用模型。
5. **选择范围。** 股票助手通过 [`modelPolicy.allow`](https://docs.openclaw.ai/concepts/models) 精确允许下表四款，各自保留 `codeMode = false`。默认助手的目录仍为 11 款。维持 `modelSelectionScope = "session"` 和 `dmScope = "per-account-channel-peer"`。手动换供应商后，该会话后续请求可能携带先前对话和工具结果，按新供应商的数据处理方式和用量规则执行。

| 股票助手菜单 | 切换命令 |
| --- | --- |
| `/models openai` | `/model openai/gpt-6.3-astra` 或 `/model openai/gpt-6.2-sol` |
| `/models ds4` | `/model ds4/deepseek-v4-flash` |
| `/models shader` | `/model shader/qwen3.8-flash-next-iq3_xxs` |

用 `/model default` 恢复当前会话的默认选择。[会话命令](https://docs.openclaw.ai/tools/slash-commands)中，`/new` 开启新会话并保留有效的手动选型，`/new default` 同时清除固定的模型选择。两者都不会清理个人 Codex 历史。

实测 `/models openai all` 展示全部 9 个已授权的 OpenAI 型号。普通菜单只展示允许的两款。网关对其余 7 款的精确选择均返回策略拒绝。用 `/model` 逐一输入这些名称时，近似名称可能解析成已允许的型号，实际选择均未超出这两款。切换后以返回的完整型号为准。

### 验证边界

- 两个助手通过真实网关、不指定模型均返回了正确随机短码，回报型号为 `gpt-6.3-astra`。股票助手另三款的单次推理也均通过，未投递到微信。默认助手新建合成会话实测运行时为 `openclaw`。配置校验无警告，网关健康，两条微信连接均运行且无报错。
- 用两个新建的本地测试会话执行 `/models`、查看三个目录、交错切换、分别恢复默认，另一会话的选择和网关配置保持不变。两个会话恢复后推理强度均为 `high`。
- 个人索引中 14 条 OpenClaw 记录的 ID、更新时间、最近活动、用量、归档状态及对应文件修改时间和大小均未变。没有直接检查桌面「最近」、云端同步或长期令牌刷新。
- 股票助手的普通 CLI 会话缺少真实微信身份，按原权限筛选后没有可调用工具，未通过该项完整对话试验。未为测试放宽权限。尚未验证真实微信双用户收发、原私聊切换后的续接和各模型调用真实工具的完整流程。

## 故障与旧记录

**禁止自动回退到个人目录。** 两次合成回滚都复现了历史回流。恢复原始 Codex 路径并继续同一会话后，临时个人索引分别从 4 增至 5、6 增至 7，新线程中出现了隔离期间的标记。

- 如需撤回，先暂停受影响助手的模型回复。按本机 OpenClaw 备份说明比对差异，先用 `prior-four.json` 撤回多模型菜单，再按需用 `prior-model.json` 恢复全局 SIWC 的原型号。每步先执行 `openclaw config patch --file <文件> --dry-run --json`，应用后复查默认值、已有会话选择和网关健康。不要直接恢复个人 Codex 路径或转投其他供应商。
- 两份回滚补丁均通过本机预检，未在日常网关执行回滚。
- 旧记录默认原样保留。若另行批准，先用来源、目录、时间和线程关系复核股票助手 6 条候选，排除活跃和无法确认归属的线程。只在本机留存可逆操作所需的 ID 清单。优先使用官方 [归档与恢复接口](https://developers.openai.com/codex/app-server/)，记录实际受影响的子线程，按需逐条恢复。归档仍保留数据，不能代替隔离。不要直接写 SQLite、移动记录文件或批量处理其余 8 条。
