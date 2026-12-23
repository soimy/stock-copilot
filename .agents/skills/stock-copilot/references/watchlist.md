# 盯盘计划与事件

只讨论策略、写入逻辑卡或记录 WATCH 不会启用盯盘。按工具定义把用户确认的条件、有效期和需复核的问题整理成计划。不得自行设定交易阈值。创建或替换调用 `copilot_put_watch_plan`，查看和管理用 `copilot_list_watch_plans`、`copilot_control_watch_plan`。核实宿主已启动 `watchlist run` 或定时调用 `copilot_scan_watchlist`，无法确认扫描器在运行时，说明仅保存了计划，不能承诺自动盯盘或推送。按游标用 `copilot_get_watch_events` 补取，按工作区和事件 ID 去重，跳过失效事件。

仅 `review.requested` 需要研判。核对原计划、证据来源、时效和工作区，按需调用现有工具，使用 `copilot_resolve_watch_review` 回传结果。核对回执中的 `resolution.effective_result` 和 `resolution.reason`，提交 `CONFIRMED` 仍可能改判。宿主只按有效的 `notify.requested` 通知用户，明确风险无需等待模型。普通扫描和回执不写投资记忆，实质性投顾结论仍遵守入口中的记忆写回约定。

- 等待行情时回传 `WAIT`。只等用户决定时，按授权暂停短期计划，避免反复复核。暂停会关闭该计划未处理的事件并停止全部规则。用户同意继续后从初始阶段恢复，不再回传旧请求。
- 需要持续防守时，经授权独立建风险计划。暂停或替换短期计划前，先核实独立防守有效且扫描正常。若用户仍需要持续防守且唯一防守在原计划中，保留该计划并向用户说明。各计划互不拦截，避免同一风险重复通知，转发机会前核对相关风险。
