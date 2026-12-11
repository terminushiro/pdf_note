"""PDF からテキストと座標を取り出す。

重要: テキストは get_text_bounded() ではなく get_text_range(0, n) で取る。
前者は日本語PDFで文字数がずれ（実測 2193 -> 2182）、
文字インデックスとテキストのオフセットが一致しなくなる。
このオフセットが崩れるとハイライト位置が全部ずれるので、ここは譲れない。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pypdfium2 as pdfium

# チャンクの目標文字数。マニュアルは1段落が短いので小さめに取る。
TARGET_CHARS = 320
MAX_CHARS = 600


@dataclass
class Chunk:
    page_no: int
    idx: int
    char_start: int
    char_end: int
    text: str
    bbox: tuple[float, float, float, float] | None = None


@dataclass
class Page:
    page_no: int
    width: float
    height: float
    char_count: int
    text: str
    chunks: list[Chunk] = field(default_factory=list)


@dataclass
class Document:
    path: Path
    title: str
    author: str
    page_count: int
    pages: list[Page] = field(default_factory=list)


def _line_spans(text: str) -> list[tuple[int, int]]:
    """テキストを行に分割し (start, end) を返す。オフセットは原文のまま保つ。"""
    spans: list[tuple[int, int]] = []
    start = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\r" or ch == "\n":
            end = i
            if ch == "\r" and i + 1 < n and text[i + 1] == "\n":
                i += 1
            i += 1
            spans.append((start, end))
            start = i
        else:
            i += 1
    if start < n:
        spans.append((start, n))
    return spans


def _chunk_page(page_no: int, text: str) -> list[Chunk]:
    """行を貯めながら段落境界か目標文字数で切る。"""
    chunks: list[Chunk] = []
    buf_start: int | None = None
    buf_end = 0

    def flush() -> None:
        nonlocal buf_start, buf_end
        if buf_start is None:
            return
        body = text[buf_start:buf_end]
        if body.strip():
            chunks.append(
                Chunk(
                    page_no=page_no,
                    idx=len(chunks),
                    char_start=buf_start,
                    char_end=buf_end,
                    text=body.strip(),
                )
            )
        buf_start = None
        buf_end = 0

    for start, end in _line_spans(text):
        line = text[start:end]
        if not line.strip():
            flush()  # 空行は段落の切れ目
            continue
        if buf_start is None:
            buf_start = start
        buf_end = end
        length = buf_end - buf_start
        if length >= TARGET_CHARS:
            flush()
        elif length >= MAX_CHARS:
            flush()
    flush()
    return chunks


def _union_bbox(
    textpage, char_start: int, char_end: int, char_count: int
) -> tuple[float, float, float, float] | None:
    """文字範囲を覆う矩形。空白は面積0の箱を返すので除外する。"""
    lo = max(0, char_start)
    hi = min(char_count, char_end)
    x0 = y0 = float("inf")
    x1 = y1 = float("-inf")
    found = False
    for i in range(lo, hi):
        left, bottom, right, top = textpage.get_charbox(i)
        # PDF によっては上下が反転して返ることがあるので正規化する
        cx0, cx1 = min(left, right), max(left, right)
        cy0, cy1 = min(bottom, top), max(bottom, top)
        if cx1 - cx0 <= 0 or cy1 - cy0 <= 0:
            continue
        x0, y0 = min(x0, cx0), min(y0, cy0)
        x1, y1 = max(x1, cx1), max(y1, cy1)
        found = True
    return (x0, y0, x1, y1) if found else None


def char_rects(
    textpage, char_start: int, char_end: int, char_count: int
) -> list[tuple[float, float, float, float]]:
    """行ごとに分けた矩形。ビューアがハイライトを描くときに使う。"""
    rects: list[tuple[float, float, float, float]] = []
    cur: list[float] | None = None
    last_y: float | None = None
    for i in range(max(0, char_start), min(char_count, char_end)):
        left, bottom, right, top = textpage.get_charbox(i)
        cx0, cx1 = min(left, right), max(left, right)
        cy0, cy1 = min(bottom, top), max(bottom, top)
        if cx1 - cx0 <= 0 or cy1 - cy0 <= 0:
            continue
        # ベースラインが変われば行が変わったとみなす
        if cur is None or last_y is None or abs(cy0 - last_y) > (cy1 - cy0) * 0.5:
            if cur is not None:
                rects.append(tuple(cur))  # type: ignore[arg-type]
            cur = [cx0, cy0, cx1, cy1]
        else:
            cur[0] = min(cur[0], cx0)
            cur[1] = min(cur[1], cy0)
            cur[2] = max(cur[2], cx1)
            cur[3] = max(cur[3], cy1)
        last_y = cy0
    if cur is not None:
        rects.append(tuple(cur))  # type: ignore[arg-type]
    return rects


TEXT_SUFFIXES = {".md", ".markdown", ".txt"}
MARKDOWN_SUFFIXES = {".md", ".markdown"}


def _markdown_to_plain(source: str) -> str:
    """Markdown を「画面に出るのと同じ文字列」に落とす。

    Qt の変換をそのまま使う。ビューアも同じ QTextDocument で描くので、
    ここで得た文字位置が画面上の位置とそのまま一致する。
    検索もノートも同じ座標系に乗るのはこのおかげ。
    QApplication は要らない（実測で確認済み）。
    """
    from PySide6.QtGui import QTextDocument

    document = QTextDocument()
    document.setMarkdown(source)
    return document.toPlainText()


def _text_title(path: Path, source: str) -> str:
    """先頭の見出しを表題にする。無ければファイル名。"""
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if heading:
                return heading[:120]
        if stripped:
            break
    return path.stem


def extract_text(path: str | Path) -> Document:
    """Markdown / テキストを1ページの文書として扱う。"""
    path = Path(path)
    source = path.read_text(encoding="utf-8", errors="replace")
    text = (
        _markdown_to_plain(source)
        if path.suffix.lower() in MARKDOWN_SUFFIXES
        else source
    )
    page = Page(page_no=1, width=0.0, height=0.0, char_count=len(text), text=text)
    page.chunks = _chunk_page(1, text)
    return Document(
        path=path,
        title=_text_title(path, source),
        author="",
        page_count=1,
        pages=[page],
    )


def extract(path: str | Path, with_bbox: bool = True) -> Document:
    path = Path(path)
    if path.suffix.lower() in TEXT_SUFFIXES:
        return extract_text(path)

    pdf = pdfium.PdfDocument(str(path))
    try:
        meta = pdf.get_metadata_dict()
        title = (meta.get("Title") or "").strip() or path.stem
        author = (meta.get("Author") or "").strip()
        doc = Document(
            path=path, title=title, author=author, page_count=len(pdf), pages=[]
        )

        for page_no in range(1, len(pdf) + 1):
            page = pdf[page_no - 1]
            textpage = page.get_textpage()
            try:
                count = textpage.count_chars()
                text = textpage.get_text_range(0, count) if count else ""
                width, height = page.get_size()
                p = Page(
                    page_no=page_no,
                    width=width,
                    height=height,
                    char_count=count,
                    text=text,
                )
                p.chunks = _chunk_page(page_no, text)
                if with_bbox:
                    for chunk in p.chunks:
                        chunk.bbox = _union_bbox(
                            textpage, chunk.char_start, chunk.char_end, count
                        )
                doc.pages.append(p)
            finally:
                textpage.close()
                page.close()
        return doc
    finally:
        pdf.close()
