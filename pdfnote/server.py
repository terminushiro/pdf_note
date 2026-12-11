"""マスコットから叩くためのローカルAPI。

標準ライブラリだけで書いてある。FastAPI や Flask を入れると配布時の
依存が増えるうえ、ここでやることは JSON を返すだけなので割に合わない。

**127.0.0.1 にしか bind しない。** 外から触れる必要がないので開けない。

ビューアを開かせる `/open` だけは別プロセスへの指示になるので、
commands テーブルに1行書いて GUI 側に拾わせる。こうしておくと
ビューアが起動していないときでも指示を貯めておける。
"""

from __future__ import annotations

import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import (
    db, indexer, links as links_api, notes as notes_api,
    search as search_api, tags as tags_api,
)

DEFAULT_PORT = 8765


# ---- マスコットに渡す道具の定義 -------------------------------------------
# Ollama / OpenAI 形式の function calling にそのまま流し込める。
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_library",
            "description": (
                "ユーザーのPDF本棚を横断検索する。本文だけでなく"
                "ユーザー自身が書いたメモも対象。答えるときは必ず"
                "出典（文書名とページ番号）を添えること。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "検索語"},
                    "tag": {
                        "type": "string",
                        "description": "この分類に絞る（例: 競馬, マニュアル, ニュース）",
                    },
                    "limit": {"type": "integer", "description": "最大件数。既定10"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_my_notes",
            "description": (
                "ユーザーが自分で書いたメモを取り出す。本文より濃い情報なので、"
                "その人が何を重要だと思ったかを知りたいときに使う。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {"type": "integer", "description": "文書ID。省略で全部"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "now_reading",
            "description": (
                "ユーザーが最近どのPDFの何ページを開いていたかを返す。"
                "話しかけるきっかけを探すときに使う。"
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_at",
            "description": "ユーザーのビューアで、その文書のそのページを開かせる。",
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {"type": "integer"},
                    "page": {"type": "integer"},
                },
                "required": ["doc_id"],
            },
        },
    },
]


def _citation(title: str, page: int) -> str:
    return f"{title} p.{page}"


