#!/usr/bin/env python
"""生成合成数仓：python scripts/generate_warehouse.py --profile demo|large [--force] [--json]"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from ops_copilot.config import load_settings  # noqa: E402
from ops_copilot.warehouse.generator import PROFILES, generate_warehouse  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 enterprise-ops-copilot 合成数仓")
    parser.add_argument("--profile", default="demo", choices=sorted(PROFILES))
    parser.add_argument("--rows", type=int, default=0, help="自定义订单行数（覆盖 profile）")
    parser.add_argument("--tickets", type=int, default=0, help="自定义工单行数")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--out", default=None, help="输出目录（默认配置 warehouse_dir）")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    settings = load_settings()
    out = Path(args.out) if args.out else settings.warehouse_dir
    t0 = time.perf_counter()
    if args.rows:
        rows = args.rows
        tickets = args.tickets if args.tickets else max(10, rows // 25)
        manifest = generate_warehouse(out, rows=rows, tickets=min(tickets, rows), force=args.force)
    else:
        rows, tickets = PROFILES[args.profile]
        manifest = generate_warehouse(out, rows=rows, tickets=tickets, profile=args.profile, force=args.force)
    wall = time.perf_counter() - t0
    summary = {
        "out_dir": str(out),
        "profile": manifest.get("profile") or args.profile,
        "rows": manifest.get("rows"),
        "tickets": manifest.get("tickets"),
        "files": manifest.get("files"),
        "total_bytes": manifest.get("total_bytes"),
        "total_mb": round(float(manifest.get("total_bytes") or 0) / 1024 / 1024, 2),
        "elapsed_seconds": manifest.get("elapsed_seconds"),
        "wall_seconds": round(wall, 3),
        "paid_amount_sum": manifest.get("paid_amount_sum"),
        "refund_amount_sum": manifest.get("refund_amount_sum"),
        "note": manifest.get("note"),
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(
            f"已生成 {summary['out_dir']}：{summary['rows']:,} 订单 / {summary['tickets']:,} 工单 · "
            f"{summary['total_mb']} MB · {summary['elapsed_seconds']}s"
        )
        if summary.get("note"):
            print("note:", summary["note"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
