# Changelog

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [SemVer](https://semver.org/lang/zh-CN/)。

## [0.1.0] - 2026-12-17

首个可运行版本：企业级「经营分析与售后处置 Agent」参考实现，LangGraph 编排 + Agent/Eval Harness + 千万级 DuckDB 数仓 + 混合检索 + 语义缓存 + HITL 审批与幂等审计 + DeepSeek 接入。

### Added

- **LangGraph 工作流（14 节点）**：`triage` 意图路由到 `analytics`（Text-to-SQL）/ `policy`（制度问答）/ `hybrid`（并行 Fork-Join 数据+制度）/ `action`（写动作审批），`critic` 自检 + 有界修订，`finalize` 收口；`SqliteSaver` 持久化检查点，支持 `interrupt()` / `Command(resume=...)` 人工审批与多轮上下文继承（`thread_id`）。
- **语义层与 SQL 安全**：`semantic/definitions.json` 定义 9 个指标 / 7 个维度；解析器支持季度、月份、近 N 天、显式区间、区域与品类过滤、排序、TopN、追问继承；`SqlGuard` 强制单条只读 `SELECT`、表/列白名单、禁止 `SELECT *`（`COUNT(*)` 除外）、子查询/CTE/UNION/表函数、注释与多语句，并注入行级安全 `alias.region IN (...)` 与行数上限。
- **千万级数仓**：DuckDB 列式 parquet，`demo`（5 万订单 / 2 千工单）与 `large`（1000 万订单 / 50 万工单，约 158 MB，约 8 秒生成）两档 profile；自动初始化与 `generate-warehouse` 子命令。
- **混合检索**：政策语料 12 篇 / 16 chunk；BM25（中文单字 + 英文数字词）+ 512 维哈希向量 + RRF 融合 + 启发式重排；确定性答案按句抽取并附 `[chunk_id]` 引用。
- **Harness 运行时**：运行预算（步数 / 工具调用 / tokens / 成本 / 墙钟）、`ToolRegistry`（超时、指数退避重试、熔断器）、`ContextCompactor`、`Tracer`（JSONL span 与时间线渲染）、输入护栏（PII 脱敏、注入检测、不可信文本筛查、动作风险分级、错误脱敏）；LLM 调用失败自动降级到确定性答案并记录 warnings。
- **语义缓存**：NFKC 规范化 + 同义词 + 去语气词，精确命中 + 向量余弦相似（阈值默认 0.97），按 `role | regions` 隔离，SQLite 持久化、TTL 与 LRU 淘汰。
- **写动作与审计**：动作解析（订单号、动作类型、金额）、身份确定性 `action_id`、30 天频控、状态机 `pending_approval → approved/rejected → executed`、幂等与 SQLite 审计（`data/state/actions.sqlite`），越权/超限/重复/不可退等拒答码。
- **Eval Harness 与门禁**：golden 套件 35 用例 / 37 轮（analytics / policy / hybrid / action / safety / multiturn），指标含通过率、路由准确率、拒答准确率、SQL 执行率、引用忠实度、数值可溯性、动作守卫准确率、延迟分位、tokens 与成本；输出 `eval_report.json` 与 `EVAL_REPORT.md`；基线比较、容差与 `GateFailedError`（退出码 1）；`isolated_eval_service` 隔离评测状态。
- **CLI 与 HTTP 服务**：`ops-copilot` 子命令 `self-check / generate-warehouse / ask / resume / eval / benchmark / serve`；`serve` 提供内嵌调试台与 `/api/ask`、`/api/resume`、`/api/health`、`/api/stats`、`/api/actions`、`/api/trace`。
- **真实模型接入**：DeepSeek（OpenAI 兼容接口）用于查询规划、SQL 摘要、政策回答、混合综合与 Critic，离线模式零依赖可复现。
- **测试与质量**：120 项 pytest 用例（语义层/守卫/检索/缓存/Harness/动作/图与服务/评测与 CLI/HTTP）、ruff 全通过、GitHub Actions CI。
- **文档与资产**：`README.md`、`docs/ARCHITECTURE.md`、`docs/QUICKSTART.md`、`docs/TROUBLESHOOTING.md`、四张 SVG 图（架构、工作流、基准延迟、评测记分卡）、4 个可执行示例。

### Measured

- 千万级数仓基准（7 类问题 × 3 轮）：平均 77 ms、P50 83 ms、P95 135 ms、错误 0；语义缓存探针 105 ms → 3 ms（约 35×）。
- 离线 golden 评测：35/35 通过，全指标 1.0，P95 154 ms，0 tokens / ¥0。
- 真实 DeepSeek golden 评测：35/35 通过，平均 1.51 s/轮、P95 4.12 s，57,657 tokens，¥0.1587。
