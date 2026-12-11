"""タグ。自分の分類（競馬／マニュアル／ニュース…）で本棚を仕切る。

タイトルやフォルダは向こうが決めたもので、自分の頭の中の分け方とは一致しない。
そこだけは手で付けられるようにする。

**階層はタグ名をパスで持つことで表す。** `ニュース/朝のダイジェスト` のように
`/` 区切りにすれば、テーブルを増やさずに何段でも作れる。親子表を持つより、
付け替え・改名・並べ替えがただの文字列操作で済む。
"""

from __future__ import annotations

import sqlite3

UNTAGGED = "タグなし"
SEP = "/"


def parts(name: str) -> list[str]:
    return [p for p in name.split(SEP) if p.strip()]


def normalize_path(name: str) -> str:
    return SEP.join(p.strip() for p in parts(name))


def parent_of(name: str) -> str:
    segments = parts(name)
    return SEP.join(segments[:-1]) if len(segments) > 1 else ""


def leaf_of(name: str) -> str:
    segments = parts(name)
    return segments[-1] if segments else name


def ancestors(name: str) -> list[str]:
    """自身を含む祖先のパス。`a/b/c` -> [a, a/b, a/b/c]"""
    out, current = [], []
    for segment in parts(name):
        current.append(segment)
        out.append(SEP.join(current))
    return out


def covers(tag: str, target: str) -> bool:
    """target が tag そのものか、その配下か。絞り込みの判定に使う。"""
    return target == tag or target.startswith(tag + SEP)


def list_tags(con: sqlite3.Connection) -> list[sqlite3.Row]:
    """タグ一覧。付いている文書数つき。"""
    return con.execute(
        """SELECT t.id, t.name, COUNT(dt.doc_id) AS doc_count
             FROM tags t
             LEFT JOIN doc_tags dt ON dt.tag_id = t.id
            GROUP BY t.id, t.name
            ORDER BY t.name"""
    ).fetchall()


def tag_id(con: sqlite3.Connection, name: str, create: bool = False) -> int | None:
    name = name.strip()
    if not name:
        return None
    row = con.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()
    if row:
        return row["id"]
    if not create:
        return None
    cur = con.execute("INSERT INTO tags(name) VALUES (?)", (name,))
    con.commit()
    return int(cur.lastrowid)


def tags_by_document(con: sqlite3.Connection) -> dict[int, list[str]]:
    """{doc_id: [タグ名, ...]}。本棚を組むたびに引くのでまとめて取る。"""
    result: dict[int, list[str]] = {}
    for row in con.execute(
        """SELECT dt.doc_id, t.name
             FROM doc_tags dt JOIN tags t ON t.id = dt.tag_id
            ORDER BY t.name"""
    ):
        result.setdefault(row["doc_id"], []).append(row["name"])
    return result


def tags_for_document(con: sqlite3.Connection, doc_id: int) -> list[str]:
    return [
        r["name"]
        for r in con.execute(
            """SELECT t.name FROM doc_tags dt JOIN tags t ON t.id = dt.tag_id
                WHERE dt.doc_id=? ORDER BY t.name""",
            (doc_id,),
        )
    ]


def attach(con: sqlite3.Connection, name: str, doc_ids: list[int]) -> None:
    tid = tag_id(con, normalize_path(name), create=True)
    if tid is None:
        return
    con.executemany(
        "INSERT OR IGNORE INTO doc_tags(doc_id, tag_id) VALUES (?,?)",
        [(doc_id, tid) for doc_id in doc_ids],
    )
    con.commit()


def detach(con: sqlite3.Connection, name: str, doc_ids: list[int]) -> None:
    tid = tag_id(con, name)
    if tid is None:
        return
    con.executemany(
        "DELETE FROM doc_tags WHERE doc_id=? AND tag_id=?",
        [(doc_id, tid) for doc_id in doc_ids],
    )
    con.commit()


def _merge_or_rename(con: sqlite3.Connection, old: str, new: str) -> None:
    source = tag_id(con, old)
    if source is None:
        return
    target = tag_id(con, new)
    if target is None:
        con.execute("UPDATE tags SET name=? WHERE id=?", (new, source))
        return
    con.execute(
        "UPDATE OR IGNORE doc_tags SET tag_id=? WHERE tag_id=?", (target, source)
    )
    con.execute("DELETE FROM doc_tags WHERE tag_id=?", (source,))
    con.execute("DELETE FROM tags WHERE id=?", (source,))


def rename(con: sqlite3.Connection, old: str, new: str) -> bool:
    """改名。**配下のタグも一緒に付け替える。**

    `ニュース` を `News` にしたら `ニュース/朝` も `News/朝` になる。
    でないと子が親から切り離されて迷子になる。
    """
    new = normalize_path(new)
    old = normalize_path(old)
    if not new or old == new:
        return False

    targets = [
        row["name"]
        for row in con.execute(
            "SELECT name FROM tags WHERE name=? OR name LIKE ?",
            (old, old + SEP + "%"),
        )
    ]
    for name in sorted(targets, key=len, reverse=True):
        _merge_or_rename(con, name, new + name[len(old):])
    con.commit()
    return bool(targets)


def delete(con: sqlite3.Connection, name: str, with_children: bool = True) -> list[str]:
    """タグを消す。文書そのものには触らない。既定で配下も消す。"""
    name = normalize_path(name)
    if with_children:
        rows = con.execute(
            "SELECT name FROM tags WHERE name=? OR name LIKE ?",
            (name, name + SEP + "%"),
        ).fetchall()
    else:
        rows = con.execute("SELECT name FROM tags WHERE name=?", (name,)).fetchall()
    removed = [r["name"] for r in rows]
    con.executemany("DELETE FROM tags WHERE name=?", [(n,) for n in removed])
    con.commit()
    return removed
