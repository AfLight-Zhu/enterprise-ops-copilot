# 故障排查（Troubleshooting）

先跑 `ops-copilot self-check --json`，绝大多数问题能在输出里直接定位（数仓文件、语料文件、检查点目录、评测基线、配置校验）。

## 1. 启动即报配置错误

- 现象：`llm_api_key 不能为空或占位值` / `ConfigError`
- 原因：设置了 `OPS_LLM_PROVIDER=deepseek` 但未提供有效 `OPS_LLM_API_KEY`。
- 处理：在 `.env` 或环境变量里提供真实 Key；或改回 `OPS_LLM_PROVIDER=offline` 离线模式。`.env.example` 里是占位值，不能直接当真实配置使用。

## 2. `ModuleNotFoundError: ops_copilot`

- 原因：未安装本包，且未设置 `PYTHONPATH=src`。
- 处理：`pip install -e . --no-deps`（或 `pip install -e ".[dev]"`），或临时 `PYTHONPATH=src python -m ops_copilot ...`。
- 在 CI 或其它项目中复用：把 `enterprise-ops-copilot/src` 加入 `sys.path` 即可直接 `from ops_copilot... import ...`。

## 3. 数仓相关

| 现象 | 原因与处理 |
| --- | --- |
| `warehouse.not_ready` / 提示缺 parquet | 首次运行会自动生成 demo 数仓；若关闭了 `OPS_AUTO_INIT_WAREHOUSE`，执行 `ops-copilot generate-warehouse --profile demo` |
| 想复现千万级基准 | `ops-copilot generate-warehouse --profile large --force`（约 158 MB、8 秒）；生成后 `data/warehouse/_manifest.json` 会记录行数、金额合计与时间范围 |
| 生成大数仓很慢 / 内存高 | 生成按批流式写入；限制线程 `OPS_DUCKDB_THREADS=2`、`OPS_DUCKDB_MEMORY_LIMIT=1GB`；磁盘需预留 ~250 MB |
| `IO Error: Could not set lock on file` | 另一个进程（HTTP 服务或 DuckDB CLI）正持有写锁；停掉占用进程，或为不同任务设置不同的 `OPS_WAREHOUSE_DIR` |
| 改了数据但结果没变 | DuckDB 按文件读取；确认已 `--force` 重新生成，或删除 `data/warehouse/*.parquet` 后再生成 |
| 查询超过 15 秒被杀 | `OPS_SQL_TIMEOUT_SECONDS` 调大（默认 15s），或收窄时间范围 / 维度 |

## 4. 查询被 SQL 守卫拒绝

返回 `status=failed` 或 `error_code=sql_guard.<reason>`，`details.reason` 指明原因：

- `empty_region_scope`：当前用户没有任何可见区域（RLS 下不允许全表扫描）→ 给用户上下文补 `regions`，或以带区域权限的角色提问。
- 其它 `sql_guard.*`（多语句、注释、`SELECT *`、子查询/CTE/UNION、表白名单外对象、表函数等）：这是安全策略而非 Bug；数据查询请走语义层（自然语言），不要手写 SQL 透传。
- 行数上限：`OPS_MAX_SQL_ROWS` 默认 200，守卫会强制追加/收紧 `LIMIT`。

## 5. 制度问答没有引用 / 检索不到

- 确认 `data/policy/` 下有 `.md` 制度文档；语料缺失会报 `CorpusNotFoundError`。
- 引用格式为句末 `[chunk_id]`，评测项 `citation_faithfulness`、`citation_hit_rate` 会校验。
- 中文问法与文档用词差异大时，可在问题中使用制度里的关键词（如「退款到账时效」「大额退款」）。

## 6. 写动作（审批）相关

| 返回 / 现象 | 说明 |
| --- | --- |
| `action_role_forbidden` | 当前角色不允许发起写动作（如 `analyst`）；换 `operator` / `manager` |
| `action_missing_amount` | 问句里没写清金额，例如「给订单 100000010 补偿优惠券」→ 补上「50 元」 |
| `action_exceeds_limit` | 超过 `OPS_ACTION_MAX_CNY`（默认 500 元） |
| `duplicate_action` | 同一订单 + 动作类型 + 金额 + 工单类型 + 线程在 30 天内已申请过（含待审批/已通过/已执行）；被驳回（rejected）的不占额度 |
| `order_not_found_or_out_of_scope` | 订单不存在或不在当前用户可见区域 |
| `order_not_refundable` / `refund_exceeds_paid` | 订单状态不可退，或退款额大于实付 |
| `action.approval_forbidden` | 审批人角色无权重（需 `manager` / `admin`） |
| `graph.no_pending_approval` | 该 `thread_id` 当前没有挂起的审批；检查 `thread_id` 是否一致，或该线程已处理完毕 |

