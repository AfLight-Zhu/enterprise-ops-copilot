"""示例 2：混合问题（数据分析 + 政策依据）LangGraph 并行分支 → 汇聚 → 引用溯源。

运行：python examples/02_hybrid_policy.py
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
    question = "2026年Q3 华东区各品类的退款率排名，最高的品类是哪个？另外生鲜类商品签收后 48 小时还能无理由退货吗？"
    with CopilotService(settings) as svc:
        resp = svc.ask(question, analyst, use_cache=False)
        print("路由：", resp.route, "| Critic：", resp.critic)
        print(resp.answer)
        print("\n引用片段：")
        for c in resp.citations:
            print(f"  - [{c.chunk_id}] 《{c.title}》 {c.section}  score={c.score}")
        spans = svc.trace(resp.run_id)
        print("\n执行轨迹：", " → ".join(s["name"] for s in spans))


if __name__ == "__main__":
    main()
