"""文書の「出どころ」への逆リンク。

バックテストレポートを見ていて「この数字の元データは？」となったときに、
元のCSVや実行フォルダへ戻れるようにする。リンクを張るのは登録した側の仕事で、
pdfnote は預かって開くだけ。
"""

from __future__ import annotations

import os
import subprocess
import sqlite3
from pathlib import Path


def add(
    con: sqlite3.Connection,
    doc_id: int,
    target: str,
    kind: str = "file",
    label: str = "",
) -> None:
    target = str(target).strip()
    if not target:
        return
    con.execute(
        """INSERT INTO doc_links(doc_id, kind, target, label) VALUES (?,?,?,?)
           ON CONFLICT(doc_id, target) DO UPDATE
              SET kind=excluded.kind, label=excluded.label""",
        (doc_id, kind, target, label or Path(target).name),
    )
    con.commit()


def for_document(con: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    return con.execute(
        "SELECT * FROM doc_links WHERE doc_id=? ORDER BY id", (doc_id,)
    ).fetchall()


def remove(con: sqlite3.Connection, link_id: int) -> None:
    con.execute("DELETE FROM doc_links WHERE id=?", (link_id,))
    con.commit()


def reveal(target: str) -> str:
    """エクスプローラで開く。ファイルなら選択した状態にする。

    戻り値は画面に出せる短い結果。開けなければ理由を返す。
    """
    path = Path(target)
    if not path.exists():
        return f"見つかりません: {path}"
    try:
        if path.is_dir():
            os.startfile(str(path))  # noqa: S606
        else:
            # /select は「フォルダを開いてそのファイルを選ぶ」。
            # ファイルを直接開くとCSVがExcelで開いてしまい、目的とずれる。
            subprocess.Popen(["explorer", "/select,", str(path)])
    except OSError as exc:
        return f"開けません: {exc}"
    return f"開きました: {path.name}"
