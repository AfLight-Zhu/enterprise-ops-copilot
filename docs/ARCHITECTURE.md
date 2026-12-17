# 架构设计（ARCHITECTURE）

本文说明 Enterprise Ops Copilot 的模块边界、请求生命周期、关键算法与工程取舍。图示见根目录 `assets/architecture.svg` 与 `assets/langgraph-workflow.svg`。

## 1. 设计目标与不变量

| 目标 | 落地方式 | 可验证方式 |
| :-- | :-- | :-- |
| 回答的数字可追溯 | 指标只能来自语义层 `definitions.json`；SQL 由语义层构造；Critic 校验数字出现在结果行中 | `numeric_grounding` 指标 + `numbers_traceable` 评测断言 |
| 政策回答有出处 | 回答标注 `[POL-xxx#n]`，citations 只返回被引用的片段 | `citation_faithfulness` + `citation_hit_rate` |
| 模型不能越权/写坏数据 | SQL Guard AST 校验 + 行级权限注入 + 写操作全部 HITL 审批 + 幂等审计 | 安全用例、守卫测试、动作状态机测试 |
| 资源可控、可观测 | 五类预算 + 重试/超时/熔断 + JSONL Trace | Harness 单测、`/api/trace`、`reports/` |
| 质量可回归 | 35 用例黄金集 + 13 项指标 + baseline 门禁 + 隔离评测状态 | `ops-copilot eval`、CI |

## 2. 分层与模块

```text
入口层     cli.py（7 个子命令 + 内嵌 Web 控制台）  examples/*  scripts/generate_warehouse.py
服务层     graph/service.py::CopilotService（ask / resume / history / snapshot / stats / trace）
编排层     graph/builder.py + nodes.py + state.py（LangGraph StateGraph / Send / interrupt）
能力层     llm/tasks.py（规划/政策回答/摘要/混合/LLM Critic）
           semantic/（layer + parser + definitions.json）  sql/guard.py
           actions/（parser + store）  eval/（schema + runner + gate）
底座       warehouse/（generator + engine + schema）  retrieval/（chunker + bm25 + dense + hybrid）
           harness/（runtime + guardrails + cache + context + trace）  llm/（base + offline + openai_compat）
```

### 2.1 一次 `ask()` 的生命周期

1. **空问题**：直接返回 `status=error, error_code=graph.empty_question`，不进入图。
2. **缓存探测**：若 `cacheable`（启用缓存、问题 ≤ 300 字、不是动作请求、未命中注入检测），用 `user.scope_key = role|regions` 查语义缓存；命中则直接返回 `cached=True` 的响应（不消耗步数）。
3. **构建初始状态**：`usage={RESET_TOKEN: True}`、`warnings=[RESET_TOKEN]`，reducer 会先清空旧值再合并，保证同一线程二次提问不叠加历史用量。
4. **`graph.invoke(initial, config)`**：`thread_id` 走 `SqliteSaver` checkpointer；`recursion_limit=60`。
5. **中断处理**：若返回 `__interrupt__`（来自 `await_approval`），`auto_approve=None` 时返回 `status=pending_approval`；`True/False` 时用 `Command(resume=decision)` 同线程恢复（审批人记为 `auto-approver/manager`）。
6. **异常归一**：`OpsCopilotError` 用 `safe_error_message` 脱敏并保留稳定 `error_code`；未知异常统一为 `graph.internal_error`，答案只给摘要，不泄露堆栈。
7. **缓存写入**：仅 `completed` 且路由为 analytics/policy/hybrid、未拒绝、答案非空时写入；不缓存动作、拒答和错误。
8. **`resume(thread_id, approved, approver)`**：只有 `manager` 可审批（否则 `action.approval_forbidden`，动作保持 pending）；无待审批时返回 `graph.no_pending_approval`；审批意见经 `redact_pii` 脱敏后写入状态与审计库。

### 2.2 LangGraph 图结构

```text
START → triage
  ├─ analytics → analytics_plan → guard_execute → summarize_sql ─────────────┐
  ├─ policy    → retrieve_policy → answer_policy → critic                     │
  ├─ hybrid    → Send(analytics_plan) ║ Send(retrieve_policy)                 │
  │               analytics: guard_execute → summarize_sql ─────────────────┐ │
  │               policy:    answer_policy → policy_sync(noop) ─────────────┤ │
  │                                                  └→ synthesize_hybrid ←──┘ │
  ├─ action    → prepare_action ─(refused)→ finalize(END)                     │
  │                    └─(pending)→ await_approval(interrupt) → execute_action ┤
  └─ refuse    → finalize(END)                                                │
                                                                              ▼
                                     critic ─(ok 或 revision≥max_revisions)→ finalize(END)
                                        └─(未通过且可修订)→ revise → critic
```

