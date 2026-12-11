"""CLI。GUI を作る前に、ここだけで取り込みと検索が完結する。

  python -m pdfnote index  <フォルダ>
  python -m pdfnote search <クエリ>
  python -m pdfnote docs
  python -m pdfnote stats
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import db, indexer, notes, search


_migrated = False


def _resolve_db(args) -> Path:
    """既定は個人ライブラリ1つ。--library でフォルダ単位に分けられる。"""
    global _migrated
    if getattr(args, "db", None):
        return Path(args.db)
    if getattr(args, "library", None):
        return db.default_db_path(args.library)
    target = db.user_db_path()
    if not _migrated:
        _migrated = True
        source = db.migrate_legacy(target)
        if source:
            print(f"  旧ライブラリを引き継ぎました: {source}")
    return target


def cmd_index(args) -> int:
    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"フォルダが見つかりません: {root}", file=sys.stderr)
        return 1
    con = db.connect(_resolve_db(args))

    def progress(path: Path, outcome: str) -> None:
        mark = {"added": "+", "updated": "~", "skipped": ".", "failed": "!"}[outcome]
        if outcome != "skipped" or args.verbose:
            print(f"  {mark} {path.name}")

    print(f"取り込み: {root}")
    result = indexer.index_folder(con, root, recursive=not args.no_recursive,
                                  progress=progress)
    removed = indexer.prune_missing(con) if args.prune else []

    print(
        f"\n新規 {result.added} / 更新 {result.updated} / 変更なし {result.skipped}"
        f" / 失敗 {len(result.failed)}"
    )
    if removed:
        print(f"消えた文書を削除: {len(removed)} 件")
    for path, err in result.failed:
        print(f"  ! {path.name}: {err}", file=sys.stderr)

    # 一度取り込んだ場所は以後の「更新」で自動的に見に行く
    from . import watch

    watch.add_folder(con, args.root, recursive=not args.no_recursive)

    # WAL に取り残さず本体へ書き切る。-wal が外部要因で消えても失われないように。
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    print(f"DB: {_resolve_db(args)}")
    return 0


def cmd_search(args) -> int:
    con = db.connect(_resolve_db(args))
    hits = search.search(con, args.query, limit=args.limit)
    if not hits:
        print("ヒットなし")
        return 0
    for i, hit in enumerate(hits, 1):
        kind = "メモ" if hit.kind == "note" else "本文"
        print(f"\n[{i}] {kind}  {hit.doc_title}  p.{hit.page_no}")
        print(f"    {hit.text}")
        if args.paths:
            print(f"    {hit.doc_path}")
    print(f"\n{len(hits)} 件")
    return 0


def cmd_docs(args) -> int:
    con = db.connect(_resolve_db(args))
    rows = con.execute(
        """SELECT d.id, d.title, d.page_count, d.path,
                  (SELECT COUNT(*) FROM notes n WHERE n.doc_id=d.id) AS note_count
             FROM documents d ORDER BY d.title"""
    ).fetchall()
    if not rows:
        print("まだ何も取り込まれていません")
        return 0
    for row in rows:
        note = f"  メモ{row['note_count']}" if row["note_count"] else ""
        print(f"  #{row['id']:<4} {row['title']}  ({row['page_count']}p){note}")
    print(f"\n{len(rows)} 文書")
    return 0


def cmd_stats(args) -> int:
    con = db.connect(_resolve_db(args))
    q = lambda sql: con.execute(sql).fetchone()[0]  # noqa: E731
    print(f"  文書      {q('SELECT COUNT(*) FROM documents')}")
    print(f"  ページ    {q('SELECT COUNT(*) FROM pages')}")
    print(f"  チャンク  {q('SELECT COUNT(*) FROM chunks')}")
    print(f"  メモ      {q('SELECT COUNT(*) FROM notes')}")
    print(f"  総文字数  {q('SELECT COALESCE(SUM(char_count),0) FROM pages'):,}")
    recent = notes.recent_reading(con, limit=3)
    if recent:
        print("\n  最近読んだもの")
        for row in recent:
            print(f"    {row['title']}  p.{row['page_no']}/{row['page_count']}")
    print(f"\n  DB: {_resolve_db(args)}")
    return 0


def cmd_open(args) -> int:
    """ビューア（ステップ2）ができるまでの繋ぎ。既定のPDFアプリで開く。"""
    con = db.connect(_resolve_db(args))
    if args.target.isdigit():
        row = con.execute(
            "SELECT id, path, title FROM documents WHERE id=?", (int(args.target),)
        ).fetchone()
    else:
        row = con.execute(
            "SELECT id, path, title FROM documents WHERE title LIKE ? OR path LIKE ?"
            " ORDER BY title LIMIT 1",
            (f"%{args.target}%", f"%{args.target}%"),
        ).fetchone()
    if row is None:
        print(f"見つかりません: {args.target}", file=sys.stderr)
        return 1
    path = Path(row["path"])
    if not path.exists():
        print(f"ファイルが消えています: {path}", file=sys.stderr)
        return 1
    notes.set_reading_state(con, row["id"], args.page)
    print(f"開く: {row['title']}  p.{args.page}")
    os.startfile(str(path))  # noqa: S606  Windows の既定アプリに渡す
    return 0


def cmd_show(args) -> int:
    """PDFを本棚へ入れて、ビューアで開く。他のツールから呼ぶ入口。

    ビューアとローカルAPIは別プロセスで、ビューアは commands 表を1.5秒ごとに
    見て「開け」を拾う。そこで、登録と「開け」の書き込みはこのコマンドが直接行い、
    しばらく待っても誰も拾わなければ（＝ビューアが起動していない）ビューアを起動する。
    起動したビューアは、溜まっている「開け」を拾って開く。
    APIサーバー（serve）が動いていなくても使える。
    """
    import json
    import subprocess
    import time

    from .server import Library

    target = Path(args.path).expanduser()
    db_path = _resolve_db(args)
    result = Library(db_path).add(
        str(target), tags=list(args.tag or []), open_after=True,
        link_specs=[{"kind": "file", "target": link, "label": ""} for link in args.link or []],
    )
    if not result.get("ok"):
        print(result.get("error") or "取り込めませんでした", file=sys.stderr)
        return 1
    doc_id = int(result["doc_id"])
    if args.page and args.page > 1:
        con = db.connect(db_path)
        try:
            con.execute(
                "UPDATE commands SET payload=? WHERE id=(SELECT MAX(id) FROM commands"
                " WHERE kind='open' AND consumed_at IS NULL)",
                (json.dumps({"doc_id": doc_id, "page": int(args.page)}),),
            )
            con.commit()
        finally:
            con.close()
    print(f"本棚に入れました: #{doc_id} {result.get('title', '')}")

    # 起動中のビューアが拾うか見る（ポーリング間隔 1.5 秒の2回ぶん）。
    deadline = time.monotonic() + max(0.0, float(args.wait))
    while time.monotonic() < deadline:
        if _open_command_consumed(db_path, doc_id):
            print("起動中のビューアで開きました")
            return 0
        time.sleep(0.25)
    if args.no_launch:
        print("ビューアが起動していません（起動すると開きます）")
        return 0

    executable = Path(sys.executable)
    windowless = executable.with_name("pythonw.exe")
    command = [str(windowless if windowless.exists() else executable), "-m", "pdfnote", "gui"]
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(  # noqa: S603  自分自身のビューアを起動するだけ
        command, cwd=str(Path(__file__).resolve().parent.parent),
        creationflags=flags, close_fds=True,
    )
    print("ビューアを起動しました（数秒で開きます）")
    return 0


def _open_command_consumed(db_path: Path, doc_id: int) -> bool:
    """その文書を開く指示が、もう拾われたか。"""
    import json

    con = db.connect(db_path)
    try:
        rows = con.execute(
            "SELECT payload, consumed_at FROM commands WHERE kind='open'"
            " ORDER BY id DESC LIMIT 5"
        ).fetchall()
    finally:
        con.close()
    for row in rows:
        try:
            if int(json.loads(row["payload"]).get("doc_id")) == doc_id:
                return row["consumed_at"] is not None
        except (TypeError, ValueError):
            continue
    return False


def cmd_gui(args) -> int:
    from .gui import run

    return run(_resolve_db(args))


def cmd_remove(args) -> int:
    """本棚から外す。PDFファイルには触らない。"""
    from . import ignore

    con = db.connect(_resolve_db(args))
    if args.target.isdigit():
        rows = con.execute(
            "SELECT id, title, path FROM documents WHERE id=?", (int(args.target),)
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT id, title, path FROM documents WHERE title LIKE ? OR path LIKE ?",
            (f"%{args.target}%", f"%{args.target}%"),
        ).fetchall()
    if not rows:
        print(f"見つかりません: {args.target}", file=sys.stderr)
        return 1

    print("本棚から外します（PDFファイルは残ります）:")
    for row in rows:
        print(f"  #{row['id']} {row['title']}")
    if input("よろしいですか? [y/N] ").strip().lower() not in ("y", "yes"):
        print("やめました")
        return 0

    if not args.keep_pattern:
        for row in rows:
            ignore.add_pattern(con, Path(row["path"]).name)
    removed = indexer.remove_documents(con, [r["id"] for r in rows])
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    print(f"{len(removed)} 件を外しました")
    return 0


def cmd_serve(args) -> int:
    from . import server

    server.serve(_resolve_db(args), port=args.port)
    return 0


SHELL_HELP = """
  <検索語>      本文とメモを横断検索
  <番号>        直前の検索結果をその番号で開く
  :docs         文書一覧
  :stats        統計
  :index <パス> フォルダを取り込む
  :help         このヘルプ
  :q            終了
