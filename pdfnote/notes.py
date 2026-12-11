"""メモとハイライトの読み書き。

PDF ファイルには一切書き込まない。原本は読み取り専用として扱い、
注釈はすべてこの DB 側に持つ。これが横断検索できる理由。
"""

from __future__ import annotations

import sqlite3

from .ngram import ngramize


def _sync_fts(con: sqlite3.Connection, note_id: int) -> None:
    row = con.execute(
        "SELECT quote, body FROM notes WHERE id=?", (note_id,)
    ).fetchone()
    con.execute("DELETE FROM notes_fts WHERE rowid=?", (note_id,))
    if row is not None:
        blob = f"{row['body']}\n{row['quote']}"
        con.execute(
            "INSERT INTO notes_fts(rowid, gram) VALUES (?,?)", (note_id, ngramize(blob))
        )


def add_note(
    con: sqlite3.Connection,
    doc_id: int,
    page_no: int,
    *,
    quote: str = "",
    body: str = "",
    char_start: int | None = None,
    char_end: int | None = None,
    bbox: tuple[float, float, float, float] | None = None,
    color: str = "yellow",
) -> int:
    x0, y0, x1, y1 = bbox if bbox else (None, None, None, None)
    cur = con.execute(
        """INSERT INTO notes
               (doc_id, page_no, char_start, char_end, x0, y0, x1, y1,
                color, quote, body)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (doc_id, page_no, char_start, char_end, x0, y0, x1, y1, color, quote, body),
    )
    note_id = int(cur.lastrowid)
    _sync_fts(con, note_id)
    con.commit()
    return note_id


def update_note(
    con: sqlite3.Connection, note_id: int, *, body: str | None = None,
    color: str | None = None
) -> None:
    sets, params = [], []
    if body is not None:
        sets.append("body=?")
        params.append(body)
    if color is not None:
        sets.append("color=?")
        params.append(color)
    if not sets:
        return
    sets.append("updated_at=datetime('now')")
    params.append(note_id)
    con.execute(f"UPDATE notes SET {', '.join(sets)} WHERE id=?", params)
    _sync_fts(con, note_id)
    con.commit()


def delete_note(con: sqlite3.Connection, note_id: int) -> None:
    con.execute("DELETE FROM notes_fts WHERE rowid=?", (note_id,))
    con.execute("DELETE FROM notes WHERE id=?", (note_id,))
    con.commit()


def notes_for_document(
    con: sqlite3.Connection, doc_id: int, page_no: int | None = None
) -> list[sqlite3.Row]:
    sql = "SELECT * FROM notes WHERE doc_id=?"
    params: list[object] = [doc_id]
    if page_no is not None:
        sql += " AND page_no=?"
        params.append(page_no)
    sql += " ORDER BY page_no, COALESCE(char_start, 0)"
    return con.execute(sql, params).fetchall()


def set_reading_state(con: sqlite3.Connection, doc_id: int, page_no: int) -> None:
    """いま開いているページを記録する。マスコットが会話のタネに使う。"""
    con.execute(
        """INSERT INTO reading_state (doc_id, page_no, updated_at)
           VALUES (?,?, datetime('now'))
           ON CONFLICT(doc_id) DO UPDATE
              SET page_no=excluded.page_no, updated_at=excluded.updated_at""",
        (doc_id, page_no),
    )
    con.commit()


def recent_reading(con: sqlite3.Connection, limit: int = 5) -> list[sqlite3.Row]:
    return con.execute(
        """SELECT r.doc_id, r.page_no, r.updated_at, d.title, d.path, d.page_count
             FROM reading_state r
             JOIN documents d ON d.id = r.doc_id
            ORDER BY r.updated_at DESC
            LIMIT ?""",
        (limit,),
    ).fetchall()