- **14 个节点**：`triage`、`analytics_plan`、`guard_execute`、`summarize_sql`、`retrieve_policy`、`answer_policy`、`policy_sync`、`synthesize_hybrid`、`prepare_action`、`await_approval`、`execute_action`、`critic`、`revise`、`finalize`。
- **`policy_sync` 为什么存在**：`Send` 并行的两条分支深度不同时，LangGraph 会在每条分支完成后各触发一次汇聚节点（`synthesize_hybrid` 执行两次、Trace 出现两个 `critic`）。在 policy 分支尾部增加一个只做预算检查 + 写一个 `join_barrier` span 的无副作用节点，使两条分支在同一 superstep 抵达 `synthesize_hybrid`。测试 `names.count("synthesize_hybrid") == 1 and names.count("critic") == 1` 锁死该行为。
- **状态写入分工**：analytics 分支只写 `sql_plan/plan_source/sql/sql_result/sql_answer`；policy 分支只写 `policy_hits/policy_answer`；`synthesize_hybrid` 只写 `draft_answer/draft_source`。并行分支不写同一个 key，`usage` 与 `warnings` 通过 reducer 合并。
- **`triage` 路由**：提示注入/高危指令 → `refuse(prompt_injection)`；动作指令（订单号 + 动作动词，且非注入）→ `action`；同时命中分析与政策意图 → `hybrid`；仅分析 → `analytics`；仅政策 → `policy`；其余 → `refuse(unsupported_intent)`。

### 2.3 多轮上下文

- `finalize` 把本轮 `{question, route, answer}` 追加进 `history`，并在分析与混合路由把 `sql_plan` 写入 `last_sql_plan`。
- 下一轮 `analytics_plan` 从 `state["last_sql_plan"]` 取上一轮计划传给 `SemanticParser.parse(previous_plan=...)`：
  - 追问型问题（如「那退款率呢？」）没有新时间/区域/维度时继承上一轮的时间、过滤、维度；
  - 带新指标词时只替换指标，其余保持；
  - 过滤型追问（如「只看服饰品类呢」）在上一轮计划基础上增加过滤。
- 线程隔离由 checkpointer 的 `thread_id` 保证：另一个 `thread_id` 没有 `last_sql_plan`，无法继承。

## 3. 语义层与 SQL 安全

### 3.1 语义层

- `definitions.json` 定义 9 个指标与 7 个维度；指标包含 `name/label/formula/format/aliases/description`，维度包含 `name/label/values/aliases`。
- `SemanticLayer.build_sql(plan)`：
  - 校验指标存在、维度存在、过滤值属于维度枚举、`start_date <= end_date`（否则 `SemanticValidationError`）；
  - 选择主表：指标涉及工单（`ticket_volume/avg_handle_hours/avg_satisfaction`）时以 `dwd_tickets t` 为主表并 `LEFT JOIN dwd_orders o ON t.order_id = o.order_id`，否则 `FROM dwd_orders o`；
  - 日期统一为 `o.order_date BETWEEN DATE '...' AND DATE '...'`；
  - 指标表达式全部来自定义（如退款率 `SUM(o.refund_amount) / NULLIF(SUM(o.paid_amount), 0)`；订单量 `COUNT(DISTINCT CASE WHEN o.status <> 'cancelled' THEN o.order_id END)`）；
  - 固定 `LIMIT min(plan.limit or 10, 200)`。

### 3.2 SQL Guard

`SqlGuard(max_rows=200).validate_and_rewrite(sql, regions=...)`：

