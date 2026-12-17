"""政策文档加载与按章节语义切分。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ..errors import CorpusNotFoundError


@dataclass(frozen=True)
class PolicyChunk:
    doc_id: str
    chunk_id: str
    title: str
    section: str
    text: str
    index: int


def _parse_sections(text: str) -> tuple[str, list[tuple[str, str]]]:
    title = ""
    sections: list[tuple[str, str]] = []
    current_title = ""
    buf: list[str] = []

    def flush() -> None:
        if current_title or buf:
            body = "\n".join(line.rstrip() for line in buf).strip()
            if body or current_title:
                sections.append((current_title, body))

    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("# ") and not title:
            title = line[2:].strip()
            continue
        if line.startswith("## "):
            flush()
            current_title = line[3:].strip()
            buf = []
            continue
        buf.append(raw)
    flush()
    sections = [(s, b) for s, b in sections if b or s]
    return title or "未命名政策", sections


def chunk_markdown(doc_id: str, text: str, *, max_chars: int = 420) -> list[PolicyChunk]:
    """按 H2 章节切分，并把相邻短章节贪心合并到 max_chars 以内（同一主题保持完整）。"""
    title, sections = _parse_sections(text)
    if not sections:
        body = re.sub(r"^# .*$", "", text, flags=re.MULTILINE).strip()
        if not body:
            return []
        return [
            PolicyChunk(
                doc_id=doc_id,
                chunk_id=f"{doc_id}#0",
                title=title,
                section=title,
                text=f"{title}\n{body}"[:max_chars],
                index=0,
            )
        ]

    merged: list[tuple[str, str, list[str]]] = []  # (section_label, body, section_names)
    cur_label = ""
    cur_parts: list[str] = []
    cur_names: list[str] = []

    def cur_len() -> int:
        return len(cur_label) + sum(len(p) for p in cur_parts) + 8 * len(cur_parts)

    for sec_title, body in sections:
        piece = f"{sec_title}\n{body}" if sec_title else body
        if cur_parts and cur_len() + len(piece) > max_chars:
            merged.append((cur_label, "\n".join(cur_parts), cur_names))
            cur_label, cur_parts, cur_names = "", [], []
        if not cur_parts:
            cur_label = sec_title or title
        cur_parts.append(piece)
        if sec_title:
            cur_names.append(sec_title)
    if cur_parts:
        merged.append((cur_label, "\n".join(cur_parts), cur_names))

    chunks: list[PolicyChunk] = []
    for idx, (label, body, names) in enumerate(merged):
        full = f"《{title}》（{label}）\n{body}"
        chunks.append(
            PolicyChunk(
                doc_id=doc_id,
                chunk_id=f"{doc_id}#{idx}",
                title=title,
                section=" / ".join(names) if names else label,
                text=full,
                index=idx,
            )
        )
    return chunks


def load_policy_chunks(policy_dir: Path | str, *, max_chars: int = 420) -> list[PolicyChunk]:
    root = Path(policy_dir)
    if not root.exists() or not root.is_dir():
        raise CorpusNotFoundError(f"政策语料目录不存在：{root}")
    files = sorted(root.glob("*.md"))
    if not files:
        raise CorpusNotFoundError(f"政策语料目录为空：{root}（需要 .md 文档）")
    chunks: list[PolicyChunk] = []
    for path in files:
        doc_id = path.stem
        text = path.read_text(encoding="utf-8")
        chunks.extend(chunk_markdown(doc_id, text, max_chars=max_chars))
    if not chunks:
        raise CorpusNotFoundError("政策语料切分结果为空")
    return chunks
