# 多阶段盯盘 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox tracking.

**Goal:** 实现[已批准的策略、事件和验收契约](../specs/2026-12-21-watch-plan-design.md)，保留旧 watch 行为。

**Architecture:** 按工作区在现有 SQLite 存放计划、进度和可补取事件。纯规则判断与行情读取、持久化和回调分离。外部宿主负责运行和用户通知。

**Tech Stack:** Python 3.11+、SQLite、Pydantic、现有行情客户端、MCP、pytest。所有路径相对新工作树。

---

每批先运行列出的新增测试，确认因功能缺失而失败。实现后重跑并执行 `uv run --locked pytest -q`，全绿后请独立子代理先审查契约，再审查正确性和安全性。修复后重测复核，用 `git diff --cached --check`、`git diff --cached` 和 `git status --short` 检查提交范围，逐批提交并 `git push -u origin feat/watchlist`。

### 第一批 · 条件、行情和阶段

- [x] 在 `tests/test_watch_rules.py`、`tests/test_watch_engine.py` 用设计中的 JSON、合成报价和已收盘分钟线覆盖循环、未知值、时间优先级、复核中风险、迟到回传。运行 `uv run --locked pytest -q tests/test_watch_rules.py tests/test_watch_engine.py`。
- [x] 在 `src/stock_copilot/watch/rules.py` 校验有向图、操作符、单位、时段、有限值和可达性。递归计算三值逻辑，连续计数只用阶段内整根线。复用 `market/dossier.py` 的分钟校验。
- [x] 在 `src/stock_copilot/watch/engine.py` 处理每次观测，比较防守、超时、行情或复核，产生新进度及事件。复查使用原路径和起点，重复观测不重复触发。用 `src/stock_copilot/watch/market.py` 按需批量复用 `market/pulse.py` 报价、分钟和高低点。
- [x] 完成独立审查、全量验证，提交并推送规则引擎。

### 第二批 · 存储和工具

- [x] 在 `tests/test_watch_store.py`、`tests/test_watch_api.py` 测试无持仓、幂等、暂停恢复、并发旧观测、撤权、分页、JSONL、stdio 和模拟 HTTP。运行 `uv run --locked pytest -q tests/test_watch_store.py tests/test_watch_api.py`。
- [x] 在 `src/stock_copilot/watch/store.py` 复用 LedgerDatabase。计划创建、版本更新和复核以请求或事件去重。观测在事务外获取，事务内检查更新序号并写进度和事件，冲突重新取数。按工作区游标补取，已撤销事件只读。
- [x] 按设计第 4 节在 `src/stock_copilot/mcp_server.py`、`src/stock_copilot/cli.py` 接入同一套接口，复用 `src/stock_copilot/remote.py` 的远程调用，在 `auth.py` 和 `http_server.py` 复验授权。循环输出按启动游标及后续事件追赶，空轮次静默，认证失败停止。
- [x] 完成独立审查、全量验证，提交并推送 CLI、MCP 和持久化。

### 第三批 · 回调和验收

- [x] 在 `tests/test_watch_webhook.py` 以模拟接收端测试签名、超时、重试、撤权、过期、目标变化和重启。运行 `uv run --locked pytest -q tests/test_watch_webhook.py`。
- [x] 在 `src/stock_copilot/watch/webhook.py` 和 `src/stock_copilot/watch/transport.py` 实现工作区私有配置、预先批准的 HTTPS 目标、签名及有界异步投递。扫描与复核提交后调度，失败按相同 ID 退避重试。不得接受来自计划或工具参数的地址和密钥。
- [x] 更新 `README.md`、`.agents/skills/stock-copilot/SKILL.md`，给出可运行的调用和恢复方法，核对设计第 6 节验收矩阵。复测旧接口和完整模拟流程。
- [x] 完成独立审查与分支整体审查，提交推送并对 main 创建草稿 PR，保留工作树。