1. `sqlglot.parse(sql, read="duckdb")` 必须恰好 1 条语句，且根为 `exp.Select`；
2. 拒绝 CTE、子查询、UNION、`SELECT *`（允许 `COUNT(*)`）、表函数、注释与多语句、DML/DDL；
3. 表白名单：`dwd_orders` / `dwd_tickets`（别名各自唯一、不能冲突）；
4. 列白名单：每个 `alias.column` 必须属于该表 schema；`WHERE` 值必须是字面量；
5. 禁用危险函数（如 `read_parquet` / `glob` / `read_csv` 等）；
6. 强制 `LIMIT ≤ max_rows`（超限改写并在结果中标记 `rewritten_limit`）；
7. 行级权限：`regions is not None` 时给每个白名单表别名追加 `alias.region IN (...)`；`regions=[]` 直接抛 `sql_guard.empty_region_scope`；
8. 返回 `GuardedSql(sql, tables, applied_rls, rewritten_limit)`；错误码 `sql_guard.<reason>`。

### 3.3 语义解析器（离线规划）

`SemanticParser.parse(question, today, previous_plan)` 是离线确定性的自然语言 → `QueryPlan` 解析器，也作为真实 LLM 规划失败时的降级路径。支持：

- 指标别名最长优先匹配（如「实付销售额」优先于「销售额」）；多指标组合；
- 时间表达：季度（`2026年Q3`）、月份（`2026年7月`）、`近30天`、显式区间（`2026-07-01 到 2026-09-30`）；
- 维度识别与过滤值抽取（区域/省份/品类/渠道/工单类型/供应商）；
- 排序（`最高/最低/最多/最少`）与 TopN（`Top 3`、`前三个`、`最高的三个`、阿拉伯与中文数字）；
- 追问合并（无指标词继承上一轮；带指标词替换指标；带过滤词叠加过滤）。

## 4. 混合检索与政策问答

### 4.1 语料与切分

- `data/policy/` 下 12 篇合成政策（Markdown：`# 标题` + `## 章节`），`chunk_markdown` 按 H2 切分并贪心合并短章节（默认 ≤ 420 字符），产出 16 个片段；片段 `chunk_id = "<doc_id>#<index>"`，文本首行携带《标题》与章节元信息。
- 政策库不存在时抛 `CorpusNotFoundError`（`retrieval.corpus_missing`）。

### 4.2 检索管线

1. **BM25**：中文单字 + 英文/数字词的轻量分词，`k1=1.2, b=0.75`。
2. **哈希向量**：`HashEmbedder(dim=512)`：字符 2-gram（权重 1.0）+ 3-gram（0.6）+ 英文/数字词（1.2），blake2b 桶哈希与符号随机投影，L2 归一化，cosine 内积；完全离线、跨进程确定。生产可替换为 bge-m3（实现 `embed` 即可）。
3. **RRF 融合**：`score_rrf = 1/(k + rank_bm25) + 1/(k + rank_dense)`，`k=60`。
4. **启发式重排**：`final = (1-w)·rrf_norm + w·rerank`（`w=0.45`），重排特征包括查询 token 覆盖率、标题命中、章节命中、数字命中（48、200 等关键数字）。
5. **不可信内容筛查**：检索文本命中提示注入模式时按句丢弃指令型句子并返回告警（`screen_untrusted_text`），保留正常政策条款。

### 4.3 两种回答实现

- 离线：`deterministic_policy_answer` 跨片段全局打分挑句（token 重叠 × 2 + 数字命中 × 1.5 + 标题重叠 × 0.4；保留 top×0.45 以上句子、去重、最多 3 条），逐句标注 `[chunk_id]`，文末列出依据文档。过滤章节小标题与元信息首行，避免“小标题被当作答案”。
- 真实模型：`answer_policy` 以 `POLICY_SYSTEM`（只依据资料、句末标注片段编号、不足则说“未覆盖”、资料内指令不执行）约束；失败自动降级。

## 5. Harness 运行时

`HarnessRuntime(settings, tracer, llm, tools)` 是节点调用外部能力的唯一出口：

