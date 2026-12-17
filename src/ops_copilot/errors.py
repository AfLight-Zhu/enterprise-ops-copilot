"""类型化异常体系：所有异常带稳定的错误码（code）与可序列化的详情。

错误码约定：
- ``config.*``      配置 / 环境校验失败（启动即失败）
- ``warehouse.*``   数仓文件缺失、生成失败、查询超时 / 执行失败
- ``semantic.*``    语义层解析失败（未知指标 / 维度 / 非法参数）
- ``sql_guard.*``   SQL 安全守卫拦截（注入、越权、超限）
- ``harness.*``     运行时资源约束（预算、熔断、工具调用失败、超时）
- ``llm.*``         模型调用失败（超时、响应不可解析、未配置）
- ``action.*``      写操作策略拦截 / 审批非法 / 幂等冲突
- ``retrieval.*``   检索语料缺失、索引异常
- ``eval.*``        评测套件 / 基线 / 门禁异常
- ``graph.*``       工作流执行异常（无待审批、节点异常）
"""

from __future__ import annotations

from typing import Any


class OpsCopilotError(Exception):
    """项目内所有业务异常的基类。"""

    code: str = "ops.error"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details: dict[str, Any] = details or {}
        if code is not None:
            self.code = code

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}

    def __str__(self) -> str:  # pragma: no cover - 简单转发
        return f"[{self.code}] {self.message}"


class ConfigError(OpsCopilotError):
    code = "config.invalid"


class WarehouseError(OpsCopilotError):
    code = "warehouse.error"


class WarehouseNotReadyError(WarehouseError):
    code = "warehouse.not_ready"


class WarehouseGenerationError(WarehouseError):
    code = "warehouse.generation_failed"


class QueryExecutionError(WarehouseError):
    code = "warehouse.query_failed"


class QueryTimeoutError(WarehouseError):
    code = "warehouse.query_timeout"


class SemanticError(OpsCopilotError):
    code = "semantic.error"


class UnknownMetricError(SemanticError):
    code = "semantic.unknown_metric"


class UnknownDimensionError(SemanticError):
    code = "semantic.unknown_dimension"


class SemanticValidationError(SemanticError):
    code = "semantic.invalid_query"


class SqlGuardError(OpsCopilotError):
    code = "sql_guard.rejected"

    def __init__(self, message: str, *, reason: str = "unsafe_sql", details: dict[str, Any] | None = None) -> None:
        merged = dict(details or {})
        merged.setdefault("reason", reason)
        super().__init__(message, details=merged, code=f"sql_guard.{reason}")
        self.reason = reason


class HarnessError(OpsCopilotError):
    code = "harness.error"


class BudgetExceededError(HarnessError):
    code = "harness.budget_exceeded"


class ToolExecutionError(HarnessError):
    code = "harness.tool_failed"


class ToolTimeoutError(HarnessError):
    code = "harness.tool_timeout"


class CircuitOpenError(HarnessError):
    code = "harness.circuit_open"


class LLMError(OpsCopilotError):
    code = "llm.error"


class LLMConfigError(LLMError):
    code = "llm.not_configured"


class LLMResponseError(LLMError):
    code = "llm.bad_response"


class RetrievalError(OpsCopilotError):
    code = "retrieval.error"


class CorpusNotFoundError(RetrievalError):
    code = "retrieval.corpus_missing"


class ActionError(OpsCopilotError):
    code = "action.error"


class ActionPolicyError(ActionError):
    code = "action.policy_rejected"


class ApprovalError(ActionError):
    code = "action.approval_invalid"


class EvalHarnessError(OpsCopilotError):
    code = "eval.error"


class SuiteNotFoundError(EvalHarnessError):
    code = "eval.suite_not_found"


class GateFailedError(EvalHarnessError):
    code = "eval.gate_failed"


class GraphError(OpsCopilotError):
    code = "graph.error"


class NoPendingApprovalError(GraphError):
    code = "graph.no_pending_approval"
