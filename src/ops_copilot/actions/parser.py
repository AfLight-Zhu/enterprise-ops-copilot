"""把自然语言处置请求解析为结构化 ActionRequest（订单号 + 动作类型 + 金额 / 工单类型）。

只有同时出现明确订单号与处置动词时才识别为动作请求，避免与数据分析问题混淆。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..semantic.parser import normalize_text
from ..warehouse.schema import TICKET_TYPES

_ORDER_HINT_RE = re.compile(r"订单号?\s*[:：#]?\s*(\d{6,12})")
_ORDER_BARE_RE = re.compile(r"(?<!\d)(100\d{6})(?!\d)")
_AMOUNT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:元|块|rmb|cny)", re.IGNORECASE)
_AMOUNT_FALLBACK_RE = re.compile(r"(?:补偿|赔付|退款|退)\s*(\d+(?:\.\d+)?)(?!\d)")

_TICKET_VERBS = ("创建", "新建", "提交", "建单", "开单", "发起", "登记", "建个", "建一个")
_REFUND_WORDS = ("退款", "退钱", "退回")
_COMP_WORDS = ("补偿", "赔付", "优惠券", "发券", "补偿券", "券")


@dataclass(frozen=True)
class ActionRequest:
    action_type: str  # coupon_compensation | refund | create_ticket
    order_id: int
    amount_cny: float = 0.0
    ticket_type: str | None = None
    reason: str = ""


def find_order_id(text: str) -> int | None:
    q = normalize_text(text)
    m = _ORDER_HINT_RE.search(q)
    if m:
        return int(m.group(1))
    m = _ORDER_BARE_RE.search(q)
    return int(m.group(1)) if m else None


def parse_action_request(question: str) -> ActionRequest | None:
    """识别处置动作请求；非动作请求返回 None。"""
    q = normalize_text(question)
    order_id = find_order_id(q)
    if order_id is None:
        return None
    amount_match = _AMOUNT_RE.search(q) or _AMOUNT_FALLBACK_RE.search(q)
    amount = float(amount_match.group(1)) if amount_match else 0.0
    reason = q[:160]

    if "工单" in q and any(v in q for v in _TICKET_VERBS):
        ticket_type = next((t for t in TICKET_TYPES if t in q), "投诉")
        return ActionRequest(action_type="create_ticket", order_id=order_id, ticket_type=ticket_type, reason=reason)
    if any(w in q for w in _REFUND_WORDS):
        return ActionRequest(action_type="refund", order_id=order_id, amount_cny=amount, reason=reason)
    if any(w in q for w in _COMP_WORDS) and any(v in q for v in ("补偿", "赔付", "发", "给", "申请", "做")):
        return ActionRequest(action_type="coupon_compensation", order_id=order_id, amount_cny=amount, reason=reason)
    return None
