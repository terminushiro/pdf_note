"""取り込んだフォルダを覚えておいて、後から入ったファイルを拾う。

一度取り込んだフォルダは監視対象として記録する。あとは
「更新」を押すか、ファイルの増減を検知したときに走査し直せばよい。

**消えたファイルは自動では消さない。** 外付けドライブが外れているだけ、
ネットワークが切れているだけ、ということがある。報告に留めて判断は人に返す。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import indexer

SCHEMA = """
CREATE TABLE IF NOT EXISTS watched (
    id          INTEGER PRIMARY KEY,
    path        TEXT NOT NULL UNIQUE,
    recursive   INTEGER NOT NULL DEFAULT 1,
    default_tag TEXT NOT NULL DEFAULT '',
    -- 空なら indexer.SUPPORTED すべて。カンマ区切りで絞れる（例 ".pdf"）。
    -- Downloads のような雑多な置き場を丸ごと吸い込まないための歯止め。
    suffixes    TEXT NOT NULL DEFAULT '',
    added_at    TEXT NOT NULL DEFAULT (datetime('now')),
    last_scan   TEXT
);
"""


def _migrate(con: sqlite3.Connection) -> None:
    columns = {r[1] for r in con.execute("PRAGMA table_info(watched)")}
    if columns and "suffixes" not in columns:
        con.execute("ALTER TABLE watched ADD COLUMN suffixes TEXT NOT NULL DEFAULT ''")
        con.commit()


@dataclass
class ScanResult:
    added: int = 0
    updated: int = 0
    skipped: int = 0
    missing: list[str] = field(default_factory=list)
    failed: list[tuple[Path, str]] = field(default_factory=list)
    new_docs: list[int] = field(default_factory=list)
    retagged: int = 0

    @property
    def changed(self) -> int:
        return self.added + self.updated + self.retagged

    def summary(self) -> str:
        parts = []
        if self.added:
            parts.append(f"新規 {self.added}")
        if self.updated:
            parts.append(f"更新 {self.updated}")
        if self.failed:
            parts.append(f"失敗 {len(self.failed)}")
        if self.missing:
            parts.append(f"見つからない {len(self.missing)}")
        return " / ".join(parts) if parts else "変更なし"


def ensure_schema(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA)
    _migrate(con)


def suffix_set(value: str) -> set[str] | None:
    """".pdf,.md" のような設定を集合へ。空なら None（＝全部）。"""
    items = {s.strip().lower() for s in (value or "").split(",") if s.strip()}
    return items or None


def configure(
    con: sqlite3.Connection,
    path: str | Path,
    recursive: bool | None = None,
    default_tag: str | None = None,
    suffixes: str | None = None,
) -> None:
    ensure_schema(con)
    key = str(Path(path).resolve())
    if recursive is not None:
        con.execute("UPDATE watched SET recursive=? WHERE path=?",
                    (1 if recursive else 0, key))
    if default_tag is not None:
        con.execute("UPDATE watched SET default_tag=? WHERE path=?",
                    (default_tag, key))
    if suffixes is not None:
        con.execute("UPDATE watched SET suffixes=? WHERE path=?", (suffixes, key))
    con.commit()


def add_folder(
    con: sqlite3.Connection,
    path: str | Path,
    recursive: bool = True,
    default_tag: str = "",
) -> None:
    ensure_schema(con)
    folder = Path(path).resolve()
    if not folder.is_dir():
        return
    con.execute(
        """INSERT INTO watched(path, recursive, default_tag) VALUES (?,?,?)
           ON CONFLICT(path) DO UPDATE SET recursive=excluded.recursive""",
        (str(folder), 1 if recursive else 0, default_tag),
    )
    con.commit()


def set_default_tag(con: sqlite3.Connection, path: str | Path, tag: str) -> None:
    ensure_schema(con)
    con.execute(
        "UPDATE watched SET default_tag=? WHERE path=?",
        (tag, str(Path(path).resolve())),
    )
    con.commit()


def folders(con: sqlite3.Connection) -> list[sqlite3.Row]:
    ensure_schema(con)
    return con.execute("SELECT * FROM watched ORDER BY path").fetchall()


def remove_folder(con: sqlite3.Connection, path: str | Path) -> None:
    ensure_schema(con)
    con.execute("DELETE FROM watched WHERE path=?", (str(Path(path).resolve()),))
    con.commit()


def directories_to_watch(con: sqlite3.Connection, cap: int = 400) -> list[str]:
    """QFileSystemWatcher に渡すフォルダ。

    Qt の監視はフォルダ単位で再帰しないので、配下も列挙する必要がある。
    ただし数が増えるとハンドルを食うので上限を設ける。
    """
    out: list[str] = []
    for row in folders(con):
        root = Path(row["path"])
        if not root.is_dir():
            continue
        out.append(str(root))
        if not row["recursive"]:
            continue
        for child in root.rglob("*"):
            if len(out) >= cap:
                return out
            if child.is_dir() and not any(
                part in indexer.SKIP_DIRS for part in child.parts
            ):
                out.append(str(child))
    return out



_NEWS_TAG = "\u30cb\u30e5\u30fc\u30b9"
_ARIA_MARKET_REPORT_TAGS = (
    ("morning-macro-", "\u30ec\u30dd\u30fc\u30c8/\u5e02\u5834\u30ec\u30dd\u30fc\u30c8/\u671d/\u30af\u30ed\u30b9\u30a2\u30bb\u30c3\u30c8"),
    ("morning-crypto-", "\u30ec\u30dd\u30fc\u30c8/\u5e02\u5834\u30ec\u30dd\u30fc\u30c8/\u671d/Crypto\u30ed\u30fc\u30c6\u30fc\u30b7\u30e7\u30f3"),
    ("open-outlook-", "\u30ec\u30dd\u30fc\u30c8/\u5e02\u5834\u30ec\u30dd\u30fc\u30c8/\u7c73\u56fd\u682a/\u5bc4\u308a\u4ed8\u304d"),
    ("close-result-", "\u30ec\u30dd\u30fc\u30c8/\u5e02\u5834\u30ec\u30dd\u30fc\u30c8/\u7c73\u56fd\u682a/\u5f15\u3051\u5f8c"),
    ("divergence-", "\u30ec\u30dd\u30fc\u30c8/\u5e02\u5834\u30ec\u30dd\u30fc\u30c8/\u7c73\u56fd\u682a/\u4e56\u96e2"),
    ("crypto-overview-", "\u30ec\u30dd\u30fc\u30c8/\u5e02\u5834\u30ec\u30dd\u30fc\u30c8/Crypto/\u4e3b\u8981\u901a\u8ca8"),
    ("crypto-movers-", "\u30ec\u30dd\u30fc\u30c8/\u5e02\u5834\u30ec\u30dd\u30fc\u30c8/Crypto/\u9a30\u843d"),
    ("crypto-volume-", "\u30ec\u30dd\u30fc\u30c8/\u5e02\u5834\u30ec\u30dd\u30fc\u30c8/Crypto/\u51fa\u6765\u9ad8"),
)


def inferred_default_tag(path: str | Path, title: str, default_tag: str) -> str:
    """Return the most specific bookshelf tag for a watched document."""
    filename = Path(path).name.casefold()
    for prefix, report_tag in _ARIA_MARKET_REPORT_TAGS:
        if filename.startswith(prefix):
            return report_tag

    base = default_tag.strip().strip("/")
    if base != _NEWS_TAG:
        return base

    folded_title = (title or "").strip().casefold()

    if (
        filename.startswith("avax-daily-report-")
        or "avax-digest" in filename
        or "avax" in folded_title
    ):
        return base + "/AVAX"
    if "translation-preview" in filename:
        return base + "/\u7ffb\u8a33\u30d7\u30ec\u30d3\u30e5\u30fc"
    if filename.startswith("news-digest-"):
        if "-morning" in filename:
            return base + "/\u671d\u306e\u30c0\u30a4\u30b8\u30a7\u30b9\u30c8"
        if "-noon" in filename:
            return base + "/\u663c\u306e\u30c0\u30a4\u30b8\u30a7\u30b9\u30c8"
        if "-night" in filename:
            return base + "/\u591c\u306e\u30c0\u30a4\u30b8\u30a7\u30b9\u30c8"
    if folded_title == "\u671d\u306e\u30cb\u30e5\u30fc\u30b9\u30c0\u30a4\u30b8\u30a7\u30b9\u30c8":
        return base + "/\u671d\u306e\u30c0\u30a4\u30b8\u30a7\u30b9\u30c8"
    if folded_title == "\u663c\u306e\u30cb\u30e5\u30fc\u30b9\u30c0\u30a4\u30b8\u30a7\u30b9\u30c8":
        return base + "/\u663c\u306e\u30c0\u30a4\u30b8\u30a7\u30b9\u30c8"
    if folded_title == "\u591c\u306e\u30cb\u30e5\u30fc\u30b9\u30c0\u30a4\u30b8\u30a7\u30b9\u30c8":
        return base + "/\u591c\u306e\u30c0\u30a4\u30b8\u30a7\u30b9\u30c8"
    if (
        filename.startswith("news-report-")
        or filename.startswith("serena-news-digest-")
        or folded_title == "\u30c7\u30a4\u30ea\u30fc\u30cb\u30e5\u30fc\u30b9\u30ec\u30dd\u30fc\u30c8"
    ):
        return base + "/\u30c7\u30a4\u30ea\u30fc\u30ec\u30dd\u30fc\u30c8"
    return base


def _apply_inferred_tags(con: sqlite3.Connection, root: Path, default_tag: str) -> int:
    from . import tags as tags_api

    changed = 0
    rows = con.execute(
        "SELECT id, path, title FROM documents WHERE path LIKE ?",
        (str(root) + "%",),
    ).fetchall()
    for row in rows:
        target = inferred_default_tag(row["path"], row["title"], default_tag)
        if not target or target == default_tag:
            continue
        current = set(tags_api.tags_for_document(con, row["id"]))
        needs_attach = target not in current
        needs_detach = default_tag in current
        if needs_attach:
            tags_api.attach(con, target, [row["id"]])
        if needs_detach:
            tags_api.detach(con, default_tag, [row["id"]])
        if needs_attach or needs_detach:
            changed += 1
    return changed

def scan(
    con: sqlite3.Connection,
    progress: Callable[[Path, str], None] | None = None,
) -> ScanResult:
    """監視フォルダを走査して差分を取り込む。"""
    from . import tags as tags_api

    ensure_schema(con)
    result = ScanResult()
    known = {r["path"] for r in con.execute("SELECT path FROM documents")}

    for row in folders(con):
        root = Path(row["path"])
        if not root.is_dir():
            result.missing.append(str(root))
            continue
        outcome = indexer.index_folder(
            con, root, recursive=bool(row["recursive"]), progress=progress,
            suffixes=suffix_set(row["suffixes"]),
        )
        result.added += outcome.added
        result.updated += outcome.updated
        result.skipped += outcome.skipped
        result.failed.extend(outcome.failed)
        con.execute(
            "UPDATE watched SET last_scan=datetime('now') WHERE id=?", (row["id"],)
        )

        if row["default_tag"] and outcome.added:
            # 新しく入ったものだけに、そのフォルダの既定タグを付ける
            fresh = [
                r["id"]
                for r in con.execute(
                    "SELECT id, path FROM documents WHERE path LIKE ?",
                    (str(root) + "%",),
                )
                if r["path"] not in known
            ]
            if fresh:
                tags_api.attach(con, row["default_tag"], fresh)
                result.new_docs.extend(fresh)

        if row["default_tag"]:
            result.retagged += _apply_inferred_tags(
                con, root, row["default_tag"]
            )

    # ディスクから消えたものは報告だけ。勝手に消さない。
    for row in con.execute("SELECT path FROM documents"):
        if not Path(row["path"]).exists():
            result.missing.append(row["path"])

    con.commit()
    return result
