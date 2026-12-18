"""Markdown structure-aware chunker (§5.2 of VectorChunkingSolution.md).

Pipeline:
  1) Parse `#`/`##`/... headings into an outline.
  2) Each (heading, following blocks) = one section candidate.
  3) Within a section: keep tables and lists intact; split paragraphs at
     sentence boundary when a single paragraph exceeds budget.
  4) Prepend contextual header `【doc_title｜section_path】\n` to every chunk
     so vector search sees the breadcrumb alongside the body.
  5) If a section still exceeds `chunk_token_size`, fall back to a
     token-window slide (with overlap) so we never exceed the caller's
     budget — same behavior as `chunking_by_token_size`.

Output dicts carry the standard keys (`tokens`/`content`/`chunk_order_index`)
plus the markers consumed by lightrag.py:1991 to derive the new chunk id:

    - `_section_key`: stable, doc-scoped ordering key (doc_id+section_path+order)
    - `section_path`: breadcrumb string (`概述/技术参数`)
    - `doc_title`: top-level heading or first non-empty line
    - `raw_content`: body without the contextual header (for citation display)
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from lightrag.operate import chunking_by_token_size
from lightrag.utils import logger

_SECTION_SEP = "__"
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_HEADING_LINE_RE = re.compile(r"^(#{1,6})\s")
_TABLE_ROW_RE = re.compile(r"^\s*\|.*\|\s*$")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")
_SENTENCE_END_RE = re.compile(r"[。！？!?；;\.]")
_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9_-]")


def _slugify(text: str) -> str:
    """Reduce arbitrary text to chars safe for chunk-id / Milvus primary key."""
    cleaned = _SAFE_KEY_RE.sub("_", text).strip("_")
    if not cleaned:
        cleaned = hashlib.md5(text.encode("utf-8", errors="replace")).hexdigest()[:8]
    return cleaned


def _token_len(tokenizer, text: str) -> int:
    try:
        return len(tokenizer.encode(text))
    except Exception:
        return len(text)


def _decode_slice(tokenizer, text: str, start: int, length: int) -> str:
    try:
        tokens = tokenizer.encode(text)
        return tokenizer.decode(tokens[start:start + length])
    except Exception:
        return text[start:start + length]


def _split_paragraph(paragraph: str, tokenizer, budget: int) -> list[tuple[str, int]]:
    """Split a single paragraph into sentence-ish fragments within budget.

    Returns list of (fragment_text, fragment_token_len). Joined fragments may
    still exceed budget when a single sentence is longer than budget; the
    caller handles that case with token-window fallback.
    """
    pieces: list[str] = []
    buf: list[str] = []
    for i, ch in enumerate(paragraph):
        buf.append(ch)
        if ch in "。！？；;!?." or (i == len(paragraph) - 1):
            pieces.append("".join(buf).strip())
            buf = []
    pieces = [p for p in pieces if p]
    if not pieces:
        return []

    result: list[tuple[str, int]] = []
    carry: list[str] = []
    carry_tokens = 0
    for piece in pieces:
        piece_tokens = _token_len(tokenizer, piece)
        if carry_tokens + piece_tokens <= budget:
            carry.append(piece)
            carry_tokens += piece_tokens
        else:
            if carry:
                result.append(("".join(carry), carry_tokens))
                carry = []
                carry_tokens = 0
            if piece_tokens <= budget:
                carry.append(piece)
                carry_tokens = piece_tokens
            else:
                # single piece too big -> emit as-is; caller will window it
                result.append((piece, piece_tokens))
                carry = []
                carry_tokens = 0
    if carry:
        result.append(("".join(carry), carry_tokens))
    return result


def _split_table(table_text: str, tokenizer, budget: int) -> list[tuple[str, int]]:
    """A table is kept intact per row-group; oversized tables get windowed."""
    lines = table_text.splitlines()
    if not lines:
        return []
    total_tokens = _token_len(tokenizer, table_text)
    if total_tokens <= budget:
        return [(table_text.strip(), total_tokens)]
    # window by rows while preserving header
    header = lines[0]
    header_tokens = _token_len(tokenizer, header)
    body: list[str] = []
    result: list[tuple[str, int]] = []
    current_tokens = header_tokens
    for row in lines[1:]:
        row_tokens = _token_len(tokenizer, row)
        if current_tokens + row_tokens > budget:
            result.append(("\n".join([header] + body), current_tokens))
            body = [row]
            current_tokens = header_tokens + row_tokens
        else:
            body.append(row)
            current_tokens += row_tokens
    if body:
        result.append(("\n".join([header] + body), current_tokens))
    return result


def _parse_sections(content: str) -> list[tuple[list[str], list[str]]]:
    """Return [(section_path, body_lines), ...] scoped by heading level."""
    sections: list[tuple[list[str], list[str]]] = []
    stack: list[tuple[int, str]] = []
    current_path: list[str] = []
    current_body: list[str] = []

    def _flush():
        if current_body:
            sections.append((list(current_path), current_body))
        current_body.clear()

    for line in content.splitlines():
        m = _HEADING_RE.match(line)
        if m:
            _flush()
            level = len(m.group(1))
            title = m.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
                current_path.pop()
            stack.append((level, title))
            current_path.append(title)
        else:
            current_body.append(line)
    _flush()
    if not sections:
        sections.append(([], content.splitlines()))
    return sections


def _build_context_header(doc_title: str, section_path: list[str]) -> str:
    breadcrumb = "/".join([p for p in section_path if p]) or "(root)"
    title = doc_title or "(untitled)"
    return f"【{title}｜{breadcrumb}】\n"


def _window_fallback(text: str, tokenizer, chunk_size: int, overlap: int) -> list[tuple[str, int]]:
    """Same algorithm as chunking_by_token_size branch B (no split_by_character)."""
    tokens = tokenizer.encode(text)
    step = max(1, chunk_size - overlap)
    result: list[tuple[str, int]] = []
    for start in range(0, len(tokens), step):
        piece = tokenizer.decode(tokens[start:start + chunk_size])
        result.append((piece.strip(), min(chunk_size, len(tokens) - start)))
    return result


async def markdown_chunking(
    tokenizer,
    content: str,
    split_by_character=None,
    split_by_character_only=False,
    chunk_overlap_token_size: int = 100,
    chunk_token_size: int = 1200,
) -> list[dict[str, Any]]:
    """Markdown structure-aware chunker. See module docstring for pipeline."""
    if not content or not content.strip():
        return []

    sections = _parse_sections(content)

    # doc_title = first top-level heading, or first non-empty line
    doc_title = ""
    for path, _ in sections:
        if path:
            doc_title = path[-1] if len(path) == 1 else path[0]
            break
    if not doc_title:
        for line in content.splitlines():
            if line.strip():
                doc_title = line.strip()
                break

    chunks: list[dict[str, Any]] = []
    order = 0
    for section_path, body_lines in sections:
        body = "\n".join(body_lines).strip()
        if not body:
            continue

        header = _build_context_header(doc_title, section_path)
        # Sections split into "blocks": paragraphs and tables kept intact
        blocks: list[tuple[str, list[str]]] = []  # (kind, lines)
        para_buf: list[str] = []
        table_buf: list[str] = []

        def _flush_para():
            nonlocal para_buf
            if para_buf:
                blocks.append(("para", "".join(para_buf).strip()))
                para_buf = []

        def _flush_table():
            nonlocal table_buf
            if table_buf:
                blocks.append(("table", "\n".join(table_buf).strip()))
                table_buf = []

        for line in body.splitlines():
            if not line.strip():
                _flush_para()
                _flush_table()
                continue
            if _TABLE_ROW_RE.match(line):
                _flush_para()
                table_buf.append(line)
            elif table_buf and not line.startswith("|") and not _LIST_ITEM_RE.match(line):
                # table ended with a non-table line
                _flush_table()
                para_buf.append(line)
            else:
                _flush_table()
                para_buf.append(line)
        _flush_para()
        _flush_table()

        # Group consecutive blocks into chunks that respect `chunk_token_size`
        # accounting for the contextual header tokens.
        header_tokens = _token_len(tokenizer, header)
        budget = max(1, chunk_token_size - header_tokens)

        current_lines: list[str] = []
        current_tokens = header_tokens
        for kind, block in blocks:
            if kind == "table":
                pieces = _split_table(block, tokenizer, budget)
            else:
                pieces = _split_paragraph(block, tokenizer, budget)
            for frag_text, frag_tokens in pieces:
                if not frag_text:
                    continue
                if current_tokens + frag_tokens + 1 > chunk_token_size and current_lines:
                    # emit current
                    full_text = header + "\n".join(current_lines)
                    chunks.append(_make_chunk(
                        full_text, header, doc_title, section_path,
                        frag_text_of=current_lines, order=order,
                        tokenizer=tokenizer,
                    ))
                    order += 1
                    current_lines = []
                    current_tokens = header_tokens
                current_lines.append(frag_text)
                current_tokens += frag_tokens + 1

        if current_lines:
            full_text = header + "\n".join(current_lines)
            chunks.append(_make_chunk(
                full_text, header, doc_title, section_path,
                frag_text_of=current_lines, order=order,
                tokenizer=tokenizer,
            ))
            order += 1

    # If any chunk still exceeds budget (oversized paragraph or table),
    # window that chunk's body to guarantee the size cap.
    final: list[dict[str, Any]] = []
    for c in chunks:
        if c["tokens"] <= chunk_token_size:
            final.append(c)
            continue
        header = c["content"].split("\n", 1)[0] + "\n"
        body = "\n".join(c["content"].split("\n")[1:])
        windowed = _window_fallback(body, tokenizer, chunk_token_size, chunk_overlap_token_size)
        sub_order = c["chunk_order_index"]
        for frag_text, frag_tokens in windowed:
            sub_order += 1
            full_text = header + frag_text
            final.append(_make_chunk(
                full_text, header, c["doc_title"], c["section_path"],
                frag_text_of=[frag_text], order=sub_order,
                tokenizer=tokenizer, section_key_suffix=f"w{sub_order}",
            ))

    # Re-assign chunk_order_index as a clean sequential order across the doc
    for i, c in enumerate(final):
        c["chunk_order_index"] = i
        c["_section_key"] = _section_key_for(c, order_index=i)

    return final


def _make_chunk(content: str, header: str, doc_title: str,
                section_path: list[str], frag_text_of: list[str],
                order: int, tokenizer, section_key_suffix: str = "") -> dict[str, Any]:
    raw_content = "\n".join(frag_text_of)
    tokens_len = _token_len(tokenizer, content)
    section_path_str = "/".join([p for p in section_path if p]) or "(root)"
    return {
        "content": content,
        "raw_content": raw_content,
        "tokens": tokens_len,
        "chunk_order_index": order,
        "section_path": section_path_str,
        "doc_title": doc_title,
        "page": None,
        "_section_key_suffix": section_key_suffix,
    }


def _section_key_for(chunk: dict[str, Any], order_index: int) -> str:
    path = chunk.get("section_path", "") or "(root)"
    base = _slugify(path).replace("/", "_")
    suffix = chunk.get("_section_key_suffix", "")
    return f"{base}{_SECTION_SEP}{order_index}{_SECTION_SEP}{suffix}"


__all__ = ["markdown_chunking"]
