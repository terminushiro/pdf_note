"""横断検索。PDF本文と自分のメモを同じ入口から引く。

FTS5 で候補を広めに取り、正規化した原文で部分一致を検証してから返す。
バイグラム境界をまたぐ偽陽性はここで落ちる。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, asdict
from typing import Any

from .ngram import contains, match_expression

# 検証で落ちる分を見越して多めに候補を取る
CANDIDATE_FACTOR = 8
CANDIDATE_CAP = 500


@dataclass
class Hit:
    kind: str  # 'chunk' | 'note'
    doc_id: int
    doc_title: str
    doc_path: str
    page_no: int
    text: str
    char_start: int | None
    char_end: int | None
    bbox: tuple[float, float, float, float] | None
    score: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _bbox(row: sqlite3.Row) -> tuple[float, float, float, float] | None:
    if row["x0"] is None:
        return None
    return (row["x0"], row["y0"], row["x1"], row["y1"])


def _excerpt(text: str, query: str, width: int = 160) -> str:
    """ヒット位置を中心に切り出す。

    複数語のクエリでは全体が並んでいるとは限らないので、
    最初に見つかった語を中心に据える。
    """
    from .ngram import normalize, query_terms

    normalized = normalize(text)
    positions = [
        (normalized.find(normalize(term)), term)
        for term in query_terms(query)
    ]
    found = [(p, t) for p, t in positions if p >= 0]
    if not found:
        return text[:width].strip()
    pos, term = min(found)
    start = max(0, pos - width // 3)
    end = min(len(text), pos + len(term) + width // 2)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{text[start:end].strip()}{suffix}"


def search_chunks(
    con: sqlite3.Connection, query: str, limit: int = 20, doc_id: int | None = None
) -> list[Hit]:
    expr = match_expression(query)
    params: list[Any] = []
    if expr:
        sql = """
            SELECT c.id, c.doc_id, c.page_no, c.char_start, c.char_end,
                   c.x0, c.y0, c.x1, c.y1, c.text,
                   d.title AS doc_title, d.path AS doc_path,
                   bm25(chunks_fts) AS score
              FROM chunks_fts
              JOIN chunks    c ON c.id = chunks_fts.rowid
              JOIN documents d ON d.id = c.doc_id
             WHERE chunks_fts MATCH ?
        """
        params.append(expr)
        order = " ORDER BY score LIMIT ?"
        cap: int | None = min(CANDIDATE_CAP, limit * CANDIDATE_FACTOR)
    else:
        # 1文字のCJKクエリなど、索引に載らない場合。全走査に落ちる。
        sql = """
            SELECT c.id, c.doc_id, c.page_no, c.char_start, c.char_end,
                   c.x0, c.y0, c.x1, c.y1, c.text,
                   d.title AS doc_title, d.path AS doc_path,
                   0.0 AS score
              FROM chunks    c
              JOIN documents d ON d.id = c.doc_id
             WHERE 1=1
        """
        order = " ORDER BY c.doc_id, c.page_no, c.idx"
        cap = None
    if doc_id is not None:
        sql += " AND c.doc_id = ?"
        params.append(doc_id)
    sql += order
    if cap is not None:
        params.append(cap)

    hits: list[Hit] = []
    for row in con.execute(sql, params):
        if not contains(row["text"], query):
            continue
        hits.append(
            Hit(
                kind="chunk",
                doc_id=row["doc_id"],
                doc_title=row["doc_title"],
                doc_path=row["doc_path"],
                page_no=row["page_no"],
                text=_excerpt(row["text"], query),
                char_start=row["char_start"],
                char_end=row["char_end"],
                bbox=_bbox(row),
                score=row["score"],
            )
        )
        if len(hits) >= limit:
            break
    return hits


def search_notes(
    con: sqlite3.Connection, query: str, limit: int = 20, doc_id: int | None = None
) -> list[Hit]:
    expr = match_expression(query)
    params: list[Any] = []
    if expr:
        sql = """
            SELECT n.id, n.doc_id, n.page_no, n.char_start, n.char_end,
                   n.x0, n.y0, n.x1, n.y1, n.quote, n.body,
                   d.title AS doc_title, d.path AS doc_path,
                   bm25(notes_fts) AS score
              FROM notes_fts
              JOIN notes     n ON n.id = notes_fts.rowid
              JOIN documents d ON d.id = n.doc_id
             WHERE notes_fts MATCH ?
        """
        params.append(expr)
        order = " ORDER BY score LIMIT ?"
        cap: int | None = min(CANDIDATE_CAP, limit * CANDIDATE_FACTOR)
    else:
        sql = """
            SELECT n.id, n.doc_id, n.page_no, n.char_start, n.char_end,
                   n.x0, n.y0, n.x1, n.y1, n.quote, n.body,
                   d.title AS doc_title, d.path AS doc_path,
                   0.0 AS score
              FROM notes     n
              JOIN documents d ON d.id = n.doc_id
             WHERE 1=1
        """
        order = " ORDER BY n.doc_id, n.page_no"
        cap = None
    if doc_id is not None:
        sql += " AND n.doc_id = ?"
        params.append(doc_id)
    sql += order
    if cap is not None:
        params.append(cap)

    hits: list[Hit] = []
    for row in con.execute(sql, params):
        blob = f"{row['body']}\n{row['quote']}"
        if not contains(blob, query):
            continue
        hits.append(
            Hit(
                kind="note",
                doc_id=row["doc_id"],
                doc_title=row["doc_title"],
                doc_path=row["doc_path"],
                page_no=row["page_no"],
                text=_excerpt(row["body"] or row["quote"], query),
                char_start=row["char_start"],
                char_end=row["char_end"],
                bbox=_bbox(row),
                score=row["score"],
            )
        )
        if len(hits) >= limit:
            break
    return hits


def search(
    con: sqlite3.Connection, query: str, limit: int = 20, doc_id: int | None = None
) -> list[Hit]:
    """メモを本文より上に出す。自分の言葉のほうが情報として濃いため。"""
    notes = search_notes(con, query, limit, doc_id)
    chunks = search_chunks(con, query, limit, doc_id)
    return (notes + chunks)[:limit]
