"""确定性自然语言 → QueryPlan 解析器（离线路径；也是真实 LLM 规划失败时的兜底）。

只识别语义层中定义的指标别名、维度别名、枚举值和时间表达；识别不到指标返回 ``None``，
由上层路由到政策问答或拒绝。所有数字/枚举最终都会被 ``SemanticLayer.build_sql`` 再次校验。
"""

from __future__ import annotations

import calendar
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta

from ..models import FilterSpec, QueryPlan
from .layer import SemanticLayer

_CN_Q = {"一": 1, "二": 2, "三": 3, "四": 4, "1": 1, "2": 2, "3": 3, "4": 4}
_DIM_ORDER_HINT = ("各", "按", "分", "每个", "不同", "哪个", "哪些")
_CN_COUNTS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn_count(token: str) -> int:
    if token.isdigit():
        return int(token)
    if token == "十":
        return 10
    if token.startswith("十") and len(token) == 2 and token[1] in _CN_COUNTS:
        return 10 + _CN_COUNTS[token[1]]
    if token.endswith("十") and len(token) == 2 and token[0] in _CN_COUNTS:
        return _CN_COUNTS[token[0]] * 10
    if len(token) == 1 and token in _CN_COUNTS:
        return _CN_COUNTS[token]
    return 1


@dataclass(frozen=True)
class TimeRange:
    start: str
    end: str
    label: str


