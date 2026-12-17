"""示例 1：经营分析问数（语义层 → SQL 守卫 → DuckDB → 结果解读）+ 语义缓存命中。

运行：python examples/01_analytics_quickstart.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from ops_copilot.config import load_settings  # noqa: E402
from ops_copilot.graph import CopilotService  # noqa: E402
from ops_copilot.models import UserContext  # noqa: E402


def main() -> None:
    settings = load_settings()
    analyst = UserContext(user_id="demo-analyst", role="analyst", regions=["华东"])
    question = "2026年Q3 华东区各品类的退款率排名"
    with CopilotService(settings) as svc:
        svc.deps.cache.clear()  # 清空演示缓存，保证首次一定走完整链路
        first = svc.ask(question, analyst)
        print("=== 首次提问（完整链路） ===")
        print(first.answer)
        print("\n生成 SQL：", first.sql)
        print("用量：", first.usage.model_dump())

        second = svc.ask(question, analyst)
        print("\n=== 相同问题再次提问（语义缓存） ===")
        print(f"cached={second.cached} elapsed={second.usage.elapsed_ms:.1f}ms（首次 {first.usage.elapsed_ms:.1f}ms）")
        print("缓存统计：", svc.cache_stats())


if __name__ == "__main__":
    main()
