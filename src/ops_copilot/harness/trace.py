"""Trace 记录器：每个 run 一条 JSONL 文件，记录节点 / 工具 / LLM / 检索的 span 与耗时。"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


class Tracer:
    """轻量、无外部依赖的 span 记录器（OpenTelemetry 风格的子集）。"""

    def __init__(self, trace_dir: Path | str, *, enabled: bool = True) -> None:
        self.trace_dir = Path(trace_dir)
        self.enabled = enabled
        self._lock = threading.Lock()

    def path_for(self, run_id: str) -> Path:
        safe = "".join(ch for ch in run_id if ch.isalnum() or ch in "-_.")[:80] or "run"
        return self.trace_dir / f"{safe}.jsonl"

    def _append(self, run_id: str, record: dict[str, Any]) -> None:
        if not self.enabled:
            return
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            with self.path_for(run_id).open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    @contextmanager
    def span(self, run_id: str, name: str, kind: str = "node", **attrs: Any) -> Iterator[dict[str, Any]]:
        """``with tracer.span(run_id, "node_name", kind="node", route=...) as ctx:``

        ``ctx["attributes"]`` 可在块内补充属性；异常会被记录并继续抛出。
        """
        ctx: dict[str, Any] = {
            "span_id": uuid.uuid4().hex[:10],
            "run_id": run_id,
            "name": name,
            "kind": kind,
            "attributes": dict(attrs),
        }
        started_wall = time.time()
        started = time.perf_counter()
        status = "ok"
        error: str | None = None
        try:
            yield ctx
        except GeneratorExit:  # pragma: no cover
            raise
        except BaseException as exc:  # noqa: BLE001
            status = "error"
            error = f"{type(exc).__name__}: {exc}"[:300]
            raise
        finally:
            record = {
                "span_id": ctx["span_id"],
                "run_id": run_id,
                "name": name,
                "kind": kind,
                "ts": started_wall,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                "status": status,
                "error": error,
                "attributes": ctx["attributes"],
            }
            self._append(run_id, record)

    # ── 读取 / 展示 ─────────────────────────────────────────
    def load(self, run_id: str) -> list[dict[str, Any]]:
        path = self.path_for(run_id)
        if not path.exists():
            return []
        spans: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                spans.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return spans

    def clear(self, run_id: str) -> None:
        path = self.path_for(run_id)
        if path.exists():
            path.unlink()


def summarize_spans(spans: list[dict[str, Any]]) -> dict[str, Any]:
    by_kind: dict[str, int] = {}
    errors = 0
    total_ms = 0.0
    for s in spans:
        by_kind[s.get("kind", "node")] = by_kind.get(s.get("kind", "node"), 0) + 1
        if s.get("status") == "error":
            errors += 1
        total_ms += float(s.get("duration_ms", 0.0))
    return {
        "spans": len(spans),
        "by_kind": by_kind,
        "errors": errors,
        "total_ms": round(total_ms, 2),
    }


def render_timeline(spans: list[dict[str, Any]], *, max_lines: int = 40) -> str:
    """把 span 列表渲染为对齐的终端时间线。"""
    if not spans:
        return "（无 Trace 记录）"
    lines = [f"{'耗时(ms)':>10}  {'类型':<8} {'状态':<5} 名称 / 属性"]
    for s in spans[:max_lines]:
        attrs = s.get("attributes") or {}
        attr_text = " ".join(f"{k}={v}" for k, v in list(attrs.items())[:4])
        suffix = f"  {attr_text}" if attr_text else ""
        err = f" ! {s.get('error')}" if s.get("error") else ""
        lines.append(
            f"{float(s.get('duration_ms', 0)):>10.2f}  {str(s.get('kind', '')):<8} "
            f"{str(s.get('status', '')):<5} {s.get('name', '')}{suffix}{err}"
        )
    if len(spans) > max_lines:
        lines.append(f"... 共 {len(spans)} 个 span（仅显示前 {max_lines} 个）")
    summary = summarize_spans(spans)
    lines.append(f"合计 {summary['spans']} 个 span，总耗时 {summary['total_ms']} ms，错误 {summary['errors']} 个")
    return "\n".join(lines)