"""


def _open_hit(con, hit) -> None:
    path = Path(hit.doc_path)
    if not path.exists():
        print(f"  ファイルが消えています: {path}")
        return
    notes.set_reading_state(con, hit.doc_id, hit.page_no)
    print(f"  開く: {hit.doc_title}  p.{hit.page_no}")
    os.startfile(str(path))


def cmd_shell(args) -> int:
    """ダブルクリックで開く対話コンソール。ビューアができるまでの入口。"""
    db_path = _resolve_db(args)
    con = db.connect(db_path)
    docs, pages = con.execute(
        "SELECT (SELECT COUNT(*) FROM documents), (SELECT COUNT(*) FROM pages)"
    ).fetchone()

    print(f"\n  pdfnote  —  {docs} 文書 / {pages} ページ")
    print(f"  {db_path}")
    if docs == 0:
        print("\n  ライブラリが空です。まず取り込んでください:")
        print("      :index C:\\Users\\USER\\Downloads")
    else:
        print("\n  検索語を入力してください（:help でコマンド一覧、:q で終了）")

    last: list = []
    while True:
        try:
            line = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue

        if line in (":q", ":quit", ":exit"):
            return 0
        if line in (":help", ":?"):
            print(SHELL_HELP)
            continue
        if line == ":docs":
            cmd_docs(args)
            continue
        if line == ":stats":
            cmd_stats(args)
            continue
        if line.startswith(":index"):
            target = line[len(":index") :].strip().strip('"')
            if not target:
                print("  使い方: :index C:\\path\\to\\pdfs")
                continue
            index_args = argparse.Namespace(
                db=args.db, library=args.library, root=target,
                no_recursive=False, prune=False, verbose=False,
            )
            cmd_index(index_args)
            con = db.connect(db_path)
            continue
        if line.startswith(":"):
            print(f"  知らないコマンドです: {line}")
            continue

        if line.isdigit():
            n = int(line)
            if 1 <= n <= len(last):
                _open_hit(con, last[n - 1])
            else:
                print("  その番号の検索結果がありません")
            continue

        last = search.search(con, line, limit=10)
        if not last:
            print("  ヒットなし")
            continue
        for i, hit in enumerate(last, 1):
            kind = "メモ" if hit.kind == "note" else "本文"
            print(f"\n [{i}] {kind}  {hit.doc_title}  p.{hit.page_no}")
            for para in hit.text.splitlines():
                if para.strip():
                    print(f"     {para.strip()}")
        print(f"\n  {len(last)} 件 — 番号を入れると開きます")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pdfnote", description="PDFノートのデータ層")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", help="DBファイルを直接指定")
    common.add_argument(
        "--library", help="フォルダ単位のライブラリを使う（<指定>/.pdfnote/library.db）"
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("index", parents=[common], help="フォルダ内のPDFを取り込む")
    p.add_argument("root", help="走査するフォルダ")
    p.add_argument("--no-recursive", action="store_true", help="直下のみ")
    p.add_argument("--prune", action="store_true", help="消えた文書をDBから削除")
    p.add_argument("-v", "--verbose", action="store_true", help="変更なしも表示")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("search", parents=[common], help="本文とメモを横断検索")
    p.add_argument("query")
    p.add_argument("-n", "--limit", type=int, default=10)
    p.add_argument("--paths", action="store_true", help="ファイルパスも表示")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("docs", parents=[common], help="取り込み済みの文書一覧")
    p.set_defaults(func=cmd_docs)

    p = sub.add_parser("stats", parents=[common], help="ライブラリの統計")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("gui", parents=[common], help="ビューアを開く")
    p.set_defaults(func=cmd_gui)

    p = sub.add_parser("remove", parents=[common], help="本棚から外す（PDFは消さない）")
    p.add_argument("target", help="文書ID、またはタイトルの一部")
    p.add_argument("--keep-pattern", action="store_true",
                   help="除外リストに追加しない（取り込み直すと戻ってくる）")
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("serve", parents=[common], help="マスコット用のローカルAPI")
    p.add_argument("--port", type=int, default=8765)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("shell", parents=[common], help="対話コンソール")
    p.set_defaults(func=cmd_shell)

    p = sub.add_parser("show", parents=[common],
                       help="PDFを本棚に入れてビューアで開く（他のツールから呼ぶ入口）")
    p.add_argument("path", help="開くPDFのパス")
    p.add_argument("--tag", action="append", help="付けるタグ（複数可、/ で階層）")
    p.add_argument("--link", action="append", help="出どころとして結ぶファイル（複数可）")
    p.add_argument("-p", "--page", type=int, default=1, help="開くページ")
    p.add_argument("--wait", type=float, default=3.5,
                   help="起動中のビューアが拾うのを待つ秒数（過ぎたら起動する）")
    p.add_argument("--no-launch", action="store_true", help="ビューアを起動しない")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("open", parents=[common], help="既定のPDFアプリで開く（暫定）")
    p.add_argument("target", help="文書ID、またはタイトルの一部")
    p.add_argument("-p", "--page", type=int, default=1, help="読書位置として記録")
    p.set_defaults(func=cmd_open)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
