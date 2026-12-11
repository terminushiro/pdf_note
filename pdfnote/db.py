"""SQLite スキーマと接続。

このDBがアプリの本体。ビューア（PySide6）もマスコット（ローカルAPI）も
すべてここを読む。GUI は数あるクライアントのひとつにすぎない。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

SCHEMA_VERSION = 1

DEFAULT_DB_NAME = "library.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id           INTEGER PRIMARY KEY,
    path         TEXT NOT NULL UNIQUE,
    title        TEXT,
    author       TEXT,
    page_count   INTEGER NOT NULL DEFAULT 0,
    file_size    INTEGER NOT NULL DEFAULT 0,
    mtime        REAL    NOT NULL DEFAULT 0,
    content_hash TEXT,
    added_at     TEXT NOT NULL DEFAULT (datetime('now')),
    indexed_at   TEXT
);

CREATE TABLE IF NOT EXISTS tags (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS doc_tags (
    doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (doc_id, tag_id)
);

-- ページ単位の生テキスト。文字オフセットは pdfium の文字インデックスと 1:1。
CREATE TABLE IF NOT EXISTS pages (
    doc_id     INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page_no    INTEGER NOT NULL,
    width      REAL NOT NULL,
    height     REAL NOT NULL,
    char_count INTEGER NOT NULL DEFAULT 0,
    text       TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (doc_id, page_no)
);

-- 検索の単位。char_start/char_end を持つのが肝で、
-- ビューア側はこれを使って該当箇所の矩形を再計算しハイライトできる。
CREATE TABLE IF NOT EXISTS chunks (
    id         INTEGER PRIMARY KEY,
    doc_id     INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page_no    INTEGER NOT NULL,
    idx        INTEGER NOT NULL,
    char_start INTEGER NOT NULL,
    char_end   INTEGER NOT NULL,
    x0 REAL, y0 REAL, x1 REAL, y1 REAL,
    text       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc  ON chunks(doc_id, page_no, idx);

-- 自分で書いたメモ。PDF には一切書き込まず、こちらに持つ。
CREATE TABLE IF NOT EXISTS notes (
    id         INTEGER PRIMARY KEY,
    doc_id     INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page_no    INTEGER NOT NULL,
    char_start INTEGER,
    char_end   INTEGER,
    x0 REAL, y0 REAL, x1 REAL, y1 REAL,
    color      TEXT NOT NULL DEFAULT 'yellow',
    quote      TEXT NOT NULL DEFAULT '',
    body       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_notes_doc ON notes(doc_id, page_no);

-- 「いま何を読んでいるか」。マスコット側が会話のタネに使う。
CREATE TABLE IF NOT EXISTS reading_state (
    doc_id     INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    page_no    INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(gram, tokenize='unicode61');
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts  USING fts5(gram, tokenize='unicode61');

-- その文書の「出どころ」。バックテストレポートなら元データCSV、など。
-- PDFを見ていて元に戻りたくなったときの帰り道。
CREATE TABLE IF NOT EXISTS doc_links (
    id         INTEGER PRIMARY KEY,
    doc_id     INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL DEFAULT 'file',
    target     TEXT NOT NULL,
    label      TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (doc_id, target)
);
CREATE INDEX IF NOT EXISTS idx_doc_links_doc ON doc_links(doc_id);

-- ローカルAPI から GUI への指示を置く場所。
-- 別プロセスなので直接呼べない。ここに1行書いてビューアに拾わせる。
-- ビューアが起動していないときは溜まったままになり、次の起動時に処理される。
CREATE TABLE IF NOT EXISTS commands (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,
    payload     TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    consumed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_commands_pending
    ON commands(id) WHERE consumed_at IS NULL;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA synchronous=NORMAL")
    init_db(con)
    return con


def init_db(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA)
    row = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None:
        con.execute(
            "INSERT INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        con.commit()


def rebuild_search_index(con: sqlite3.Connection) -> int:
    """FTS を作り直す。PDFの再解析は不要で、chunks の本文から引き直すだけ。

    トークナイザを変えたら必ずこれを通すこと。古い索引のままだと
    当たるはずのクエリが静かに0件になる（実際にそれで見失った）。
    """
    from .ngram import TOKENIZER_VERSION, ngramize

    con.execute("DELETE FROM chunks_fts")
    rows = con.execute("SELECT id, text FROM chunks").fetchall()
    con.executemany(
        "INSERT INTO chunks_fts(rowid, gram) VALUES (?,?)",
        [(r["id"], ngramize(r["text"])) for r in rows],
    )

    con.execute("DELETE FROM notes_fts")
    notes = con.execute("SELECT id, quote, body FROM notes").fetchall()
    con.executemany(
        "INSERT INTO notes_fts(rowid, gram) VALUES (?,?)",
        [(n["id"], ngramize(f"{n['body']}\n{n['quote']}")) for n in notes],
    )

    set_setting(con, "tokenizer_version", str(TOKENIZER_VERSION))
    con.commit()
    return len(rows) + len(notes)


def index_is_stale(con: sqlite3.Connection) -> bool:
    from .ngram import TOKENIZER_VERSION

    stored = get_setting(con, "tokenizer_version", "")
    return stored != str(TOKENIZER_VERSION)


def ensure_index_current(con: sqlite3.Connection) -> int:
    """索引の版が古ければ黙って作り直す。件数を返す（0なら何もしていない）。"""
    if not index_is_stale(con):
        return 0
    return rebuild_search_index(con)


def get_setting(con: sqlite3.Connection, key: str, default: str = "") -> str:
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute(
        "INSERT INTO meta(key, value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    con.commit()


def user_db_path() -> Path:
    """既定の個人ライブラリ。フォルダをまたいで1つの本棚として扱う。

    **%LOCALAPPDATA% は使わない。** パッケージアプリ(MSIX)の中から書くと
    ...\\Packages\\<pkg>\\LocalCache\\Local\\ へ黙ってリダイレクトされ、
    コンテナ外で起動したショートカットとは別のファイルを掴んでしまう。
    実際にそれで「0文書」になった。仮想化を受けないアプリ直下の固定パスに置く。
    """
    return Path(__file__).resolve().parent.parent / "data" / DEFAULT_DB_NAME


def legacy_db_paths() -> list[Path]:
    """旧既定（%LOCALAPPDATA%）にあるDB。リダイレクト先も含めて拾う。"""
    out: list[Path] = []
    base = os.environ.get("LOCALAPPDATA")
    if base:
        out.append(Path(base) / "pdfnote" / DEFAULT_DB_NAME)
    home = Path.home() / "AppData" / "Local"
    out.append(home / "pdfnote" / DEFAULT_DB_NAME)
    packages = home / "Packages"
    if packages.is_dir():
        out.extend(packages.glob(f"*/LocalCache/Local/pdfnote/{DEFAULT_DB_NAME}"))
    seen, uniq = set(), []
    for p in out:
        key = str(p).lower()
        if key not in seen and p.exists():
            seen.add(key)
            uniq.append(p)
    return uniq


def migrate_legacy(target: Path) -> Path | None:
    """旧パスに中身のあるDBが残っていれば、いちばん文書数の多いものを引き継ぐ。

    WAL があるのでファイルコピーではなく backup API を使う。
    """
    if target.exists():
        return None
    best: tuple[int, Path] | None = None
    for path in legacy_db_paths():
        try:
            src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            count = src.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            src.close()
        except sqlite3.Error:
            continue
        if count and (best is None or count > best[0]):
            best = (count, path)
    if best is None:
        return None

    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{best[1]}?mode=ro", uri=True)
    dst = sqlite3.connect(str(target))
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    return best[1]


def default_db_path(root: str | Path) -> Path:
    """フォルダ単位でライブラリを分けたいとき用。<root>/.pdfnote/library.db。

    PDF はライブラリへ取り込まず、置かれた場所のまま扱う方針。
    """
    return Path(root) / ".pdfnote" / DEFAULT_DB_NAME
