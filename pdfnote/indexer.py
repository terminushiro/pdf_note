"""フォルダを走査して PDF を DB へ取り込む。

PDF はライブラリへコピーせず、置かれた場所のまま扱う。
DB が消えても原本は無傷、という関係を保つ。
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from . import extract
from .ngram import ngramize

SKIP_DIRS = {".pdfnote", ".git", "__pycache__", "node_modules", ".venv", "site-packages"}
SUPPORTED = {".pdf", ".md", ".markdown", ".txt"}


@dataclass
class IndexResult:
    added: int = 0
    updated: int = 0
    skipped: int = 0
    failed: list[tuple[Path, str]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.failed is None:
            self.failed = []

    @property
    def total(self) -> int:
        return self.added + self.updated + self.skipped


def iter_documents(
    root: str | Path, recursive: bool = True, suffixes: set[str] | None = None
) -> Iterable[Path]:
    """取り込める文書を拾う。PDF と Markdown / テキスト。"""
    root = Path(root)
    wanted = suffixes or SUPPORTED
    pattern = "**/*" if recursive else "*"
    for path in sorted(root.glob(pattern)):
        if path.suffix.lower() not in wanted:
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.is_file():
            yield path


# 旧名。呼び出し側が残っている間の互換。
iter_pdfs = iter_documents


def file_hash(path: Path, chunk_size: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while block := fh.read(chunk_size):
            h.update(block)
    return h.hexdigest()


def _clear_document(con: sqlite3.Connection, doc_id: int) -> None:
    """再取り込み前に既存のページ・チャンク・索引を消す。メモは残す。"""
    con.execute(
        "DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE doc_id=?)",
        (doc_id,),
    )
    con.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
    con.execute("DELETE FROM pages WHERE doc_id=?", (doc_id,))


def index_document(con: sqlite3.Connection, path: Path) -> str:
    """1ファイルを取り込む。戻り値は 'added' / 'updated' / 'skipped'。"""
    path = path.resolve()
    stat = path.stat()
    key = str(path)

    row = con.execute(
        "SELECT id, file_size, mtime, content_hash FROM documents WHERE path=?", (key,)
    ).fetchone()

    if row and row["file_size"] == stat.st_size and row["mtime"] == stat.st_mtime:
        return "skipped"

    digest = file_hash(path)
    if row and row["content_hash"] == digest:
        # 中身は同じでタイムスタンプだけ動いた場合
        con.execute(
            "UPDATE documents SET file_size=?, mtime=? WHERE id=?",
            (stat.st_size, stat.st_mtime, row["id"]),
        )
        con.commit()
        return "skipped"

    doc = extract.extract(path)

    if row:
        doc_id = row["id"]
        _clear_document(con, doc_id)
        con.execute(
            """UPDATE documents
               SET title=?, author=?, page_count=?, file_size=?, mtime=?,
                   content_hash=?, indexed_at=datetime('now')
             WHERE id=?""",
            (
                doc.title,
                doc.author,
                doc.page_count,
                stat.st_size,
                stat.st_mtime,
                digest,
                doc_id,
            ),
        )
        outcome = "updated"
    else:
        cur = con.execute(
            """INSERT INTO documents
                   (path, title, author, page_count, file_size, mtime,
                    content_hash, indexed_at)
               VALUES (?,?,?,?,?,?,?, datetime('now'))""",
            (
                key,
                doc.title,
                doc.author,
                doc.page_count,
                stat.st_size,
                stat.st_mtime,
                digest,
            ),
        )
        doc_id = int(cur.lastrowid)
        outcome = "added"

    for page in doc.pages:
        con.execute(
            "INSERT INTO pages (doc_id, page_no, width, height, char_count, text) "
            "VALUES (?,?,?,?,?,?)",
            (doc_id, page.page_no, page.width, page.height, page.char_count, page.text),
        )
        for chunk in page.chunks:
            bbox = chunk.bbox or (None, None, None, None)
            cur = con.execute(
                """INSERT INTO chunks
                       (doc_id, page_no, idx, char_start, char_end, x0, y0, x1, y1, text)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    doc_id,
                    chunk.page_no,
                    chunk.idx,
                    chunk.char_start,
                    chunk.char_end,
                    *bbox,
                    chunk.text,
                ),
            )
            con.execute(
                "INSERT INTO chunks_fts(rowid, gram) VALUES (?,?)",
                (cur.lastrowid, ngramize(chunk.text)),
            )

    con.commit()
    return outcome


def index_folder(
    con: sqlite3.Connection,
    root: str | Path,
    recursive: bool = True,
    progress: Callable[[Path, str], None] | None = None,
    suffixes: set[str] | None = None,
) -> IndexResult:
    from . import ignore as ignore_mod

    patterns = ignore_mod.get_patterns(con)
    result = IndexResult()
    for path in iter_documents(root, recursive, suffixes):
        if ignore_mod.is_ignored(path, patterns):
            result.skipped += 1
            if progress:
                progress(path, "skipped")
            continue
        try:
            outcome = index_document(con, path)
        except Exception as exc:  # 壊れたPDF1件で全体を止めない
            con.rollback()
            result.failed.append((path, f"{type(exc).__name__}: {exc}"))
            if progress:
                progress(path, "failed")
            continue
        setattr(result, outcome, getattr(result, outcome) + 1)
        if progress:
            progress(path, outcome)
    return result


def remove_documents(con: sqlite3.Connection, doc_ids: list[int]) -> list[str]:
    """本棚から外す。**PDFファイル自体には触らない。**

    FTS は仮想表で外部キーの CASCADE が効かないので、
    documents を消す前に自分で消しておくこと。
    """
    if not doc_ids:
        return []
    marks = ",".join("?" * len(doc_ids))
    titles = [
        r["title"]
        for r in con.execute(
            f"SELECT title FROM documents WHERE id IN ({marks})", doc_ids
        )
    ]
    con.execute(
        f"DELETE FROM chunks_fts WHERE rowid IN "
        f"(SELECT id FROM chunks WHERE doc_id IN ({marks}))",
        doc_ids,
    )
    con.execute(
        f"DELETE FROM notes_fts WHERE rowid IN "
        f"(SELECT id FROM notes WHERE doc_id IN ({marks}))",
        doc_ids,
    )
    con.execute(f"DELETE FROM documents WHERE id IN ({marks})", doc_ids)
    con.commit()
    return titles


def prune_missing(con: sqlite3.Connection) -> list[str]:
    """DB にあるがディスクから消えた文書を落とす。"""
    removed: list[str] = []
    for row in con.execute("SELECT id, path FROM documents").fetchall():
        if not Path(row["path"]).exists():
            con.execute("DELETE FROM documents WHERE id=?", (row["id"],))
            removed.append(row["path"])
    if removed:
        con.commit()
    return removed
