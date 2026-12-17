"""enterprise-ops-copilot：企业级经营分析与售后处置 Agent。

分层：config / errors / models → warehouse / semantic / sql / retrieval →
harness（运行时、缓存、护栏、Trace、评测）→ graph（LangGraph 工作流）→ api / cli。
"""

from __future__ import annotations

__version__ = "0.1.0"
__all__ = ["__version__"]