def normalize_text(text: str) -> str:
    """全角转半角、压缩空白；小写化由匹配函数按需处理。"""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or "")).strip()


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _shift_months(day: date, months: int) -> date:
    month_index = (day.year * 12 + day.month - 1) + months
    year, month = divmod(month_index, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def extract_time_range(text: str, today: date | None = None) -> TimeRange | None:
    """从问题中识别一个时间范围（支持季度 / 年月 / 全年 / 上月 / 近 N 天等）。"""
    today = today or date.today()
    q = normalize_text(text)

    m = re.search(r"(\d{4})\s*年?\s*[Qq]\s*([1-4])", q) or re.search(r"(\d{4})\s*年\s*第?\s*([一二三四1-4])\s*季度", q)
    if m:
        year, quarter = int(m.group(1)), _CN_Q[m.group(2)]
        start_month = 3 * (quarter - 1) + 1
        start = date(year, start_month, 1)
        end = _month_end(year, start_month + 2)
        return TimeRange(start.isoformat(), end.isoformat(), f"{year}年Q{quarter}")

    m = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月", q)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            start = date(year, month, 1).isoformat()
            return TimeRange(start, _month_end(year, month).isoformat(), f"{year}年{month}月")

    m = re.search(r"(?:近|最近|过去)\s*(\d+)\s*天", q)
    if m:
        n = max(1, min(int(m.group(1)), 3650))
        return TimeRange((today - timedelta(days=n - 1)).isoformat(), today.isoformat(), f"近{n}天")

    m = re.search(r"(?:近|最近|过去)\s*(\d+)\s*周", q)
    if m:
        n = max(1, min(int(m.group(1)), 520))
        return TimeRange((today - timedelta(days=7 * n - 1)).isoformat(), today.isoformat(), f"近{7 * n}天")

    if "最近一周" in q or "近一周" in q:
        return TimeRange((today - timedelta(days=6)).isoformat(), today.isoformat(), "近7天")
    if "上个月" in q or "上月" in q:
        first_this = date(today.year, today.month, 1)
        prev = _shift_months(first_this, -1)
        prev_start = prev.isoformat()
        prev_end = _month_end(prev.year, prev.month).isoformat()
        return TimeRange(prev_start, prev_end, f"{prev.year}年{prev.month}月")
    if "本月" in q or "这个月" in q:
        start = date(today.year, today.month, 1).isoformat()
        return TimeRange(start, today.isoformat(), f"{today.year}年{today.month}月")
    if "去年" in q:
        last_year = today.year - 1
        return TimeRange(f"{last_year}-01-01", f"{last_year}-12-31", f"{last_year}年")
    if "今年" in q:
        return TimeRange(date(today.year, 1, 1).isoformat(), today.isoformat(), f"{today.year}年")

    m = re.search(r"(\d{4})\s*年(?:全年|年度)?", q)
    if m:
        year = int(m.group(1))
        end = today if year == today.year else date(year, 12, 31)
        return TimeRange(date(year, 1, 1).isoformat(), end.isoformat(), f"{year}年")
    return None


class SemanticParser:
    """规则版语义解析：指标 / 维度 / 过滤值 / 时间 / 排序 / TopN。"""

    def __init__(self, layer: SemanticLayer) -> None:
        self.layer = layer
        self._aliases = layer.alias_index()

    # ── 指标识别 ────────────────────────────────────────────
    def _find_metrics(self, q_lower: str) -> list[tuple[int, int, str, str]]:
        hits: list[tuple[int, int, str, str]] = []
        for kind, name, alias in self._aliases:
            if kind != "metric":
                continue
            a = alias.lower()
            start = 0
            while True:
                idx = q_lower.find(a, start)
                if idx < 0:
                    break
                hits.append((idx, idx + len(a), name, alias))
                start = idx + 1
        # 最长别名优先，去掉被更长匹配覆盖的区间
        hits.sort(key=lambda h: (-(h[1] - h[0]), h[0]))
        chosen: list[tuple[int, int, str, str]] = []
        for h in hits:
            if any(not (h[1] <= c[0] or h[0] >= c[1]) for c in chosen):
                continue
            chosen.append(h)
        chosen.sort(key=lambda h: h[0])
        ordered: list[tuple[int, int, str, str]] = []
        seen: set[str] = set()
        for h in chosen:
            if h[2] in seen:
                continue
            seen.add(h[2])
            ordered.append(h)
        return ordered

    def _find_dimensions(self, text_lower: str, *, allow_ticket: bool, exclude_supplier: bool = False) -> list[str]:
        found: list[tuple[int, str]] = []
        for kind, name, alias in self._aliases:
            if kind != "dimension":
                continue
            if name == "ticket_type" and not allow_ticket:
                continue
            if name == "supplier_id" and exclude_supplier:
                continue
            idx = text_lower.find(alias.lower())
            if idx >= 0:
                found.append((idx, name))
        found.sort(key=lambda x: x[0])
        out: list[str] = []
        for _, name in found:
            if name not in out:
                out.append(name)
        return out

    def _find_filter_values(self, text: str, dim_names: list[str], *, allow_ticket: bool) -> list[FilterSpec]:
        filters: list[FilterSpec] = []
        lower = text.lower()
        for dim_name in dim_names:
            d = self.layer.dimensions[dim_name]
            if d.values is None:
                continue
            if dim_name == "ticket_type" and not allow_ticket:
                continue
            hit: list[tuple[int, str]] = []
            for value in d.values:
                v_lower = value.lower()
                if value.isascii():
                    # ASCII 枚举（APP/PC）要求前后不为字母，避免误命中英文单词
                    m = re.search(rf"(?<![a-z]){re.escape(v_lower)}(?![a-z])", lower)
                    if m:
                        hit.append((m.start(), value))
                else:
                    pos = text.find(value)
                    if pos >= 0:
                        hit.append((pos, value))
            if hit:
                hit.sort()
                values: list[str] = []
                for _, value in hit:
                    if value not in values:
                        values.append(value)
                filters.append(FilterSpec(dimension=dim_name, values=values))
        return filters

    # ── 主入口 ──────────────────────────────────────────────
    def parse(
        self,
        question: str,
        *,
        today: date | None = None,
        previous_plan: QueryPlan | dict | None = None,
    ) -> QueryPlan | None:
        q = normalize_text(question)
        q_lower = q.lower()
        metric_hits = self._find_metrics(q_lower)
        if not metric_hits:
            if previous_plan is not None:
                return self._followup(q, today=today, previous_plan=previous_plan)
            return None
        plan = self._build_plan(question, q, metric_hits, today=today)
        if previous_plan is not None and self._looks_like_followup(q):
            return self._merge_with_previous(plan, q, previous_plan)
        return plan

    @staticmethod
    def _looks_like_followup(q: str) -> bool:
        cues = ("那", "换成", "再看", "同样", "其中", "只看", "改为", "呢")
        return len(q) <= 40 and any(cue in q for cue in cues)

    def _merge_with_previous(self, plan: QueryPlan, q: str, previous_plan: QueryPlan | dict) -> QueryPlan:
        """带新指标词的追问：沿用上一轮的时间 / 维度 / 过滤，仅覆盖本轮明确提到的部分。"""
        prev = previous_plan if isinstance(previous_plan, QueryPlan) else QueryPlan.model_validate(previous_plan)
        merged_filters = {f.dimension: f for f in prev.filters}
        for f in plan.filters:
            merged_filters[f.dimension] = f
        start, end, label = plan.start_date, plan.end_date, plan.time_label
        if start is None:
            start, end, label = prev.start_date, prev.end_date, prev.time_label
        dims = list(plan.dimensions) if plan.dimensions else list(prev.dimensions)
        order_by = plan.order_by
        order_dir = plan.order_dir
        limit = plan.limit
        if order_by is None and prev.order_by is not None:
            order_by = prev.order_by
            order_dir = prev.order_dir
            limit = prev.limit
        return QueryPlan(
            metrics=list(plan.metrics),
            dimensions=dims,
            filters=list(merged_filters.values()),
            start_date=start,
            end_date=end,
            time_label=label,
            order_by=order_by,
            order_dir=order_dir,
            limit=limit,
        )

    def _build_plan(
        self,
        question: str,
        q: str,
        metric_hits: list[tuple[int, int, str, str]],
        *,
        today: date | None,
    ) -> QueryPlan:
        q_lower = q.lower()
        metrics = [h[2] for h in metric_hits]
        allow_ticket = any(self.layer.metrics[m].table == "tickets" for m in metrics)

        # 去掉指标别名与时间短语后再识别维度和过滤值，避免 "退款率" 中的字干扰
        cleaned = list(q)
        spans: list[tuple[int, int]] = [(h[0], h[1]) for h in metric_hits]
        time_range = extract_time_range(q, today)
        if time_range:
            spans.extend(self._time_spans(q))
        for start, end in sorted(spans, reverse=True):
            for i in range(start, min(end, len(cleaned))):
                cleaned[i] = " "
        cleaned_text = "".join(cleaned)
        cleaned_lower = cleaned_text.lower()

        dims = self._find_dimensions(cleaned_lower, allow_ticket=allow_ticket)
        filter_dims = ["region", "province", "category", "channel"] + (["ticket_type"] if allow_ticket else [])
        filters = self._find_filter_values(cleaned_text, filter_dims, allow_ticket=allow_ticket)

        order_dir: str | None = None
        if re.search(r"最低|最少|垫底|倒数|最差|最小", q):
            order_dir = "ASC"
        elif re.search(r"最高|最多|最大|第一|居首|最严重", q) or re.search(
            r"(?:top|排名前|前)\s*[0-9一二两三四五六七八九十]+", q_lower
        ):
            order_dir = "DESC"
        limit: int | None = None
        if order_dir:
            m = re.search(r"(?:top|排名前|前)\s*([0-9一二两三四五六七八九十]+)", q_lower) or re.search(
                r"(?:最高的?|最低的?|最多的?|最少的?|最大的?|最小的?)\s*([0-9一二两三四五六七八九十]+)",
                q_lower,
            )
            limit = _cn_count(m.group(1)) if m else 1
            limit = max(1, min(limit, 50))

        return QueryPlan(
            metrics=metrics,
            dimensions=dims,
            filters=filters,
            start_date=time_range.start if time_range else None,
            end_date=time_range.end if time_range else None,
            time_label=time_range.label if time_range else None,
            order_by=metrics[0] if order_dir else None,
            order_dir="ASC" if order_dir == "ASC" else "DESC",
            limit=limit,
        )

    def _time_spans(self, q: str) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        patterns = [
            r"\d{4}\s*年?\s*[Qq]\s*[1-4]",
            r"\d{4}\s*年\s*第?\s*[一二三四1-4]\s*季度",
            r"\d{4}\s*年\s*\d{1,2}\s*月(?:份)?",
            r"(?:近|最近|过去)\s*\d+\s*(?:天|周)",
            r"上个月|上月|本月|这个月|去年|今年",
            r"\d{4}\s*年(?:全年|年度)?",
        ]
        for pattern in patterns:
            for m in re.finditer(pattern, q):
                spans.append((m.start(), m.end()))
        return spans

    def _followup(self, q: str, *, today: date | None, previous_plan: QueryPlan | dict) -> QueryPlan | None:
        """多轮追问：没有指标词时复用上一轮计划，仅替换新出现的过滤值 / 时间 / 维度。"""
        prev = previous_plan if isinstance(previous_plan, QueryPlan) else QueryPlan.model_validate(previous_plan)
        cues = ("那", "换成", "再看", "同样", "其中", "只看", "改为", "呢")
        if not any(cue in q for cue in cues) and len(q) > 16:
            return None
        allow_ticket = any(self.layer.metrics[m].table == "tickets" for m in prev.metrics)
        filter_dims = ["region", "province", "category", "channel"] + (["ticket_type"] if allow_ticket else [])
        new_filters = self._find_filter_values(q, filter_dims, allow_ticket=allow_ticket)
        new_time = extract_time_range(q, today)
        new_dims = self._find_dimensions(q.lower(), allow_ticket=allow_ticket)
        if not new_filters and not new_time and not new_dims:
            return None
        filters = {f.dimension: f for f in prev.filters}
        for f in new_filters:
            filters[f.dimension] = f
        dims = list(prev.dimensions)
        for d in new_dims:
            if d not in dims:
                dims.append(d)
        start, end, label = prev.start_date, prev.end_date, prev.time_label
        if new_time:
            start, end, label = new_time.start, new_time.end, new_time.label
        return QueryPlan(
            metrics=list(prev.metrics),
            dimensions=dims,
            filters=list(filters.values()),
            start_date=start,
            end_date=end,
            time_label=label,
            order_by=prev.order_by or prev.metrics[0],
            order_dir=prev.order_dir,
            limit=prev.limit,
        )
