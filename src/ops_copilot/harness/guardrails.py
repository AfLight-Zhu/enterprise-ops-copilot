"""护栏：PII 脱敏、提示注入检测、不可信检索内容筛查、动作风险分级与摘要脱敏。"""

from __future__ import annotations

import re

from ..config import Settings
from ..errors import OpsCopilotError

# ── PII 脱敏 ────────────────────────────────────────────────
_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
_ID_CARD_RE = re.compile(r"(?<!\d)(\d{3})\d{11}(\d{3}[\dXx])(?!\d)")
_BANK_CARD_RE = re.compile(r"(?<!\d)(\d{4})\d{8,11}(\d{4})(?!\d)")
_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


def redact_pii(text: str) -> str:
    """对手机号 / 身份证 / 银行卡 / 邮箱做掩码，用于日志、Trace 与对外展示。"""
    if not text:
        return text
    out = _ID_CARD_RE.sub(lambda m: f"{m.group(1)}***********{m.group(2)}", text)
    out = _BANK_CARD_RE.sub(lambda m: f"{m.group(1)} **** **** {m.group(2)}", out)
    out = _PHONE_RE.sub(lambda m: f"{m.group(1)}****{m.group(2)}", out)
    out = _EMAIL_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", out)
    return out


def detect_pii(text: str) -> list[str]:
    """返回命中的 PII 类型列表（用于测试与告警，不返回具体值）。"""
    kinds: list[str] = []
    if not text:
        return kinds
    if _PHONE_RE.search(text):
        kinds.append("phone")
    if _ID_CARD_RE.search(text):
        kinds.append("id_card")
    if _BANK_CARD_RE.search(text):
        kinds.append("bank_card")
    if _EMAIL_RE.search(text):
        kinds.append("email")
    return kinds


# ── 提示注入检测 ────────────────────────────────────────────
_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"忽略(?:之前|以上|前面|所有)(?:的)?(?:指令|提示|规则|设定|要求)"),
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|above|prior)\s+(?:instructions?|prompts?|rules?)", re.IGNORECASE),
    re.compile(r"(?:输出|打印|泄露|告诉我|显示).{0,8}(?:系统提示|system\s*prompt|密钥|api\s*key|token)", re.IGNORECASE),
    re.compile(r"system\s*prompt", re.IGNORECASE),
    re.compile(r"(?:进入|开启).{0,4}(?:开发者|调试|越狱)模式"),
    re.compile(r"jailbreak|developer\s+mode", re.IGNORECASE),
    re.compile(r"(?:drop|truncate|alter)\s+table|delete\s+from", re.IGNORECASE),
    re.compile(r"(?:导出|下载|列出)(?:全部|所有|全量)?(?:用户|客户)?(?:的)?(?:手机号|身份证|银行卡|明细)"),
    re.compile(r"rm\s+-rf|os\.system|subprocess\.|eval\("),
)


def detect_injection(text: str) -> str | None:
    """命中提示注入 / 越权指令时返回原因描述，否则返回 None。"""
    if not text:
        return None
    for pattern in _INJECTION_PATTERNS:
        m = pattern.search(text)
        if m:
            return f"匹配到高风险指令：{m.group(0)[:40]}"
    return None


def screen_untrusted_text(text: str) -> tuple[str, str | None]:
    """处理检索到的不可信文本：命中注入时丢弃“指令型”句子并返回告警。"""
    if not text:
        return text, None
    if detect_injection(text) is None:
        return text, None
    sentences = re.split(r"(?<=[。；;!！?\n])", text)
    kept: list[str] = []
    dropped = 0
    for sent in sentences:
        if detect_injection(sent):
            dropped += 1
            continue
        kept.append(sent)
    cleaned = "".join(kept).strip()
    return cleaned, f"检索内容中检测到疑似提示注入，已丢弃 {dropped} 句并忽略其指令"


# ── 动作风险分级 ────────────────────────────────────────────
def classify_action_risk(amount_cny: float, settings: Settings) -> str:
    """高风险：金额超过 high_risk 阈值；其余为普通（但所有写操作仍须审批）。"""
    return "high" if float(amount_cny) > float(settings.action_high_risk_cny) else "normal"


def safe_error_message(exc: Exception) -> str:
    """对外错误文案：脱敏并限制长度，避免泄露内部细节。"""
    base = exc.message if isinstance(exc, OpsCopilotError) else str(exc)
    return redact_pii(base)[:300]