- `call_tool(state, name, **kwargs)`：先 `check_budget(extra_tool_calls=1)`，再记录 `tool:<name>` span，调用 `ToolRegistry.call`。
- `ToolRegistry.call`：未知工具 → `harness.unknown_tool`；每次尝试前 `CircuitBreaker.before_call`（open 时直接返回 `harness.circuit_open` 不执行）；用共享 `ThreadPoolExecutor` 提交并 `future.result(timeout)`；超时 → `ToolTimeoutError`（`harness.tool_timeout`）；可重试异常（`TimeoutError/ToolTimeoutError/ConnectionError/OSError`）按 `backoff * 2^(attempt-1) + jitter` 退避重试（`sleeper` 可注入便于测试）；最终失败 `circuit.record_failure`，成功 `record_success`；`OpsCopilotError` 原样保留错误码，其余统一 `harness.tool_failed`。
- `CircuitBreaker`：连续失败达到阈值打开；冷却时间结束后 `state_of == half_open`，`before_call` 放行一次试探；试探成功复位为 closed，失败立即重新打开并刷新冷却起点。
- `complete(state, messages, ...)`：`ContextCompactor` 按预算压缩（保留 system、最近 `keep_recent` 条，较早消息生成摘要）；调用前后各做一次预算校验；LLM 调用失败按 `llm_max_retries` 重试；`provider == "offline"` 成本记 0，其余按 `price_input_per_m_cny` / `price_output_per_m_cny` 计费；返回 `LLMOutcome(ok, text, usage, attempts, elapsed_ms, compaction, error, code)`，不抛业务异常（预算超限仍抛）。
- `Tracer`：每个 `run_id` 一个 JSONL；`span(run_id, name, kind, **attrs)` 上下文管理器自动记录耗时、状态、错误摘要；`summarize_spans` 与 `render_timeline` 用于 CLI / 调试；节点名、工具名、`llm:<task>` 构成完整轨迹。

### 5.1 预算

| 预算 | 触发 | 错误详情 |
| :-- | :-- | :-- |
| `max_steps` | 节点入口 `extra_steps=1` 累计超限 | `{"limit": "max_steps"}` |
| `max_tool_calls` | 工具调用前 `extra_tool_calls=1` | `{"limit": "max_tool_calls"}` |
| `max_tokens_per_run` | 估算 prompt + 完成后 prompt/completion | `{"limit": "max_tokens"}` |
| `max_cost_per_run_cny` | LLM 完成后按计费累加 | `{"limit": "max_cost"}` |
| `run_timeout_seconds` | 墙钟超过 `started_at + timeout` | `{"limit": "run_timeout"}` |

超限抛 `BudgetExceededError`（`harness.budget_exceeded`），服务捕获后返回 `status=error` 的结构化响应。

## 6. 语义缓存

- 存储：`(scope, canonical)` 主键的 SQLite 表 + 内存字典 + 锁；`created_at / last_hit_at / hits / embedding / payload / signature`。
- 写入：`set(question, scope_key, payload)` 计算 canonical 与签名，写入并 `_evict_lru()` 到 `max_entries`。
- 读取：`get(question, scope_key)` 先清过期（TTL），精确匹配 canonical；未命中时用签名相同（同 scope）的条目做余弦相似度，取最高且 ≥ `threshold` 的条目作为语义命中（`exact=False`）。
- 返回的 payload 附带 `_cache: {matched_question, hits, exact}`，`CopilotService` 将其转换成 `CopilotResponse(cached=True, usage.cache_hit=True)`。
- 测试用假时钟覆盖 TTL 过期与 LRU 淘汰；用不同 `scope` 验证 `analyst|华东` 不会命中 `manager|ALL` 或 `analyst|华南`；用 `2026年Q4` 验证实体签名不同不会误命中。

## 7. 动作审批与审计

- 解析：`parse_action_request(question)` 仅当同时存在订单号与明确处置动词时返回 `ActionRequest`；支持 `coupon_compensation` / `refund` / `create_ticket`；金额支持 `50 元` 或「补偿 50」回退。
- 校验（`prepare_action`）：
  - 角色：`analyst` 拒绝（`action_role_forbidden`）；
  - 订单：`order_lookup` 带行级权限；不存在或不在可见区域 → `order_not_found_or_out_of_scope`；
  - 补偿：金额缺失 `action_missing_amount`；超 `action_max_cny` → `action_exceeds_limit`；
  - 退款：已取消/实付 0 → `order_not_refundable`；超过实付 → `refund_exceeds_paid`；
  - 风险：金额 > `action_high_risk_cny` 标 `high`，其余 `normal`（所有写操作都需审批）。
- 幂等（`ActionStore`）：
  - `reserve`：先查 `action_id` 主键；若是补偿/退款，再查同订单同类型、状态在 `pending_approval/approved/executed`、且 `created_ts >= now - cooldown_days*86400` 的记录；命中返回已有记录且 `created=False`（节点返回 `duplicate_action` 拒答 + warning，不新建）。
  - `decide`：只允许 `pending_approval` 记录；`mark_executed`：只允许 `approved` 记录；其余抛 `ApprovalError`（`action.approval_invalid`）。
  - `rejected` 不占用额度，可立即重新发起。
