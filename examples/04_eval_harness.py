"""示例 4：Eval Harness —— 运行黄金评测集、输出指标与回归门禁结果。

运行：python examples/04_eval_harness.py [--suite golden] [--report-dir reports/eval]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from ops_copilot.config import load_settings  # noqa: E402
from ops_copilot.eval import (  # noqa: E402
    EvalRunner,
    evaluate_gate,
    isolated_eval_service,
    load_baseline,
    load_suite,
    write_report,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--suite", default="golden")
    parser.add_argument("--report-dir", default="reports/eval")
    args = parser.parse_args()

    settings = load_settings()
    suite = load_suite(ROOT / "evals" / f"{args.suite}.json")
    with isolated_eval_service(settings) as svc:
        report = EvalRunner(svc).run(suite)
    json_path, md_path = write_report(report, Path(args.report_dir))
    gate = evaluate_gate(report.metrics, load_baseline(settings.eval_baseline_path))
    print(report.summary_line())
    print("报告：", json_path, "|", md_path)
    print("门禁：", gate.summary())
    return 0 if gate.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
