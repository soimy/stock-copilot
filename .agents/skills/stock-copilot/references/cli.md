# CLI 与 MCP 对照

仅在具备本地执行权限时使用。表中命令省略 `stock-copilot` 前缀。切换入口前分别用 `status` 与 `copilot_status` 核对 `mode` 和 `user_id`，不一致或认证失败时停止。不要替手机用户使用个人凭证。

个人版无需项目 API Key，混用时在子命令前加 `--personal`。服务器 CLI 使用 `auth login --server <地址>`。本机或 API Key 模式下，需同花顺授权时由本人在本机用 `broker connect` 完成浏览器授权。

| 用途 | MCP 工具 | CLI 子命令示例 |
| --- | --- | --- |
| 接入进度、发起、取消、断开、核对账户变化 | `copilot_connection` | `connection status`，也可传 `connect`、`connect_workspace`、`defer`、`cancel`、`disconnect`、`review_accounts` |
| 工作区和同步状态 | `copilot_status` | `status` |
| 同步全部账户 | `copilot_sync_portfolio` | `sync --json` |
| 合并持仓、资金与记忆 | `copilot_get_daily_brief` | `brief --sync` |
| 区间买卖流水 | `copilot_get_trades` | `trades --start 2026-12-01 --end 2026-12-10` |
| 行情、公告及基本面 | `copilot_get_stock_dossiers` | `dossier 600001.SH,510300.SH` |
| 盘口和分钟走势 | `copilot_get_intraday_pulse` | `pulse 510300` |
| 财经快讯 | `copilot_get_flash` | `flash 半导体` |
| 搜索财经资料 | `copilot_web_search` | `search 半导体 --days 7` |
| 读取指定研报网页 | `copilot_fetch_url` | `fetch-url <网址>` |
| 组合风险 | `copilot_get_portfolio_risk` | `risk` |
| 历史判断复盘 | `copilot_get_decision_review` | `review --symbol 510300` |
| 登记或核销本地备忘 | `copilot_execution_memo` | `memo --stdin` |
| 一次持仓预警检查 | `copilot_get_alerts` | `watch --once` |
| 只读预览盯盘计划 | `copilot_preview_watch_plan` | `watchlist preview --stdin` |
| 创建或替换盯盘计划 | `copilot_put_watch_plan` | `watchlist put --stdin` |
| 自动盯盘委托 | `copilot_watch_automation` | `watchlist automation status` |
| 查询计划 | `copilot_list_watch_plans` | `watchlist list` |
| 暂停、恢复或取消计划 | `copilot_control_watch_plan` | `watchlist pause --plan-id <编号> --revision 1` |
| 扫描一次 | `copilot_scan_watchlist` | `watchlist run --once` |
| 按游标读取事件 | `copilot_get_watch_events` | `watchlist events --after 0` |
| 回传复核结论 | `copilot_resolve_watch_review` | `watchlist resolve --stdin` |
| 查询画像、逻辑卡与历史讨论 | `memory_query` | `memory show --symbol 510300` |
| 更新投资偏好 | `memory_update_profile` | `memory set-profile --stdin` |
| 更新持有逻辑和计划 | `memory_upsert_thesis` | `memory set-thesis --stdin` |
| 记录本轮投资决策 | `memory_record_turn` | `memory record-turn --stdin` |

- 隐藏结构化账户标识用 `brief --redact-identifiers`。实时同步不得指定日期。只在本人明确确认本次账户差异后使用 `sync --confirm-accounts <确认码>`。
- `status` 显示 `broker_auth=needs_reauthorization` 时，本人可用 `broker connect` 更新只读授权，无需先断开。随后用 `brief --sync` 核实快照与券商时间。
- `review` 可选 `--symbol` 和 `--limit`。带 `--stdin` 的命令从标准输入读取 JSON，决策记录可加 `--harness` 标明来源。
