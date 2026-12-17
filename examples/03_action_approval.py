"""示例 3：写操作人工审批（LangGraph interrupt/resume）+ 幂等 + 审计。

运行：python examples/03_action_approval.py
演示流程：
1. operator 发起 50 元优惠券补偿 → 被 interrupt 挂起（pending_approval），不产生任何写操作；
2. manager 审批通过 → 执行并写入 SQLite 审计；
3. 同一订单再次申请补偿 → 命中幂等 / 30 天频次约束，返回已有动作；
4. 300 元补偿被驳回 → 标记 rejected，不执行。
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
    operator = UserContext(user_id="demo-operator", role="operator")
    manager = UserContext(user_id="demo-manager", role="manager")
    with CopilotService(settings) as svc:
        pending = svc.ask("给订单 100000010 补偿 50 元优惠券", operator)
        print("① 发起：", pending.status, "| action:", pending.action.action_id, pending.action.status)
        print("   ", pending.answer.splitlines()[0])

        if pending.status == "pending_approval":
            approved = svc.resume(pending.thread_id, approved=True, approver=manager, comment="符合补偿规范")
            status = approved.action.status if approved.action else "?"
            print("② 审批通过：", status, "|", approved.answer.splitlines()[0])
        else:
            print("   （该订单此前已有处置记录）", pending.answer.splitlines()[0])

        duplicate = svc.ask("给订单 100000010 补偿 60 元优惠券", operator, auto_approve=True)
        print("③ 重复申请：refused =", duplicate.refused, "| reason =", duplicate.refusal_reason)

        pending2 = svc.ask("给订单 100000011 补偿 300 元优惠券", operator)
        if pending2.status == "pending_approval":
            rejected = svc.resume(pending2.thread_id, approved=False, approver=manager, comment="金额过高，驳回")
            status = rejected.action.status if rejected.action else "?"
            print("④ 高风险驳回：", status, "|", rejected.answer.splitlines()[0])
        else:
            print("④ 跳过（订单状态或幂等约束）：", pending2.refusal_reason or pending2.status)

        print("\n动作统计：", svc.action_stats())


if __name__ == "__main__":
    main()