- 审批是 **interrupt/resume**：`ask` 返回 `pending_approval` 时并未产生写效果；`resume --approve` 才执行并落审计库 `data/state/actions.sqlite`。
- 想清理演示状态：停掉服务后删除 `data/state/`（包含检查点、动作审计、语义缓存与 trace；已 `.gitignore`）。

## 7. 语义缓存「没命中」或「误命中」

- 默认阈值 `OPS_CACHE_SIMILARITY_THRESHOLD=0.97`：同义改写（如「退款最多」↔「退款金额最高」）通常不会命中，属预期；规范化后完全相同（去「请问/吗/呢」、同义词归一）走精确命中。
- 离线模式用的是 512 维哈希向量（`HashEmbedder`），改写相似度约 0.93–0.94；若只想演示语义命中，可在演示中临时设为 `0.93`，**不要**用于生产默认值。
- 缓存按 `role | regions` 隔离，不同角色/区域不会共享答案；涉及写动作或拒绝类回答不入缓存。
- 想强制走实时链路：CLI 加 `--no-cache`，或在评测 / 基准中 `use_cache=False`。

## 8. 真实 DeepSeek 模式变慢 / 报错

- 延迟：全量 37 轮评测约 55 秒（平均 1.5 s/轮、P95 约 4.1 s），单次 `ask` 有 2–3 次 LLM 调用，属正常。
- 超时 / 限流：自动重试 `OPS_LLM_MAX_RETRIES`（默认 2），单次超时 `OPS_LLM_TIMEOUT_SECONDS`（默认 45 s）。
- 模型输出非法（JSON 解析失败等）：会自动降级为确定性答案并在 `warnings` 记录 `llm_plan_invalid:*` / `llm_fallback:*`，评测仍可继续。
- 预算拦截：`OPS_MAX_TOKENS_PER_RUN`（默认 12000）、`OPS_MAX_COST_PER_RUN_CNY`（默认 0.5 元，按 `OPS_PRICE_INPUT_PER_M_CNY=2`、`OPS_PRICE_OUTPUT_PER_M_CNY=8` 估算）；触达时抛出预算异常并被图捕获为告警/失败，可按合同价覆盖单价或调高预算。
- 费用：黄金集一轮约 5.8 万 tokens ≈ ¥0.16（按上述示例单价）。

## 9. 评测门禁失败（退出码 1）

- 查看 `reports/eval/EVAL_REPORT.md` 的失败断言列表（逐用例、逐 turn 的 `checks`）。
- 常见原因：真实模型偶发把「48 小时」写成「48小时」这类格式差异——评测文本断言已对空白不敏感；口径遗漏类问题在提示词中要求「回答开头写明查询口径」。
- 阈值见 `evals/baseline.json`；临时放宽可用 `--tolerance`，仅用于诊断，不要提交放水后的基线。
- 确认是有意提升后，用 `--update-baseline` 更新基线并提交。

## 10. 测试 / Lint 环境问题

- 本机装了多个 pytest 插件导致冲突：按项目约定设置 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`。
- `python -m ruff` 报模块不存在：改用独立可执行文件 `ruff check src tests examples scripts`。
- Windows 控制台中文乱码：`chcp 65001`，或设置 `PYTHONUTF8=1`；`--json` 输出请重定向到文件（UTF-8）。

## 11. HTTP 服务

- 端口占用：换 `--port`，例如 `ops-copilot serve --port 8010`。
- 服务默认只监听 `127.0.0.1`，不要直接暴露到公网；生产化需加认证、HTTPS 与限流（见 `docs/ARCHITECTURE.md` 演进建议）。
- `/api/trace` 需传 `thread_id`，只返回该线程最近一次运行；更早轨迹在 `data/state/runs/*.jsonl`。
