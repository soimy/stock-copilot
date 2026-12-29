# 2026-12-22 OpenClaw 微信股票助手与个人 Codex 历史隔离交接

**后续进展。** 两个助手已切换到全局 SIWC 和 OpenClaw 内置运行时，原有记录未清理。当前配置、验证边界和回滚措施见[隔离验证记录](2026-12-22-openclaw-history-validation.md)。以下为切换前的排查基线。

**最初现象。** 用户在 ChatGPT 桌面应用「最近」看到多条以 `Conversation info:` 和 `openclaw:ctx` 开头的会话。用户提供的截图显示，其中一条包含微信会话标识、当前问题和此前多轮问答。好友的私聊也有线程进入同一份个人历史索引。应优先阻止新记录继续混入，旧记录单独处理。

初查阶段未切换模型或认证，未重启网关，未归档、删除或迁移任何会话。不要把截图、真实微信标识、消息正文、凭证或日志写入仓库。

## 已有证据

2026-12-22 20:58（北京时间）只读复核。仓库分支 `codex/openclaw-onboarding`，基线 `64f598e`。OpenClaw 和 `@openclaw/codex` 均为 `2026.12.16`。配置及历史索引位于仓库外。

| 检查点 | 结果 |
| --- | --- |
| 实际运行路径 | 两条股票助手微信私聊的 OpenClaw 会话元数据均为 `agentHarnessId=codex`、`modelProvider=openai`、`model=gpt-6-astra`，没有 ACP 标记。运行路径是微信 → OpenClaw → Codex App Server。 |
| 共享位置 | `~/.openclaw/openclaw.json` 中 `plugins.entries.codex.config.appServer.homeScope` 为 `user`。当前插件复用个人 Codex 的认证、配置和线程存储。本机个人索引为 `~/.codex/state_5.sqlite`。 |
| 已关闭的开关 | 同一插件的 `sessionCatalog.enabled` 和 `supervision.enabled` 均为 `false`。关闭 OpenClaw 侧会话发现和监督仍会在共享目录产生原生线程。 |
| 可见范围 | 个人索引中符合下列条件的未归档线程共 9 条。按工作目录区分，股票助手 6 条、默认助手 3 条。此前仅用标题中的会话标识与私聊路由在本机匹配，股票助手下本人和好友各 3 条。 |

**证据边界。** 计数单位是线程。标题筛选可能漏掉改过名的线程，不能据此认定每条微信消息都保存了。已确认个人桌面历史可见和本机共享存储，尚未确认云端同步或其他设备可见性。没有证据表明微信用户能互读对方私聊或账本。按私聊隔离 Stock-Copilot 数据、关闭投资记忆，都不能单独解决个人 Codex 历史可见的问题。

## 只读复核方法

1. 先看仓库 `AGENTS.md`、`git status -sb` 和当前版本。核对运行中网关 `agents.list` 的 `agentRuntime.id`、股票助手和默认助手的工作目录、插件配置及实际 Codex 数据目录。不要打印完整配置或认证文件。
2. 在股票助手 `agentDir` 下的 `openclaw-agent.sqlite` 中，只读检查 `session_nodes.entry_json` 的模型与运行时字段。个人索引文件名含版本号，先确认实际文件及表结构。用 SQLite 只读模式运行下列聚合查询，两个参数依次绑定股票助手、默认助手的工作目录。不要输出标题、会话键、原文或身份标识。

   ```sql
   SELECT CASE WHEN cwd = ? THEN 'stock-copilot'
               WHEN cwd = ? THEN 'main' ELSE 'other' END AS agent,
          count(*) AS threads
   FROM threads
   WHERE originator = 'openclaw' AND thread_source = 'openclaw'
     AND archived = 0 AND title LIKE 'Conversation info:%openclaw:ctx%'
   GROUP BY 1;
   ```

3. 查已安装插件的 `openclaw.plugin.json` 中 `appServer.homeScope` 的说明。截图里的 `OpenClaw assembled context for this turn` 可在插件 `dist/.setup/context-engine-projection-*.mjs` 找到。参考官方[认证与环境隔离](https://docs.openclaw.ai/plugins/codex-harness/auth)、[Codex 路由与 ACP 区别](https://docs.openclaw.ai/plugins/codex-harness/routing)。

## 最初验证计划与验收条件

1. **先隔离试验。** 临时 HOME、独立网关、合成微信身份 A/B。优先验证 `homeScope: "agent"` 的存储位置、独立认证要求、现有线程续接及其对默认助手的影响。该字段在插件层，不能假定只改股票助手。不要直接复制个人凭证或共用旧线程。若影响默认助手，再比较独立网关或单独模型接入方案。
2. **分别证明两种隔离。** A/B 交错发送无敏感信息的唯一测试标记，覆盖新会话、续聊和重启。核对新建及更新的线程都落在预期目录，个人 Codex 索引没有新增或续写对应线程，桌面「最近」无新条目。仅比较线程总数不足以证明旧线程没有被续写。另测 A/B 的上下文和工具结果互不串用。每个助理一个目录不等于每位微信用户一个目录。
3. **保留现有服务。** 切换前说明影响与回滚方案，保留原微信绑定、本人账本、投资记忆、工具权限、个人 Codex 登录和原私聊。验证公开行情与已同意的记忆仍可用，默认助手不受影响。真实账本入口保持关闭。涉及仓库实现时按阶段独立审核后再提交推送。
4. **历史记录另行决定。** 隔离新线程不会自动处理旧记录。先给出可核对的影响范围和可逆选项。未经用户明确同意，不重置、归档、删除或直接编辑历史数据库。不要把仅隐藏侧栏条目视为存储隔离。

## 复核入口

继续验证时先读[日常部署与验证](2026-12-22-openclaw-history-validation.md#日常部署与验证)，再按[微信多人账本接入交接](2026-12-21-openclaw-weixin-handoff.md#新会话接续顺序)核对剩余事项。不要从初查基线重新部署。