class Library:
    """API が使う操作のまとまり。HTTP と切り離してテストできるようにしてある。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        # リクエストごとに開く。sqlite3 の接続はスレッドをまたげないため。
        return db.connect(self.db_path)

    def search(self, query: str, tag: str | None = None, limit: int = 10) -> dict:
        con = self._connect()
        try:
            hits = search_api.search(con, query, limit=limit * 3 if tag else limit)
            if tag:
                # 親タグを指定されたら配下のサブタグも含める（GUIと同じ扱い）
                tag_map = tags_api.tags_by_document(con)
                hits = [
                    h for h in hits
                    if any(tags_api.covers(tag, t) for t in tag_map.get(h.doc_id, []))
                ][:limit]
            return {
                "query": query,
                "tag": tag,
                "count": len(hits),
                "results": [
                    {
                        "kind": h.kind,
                        "doc_id": h.doc_id,
                        "title": h.doc_title,
                        "page": h.page_no,
                        "text": h.text,
                        "citation": _citation(h.doc_title, h.page_no),
                        "char_start": h.char_start,
                        "char_end": h.char_end,
                    }
                    for h in hits[:limit]
                ],
            }
        finally:
            con.close()

    def notes(self, doc_id: int | None = None) -> dict:
        con = self._connect()
        try:
            sql = """SELECT n.id, n.doc_id, n.page_no, n.quote, n.body, n.color,
                            n.created_at, d.title
                       FROM notes n JOIN documents d ON d.id = n.doc_id"""
            params: list = []
            if doc_id is not None:
                sql += " WHERE n.doc_id = ?"
                params.append(doc_id)
            sql += " ORDER BY d.title, n.page_no, n.id"
            rows = con.execute(sql, params).fetchall()
            return {
                "count": len(rows),
                "notes": [
                    {
                        "id": r["id"],
                        "doc_id": r["doc_id"],
                        "title": r["title"],
                        "page": r["page_no"],
                        "quote": r["quote"],
                        "body": r["body"],
                        "citation": _citation(r["title"], r["page_no"]),
                        "created_at": r["created_at"],
                    }
                    for r in rows
                ],
            }
        finally:
            con.close()

    def reading(self, limit: int = 5) -> dict:
        con = self._connect()
        try:
            rows = notes_api.recent_reading(con, limit=limit)
            return {
                "count": len(rows),
                "reading": [
                    {
                        "doc_id": r["doc_id"],
                        "title": r["title"],
                        "page": r["page_no"],
                        "page_count": r["page_count"],
                        "updated_at": r["updated_at"],
                    }
                    for r in rows
                ],
            }
        finally:
            con.close()

    def documents(self, tag: str | None = None) -> dict:
        con = self._connect()
        try:
            tag_map = tags_api.tags_by_document(con)
            rows = con.execute(
                "SELECT id, title, page_count, path FROM documents ORDER BY title"
            ).fetchall()
            items = [
                {
                    "doc_id": r["id"],
                    "title": r["title"],
                    "pages": r["page_count"],
                    "tags": tag_map.get(r["id"], []),
                }
                for r in rows
                if tag is None or any(
                    tags_api.covers(tag, t) for t in tag_map.get(r["id"], [])
                )
            ]
            return {"count": len(items), "documents": items}
        finally:
            con.close()

    def tags(self) -> dict:
        con = self._connect()
        try:
            rows = tags_api.list_tags(con)
            return {
                "tags": [{"name": r["name"], "count": r["doc_count"]} for r in rows]
            }
        finally:
            con.close()

    def add(
        self,
        path: str,
        tags: list[str] | None = None,
        open_after: bool = False,
        link_specs: list[dict] | None = None,
    ) -> dict:
        """PDFを本棚へ登録し、タグを付ける。他のツールからの入口。

        既に入っていて中身も変わっていなければ取り込みは省かれるが、
        タグ付けと doc_id の返却は毎回おこなう（呼ぶ側が冪等に書けるように）。
        除外パターンは見ない。名指しで入れろと言われた以上そちらを優先する。
        """
        target = Path(path)
        if not target.exists():
            return {"ok": False, "error": f"ファイルがありません: {target}"}
        if target.suffix.lower() != ".pdf":
            return {"ok": False, "error": f"PDFではありません: {target.name}"}

        con = self._connect()
        try:
            outcome = indexer.index_document(con, target)
            row = con.execute(
                "SELECT id, title, page_count FROM documents WHERE path=?",
                (str(target.resolve()),),
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "取り込めませんでした"}

            applied = []
            for name in tags or []:
                name = tags_api.normalize_path(name)
                if name:
                    tags_api.attach(con, name, [row["id"]])
                    applied.append(name)

            linked = []
            for spec in link_specs or []:
                target = str(spec.get("target") or "").strip()
                if not target:
                    continue
                links_api.add(
                    con, row["id"], target,
                    kind=str(spec.get("kind") or "file"),
                    label=str(spec.get("label") or ""),
                )
                linked.append(target)

            if open_after:
                con.execute(
                    "INSERT INTO commands(kind, payload) VALUES ('open', ?)",
                    (json.dumps({"doc_id": row["id"], "page": 1}),),
                )
                con.commit()

            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return {
                "ok": True,
                "doc_id": row["id"],
                "title": row["title"],
                "pages": row["page_count"],
                "outcome": outcome,       # added / updated / skipped
                "tags": applied,
                "links": linked,
                "opened": bool(open_after),
            }
        except Exception as exc:
            con.rollback()
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        finally:
            con.close()

    def open_at(self, doc_id: int, page: int = 1) -> dict:
        con = self._connect()
        try:
            row = con.execute(
                "SELECT title FROM documents WHERE id=?", (doc_id,)
            ).fetchone()
            if row is None:
                return {"ok": False, "error": f"doc_id {doc_id} が見つかりません"}
            con.execute(
                "INSERT INTO commands(kind, payload) VALUES ('open', ?)",
                (json.dumps({"doc_id": doc_id, "page": page}),),
            )
            con.commit()
            return {"ok": True, "title": row["title"], "page": page,
                    "note": "ビューアが起動していれば数秒以内に開きます"}
        finally:
            con.close()


class Handler(BaseHTTPRequestHandler):
    library: Library = None  # type: ignore[assignment]
    server_version = "pdfnote"

    def _send(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:
        print(f"  {self.address_string()} {fmt % args}")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)

        def one(name: str, default=None):
            values = query.get(name)
            return values[0] if values else default

        try:
            if parsed.path == "/health":
                self._send({"ok": True, "db": str(self.library.db_path)})
            elif parsed.path == "/tools":
                self._send({"tools": TOOLS})
            elif parsed.path == "/search":
                self._send(self.library.search(
                    one("q", ""), one("tag"), int(one("limit", 10))
                ))
            elif parsed.path == "/notes":
                doc = one("doc_id")
                self._send(self.library.notes(int(doc) if doc else None))
            elif parsed.path == "/reading":
                self._send(self.library.reading(int(one("limit", 5))))
            elif parsed.path == "/documents":
                self._send(self.library.documents(one("tag")))
            elif parsed.path == "/tags":
                self._send(self.library.tags())
            elif parsed.path == "/":
                self._send({
                    "name": "pdfnote local API",
                    "endpoints": ["/health", "/tools", "/search?q=", "/notes",
                                  "/reading", "/documents", "/tags",
                                  "POST /add", "POST /open"],
                })
            else:
                self._send({"error": "not found"}, 404)
        except Exception as exc:  # 1リクエストの失敗でサーバを落とさない
            self._send({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as exc:
            self._send({"error": f"JSONが読めません: {exc}"}, 400)
            return
        try:
            if parsed.path == "/add":
                self._send(self.library.add(
                    payload["path"],
                    payload.get("tags") or [],
                    bool(payload.get("open", False)),
                    payload.get("links") or [],
                ))
            elif parsed.path == "/open":
                self._send(self.library.open_at(
                    int(payload["doc_id"]), int(payload.get("page", 1))
                ))
            elif parsed.path == "/search":
                self._send(self.library.search(
                    payload.get("query", ""), payload.get("tag"),
                    int(payload.get("limit", 10)),
                ))
            else:
                self._send({"error": "not found"}, 404)
        except Exception as exc:
            self._send({"error": f"{type(exc).__name__}: {exc}"}, 500)


def serve(db_path: Path, port: int = DEFAULT_PORT) -> None:
    boot = db.connect(db_path)
    rebuilt = db.ensure_index_current(boot)
    boot.close()
    if rebuilt:
        print(f"  検索索引を作り直しました（{rebuilt} 件）")

    Handler.library = Library(db_path)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"pdfnote API: http://127.0.0.1:{port}")
    print(f"  DB   : {db_path}")
    print(f"  道具 : http://127.0.0.1:{port}/tools")
    print("  Ctrl+C で終了")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n終了しました")
    finally:
        httpd.server_close()