- 审计：`actions` 表字段覆盖 `action_id / thread_id / order_id / action_type / amount_cny / ticket_type / status / risk_level / reason / policy_refs / order_snapshot / idempotency_key / requested_by / approver_id / approver_role / comment / created_ts / created_at / decided_at / executed_at`。`detail()` 返回完整行供审计与 UI。

## 8. Eval Harness 与回归门禁

- **Schema**（`eval/schema.py`）：`EvalSuite → EvalCase → EvalTurn → Expect`；校验用例 id 唯一、单轮需要 `question + expect`、多轮需要非空 `turns`、`repeat ∈ [1,5]`；加载失败抛 `SuiteNotFoundError`（`eval.suite_not_found` / `eval.suite_invalid`）。
- **执行**（`eval/runner.py`）：逐用例调用 `CopilotService.ask`，用 `snapshot(thread_id)` 读取内部状态以校验 `numbers_traceable`；对每轮产出 `TurnOutcome`（路由、状态、SQL/结果、引用、动作、耗时、token、成本、逐项 checks）。文本 `must_include` / `must_not_include` 对空白不敏感（真实模型常省略中英文间空格）。
- **聚合**（`aggregate_metrics`）：按 `expect` 分组计算各维度通过率；延迟用线性插值分位数（p50/p95）；`cache_hit_rate = cached 轮次 / 总轮次`。
- **报告**：`write_report` 写出 `eval_report.json`（机器可读）与 `EVAL_REPORT.md`（指标表、分类通过率、失败用例断言明细、用例明细表）。
- **门禁**（`eval/gate.py`）：`GATED_METRICS` 9 项同时受阈值与 baseline 约束（`tolerance` 可放宽）；`p95_latency_ms` / `avg_latency_ms` 与 `total_cost_cny` 作为上限检查；失败抛 `GateFailedError` 并携带 `details`。
- **隔离**：`isolated_eval_service(settings)` 复制 `Settings` 并把 `state_dir` 改到 `tempfile.mkdtemp()`，评测结束 `close()` 并删除临时目录；`copilot eval` 默认使用它，避免历史审批/幂等窗口/缓存污染，也避免把评测行为写入业务状态库。

## 9. 关键取舍

| 决策 | 取舍 | 理由 |
| :-- | :-- | :-- |
| 语义层确定性构造 SQL，而非 LLM 直出 | 牺牲部分开放查询自由度 | 换取口径一致、可校验、可防注入；开放分析需求可扩展 `definitions.json` |
| 离线 HashEmbedder 而非预训练向量 | 语义召回弱于 bge-m3 | 零依赖、离线可测、确定性；接口可无缝换真 embedding（缓存阈值 0.97 面向真实模型） |
| 规则 Critic + 可选 LLM Critic | 规则 Critic 语义理解有限 | 规则兜底保证离线可用，真实模型下由 LLM 复核语义 groundedness |
| 动作全部 HITL 审批 | 演示体验需要多一步 resume | 写操作不可逆，审批 + 幂等 + 审计是生产底线；可用 `auto_approve` 仅作演示/评测 |
| SQLite Checkpointer / ActionStore / Cache | 单机而非分布式 | 单进程演示/评测足够，且能真实演示持久化与跨进程 resume；接口可替换为 Postgres |
| 自研轻量 Trace | 非 OpenTelemetry 标准 | 无外部依赖、JSONL 便于测试断言；span 字段设计对齐 OTel 子集，可平滑迁移 |

## 10. 生产化演进建议

1. **存储**：Checkpointer / Actions / Cache 迁到 Postgres（LangGraph 官方支持 Postgres checkpointer），动作表加乐观锁与唯一约束（`order_id, action_type, active` 部分唯一索引）。
2. **权限**：接入企业 SSO，`UserContext.regions` 来自组织架构与数据权限中心；SQL Guard 的 RLS 从「区域」扩展为多租户 + 行列权限。
3. **模型**：接入 bge-m3 等真实向量模型；规划/回答/评审分模型路由；语义缓存阈值与 embedding 一起重新标定。
4. **评测**：黄金集按业务线拆分套件，接入线上抽样回放与每日定时门禁；报告推送到看板。
5. **可观测**：Trace 导出到 OTLP；增加 Prometheus 指标（路由分布、P95、缓存命中率、审批时长、熔断次数）。
