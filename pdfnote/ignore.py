"""取り込み対象から外すパターン。

「中古車オークションの出品リストは要らない」のような除外を、
再取り込みのたびに手で消さなくて済むよう DB に覚えさせる。
"""

from __future__ import annotations

import fnmatch
import sqlite3
from pathlib import Path

KEY = "ignore_patterns"


def get_patterns(con: sqlite3.Connection) -> list[str]:
    row = con.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
    if row is None or not row["value"].strip():
        return []
    return [p for p in row["value"].split("\n") if p.strip()]


def set_patterns(con: sqlite3.Connection, patterns: list[str]) -> None:
    con.execute(
        "INSERT INTO meta(key, value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, "\n".join(patterns)),
    )
    con.commit()


def add_pattern(con: sqlite3.Connection, pattern: str) -> list[str]:
    patterns = get_patterns(con)
    if pattern not in patterns:
        patterns.append(pattern)
        set_patterns(con, patterns)
    return patterns


def is_ignored(path: Path, patterns: list[str]) -> bool:
    name = path.name.lower()
    full = str(path).lower()
    return any(
        fnmatch.fnmatch(name, p.lower()) or fnmatch.fnmatch(full, p.lower())
        for p in patterns
    )


def purge(con: sqlite3.Connection, patterns: list[str]) -> list[str]:
    """既に取り込み済みで、いまのパターンに当たるものを削除する。"""
    removed: list[str] = []
    for row in con.execute("SELECT id, path, title FROM documents").fetchall():
        if is_ignored(Path(row["path"]), patterns):
            con.execute(
                "DELETE FROM chunks_fts WHERE rowid IN "
                "(SELECT id FROM chunks WHERE doc_id=?)", (row["id"],)
            )
            con.execute(
                "DELETE FROM notes_fts WHERE rowid IN "
                "(SELECT id FROM notes WHERE doc_id=?)", (row["id"],)
            )
            con.execute("DELETE FROM documents WHERE id=?", (row["id"],))
            removed.append(row["title"])
    if removed:
        con.commit()
    return removed
