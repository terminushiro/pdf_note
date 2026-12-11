"""Markdown / テキストの表示。

PDFと違ってページも座標も無いので、ページ描画とは別のウィジェットにする。
ただし **文字位置の意味はPDFと揃えてある**。取り込み時に
`QTextDocument.setMarkdown().toPlainText()` の結果を保存しており、
ここでも同じ QTextDocument で描くので、その文字位置が画面上の位置と一致する。
だからノートも検索ハイライトもPDFと同じ仕組みで動く。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QTextBrowser, QTextEdit

from .pageview import COLORS, QUERY_MATCH, fold


class TextView(QTextBrowser):
    # PDF側と同じ形にしておく（先頭はページ番号。テキストは常に1）。
    # 呼び出し側が分岐せずに済む。
    selectionMade = Signal(int, int, int, str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setOpenExternalLinks(True)
        self.setReadOnly(True)
        self.document().setDocumentMargin(28)
        self.selectionChanged.connect(self._on_selection)

        self._highlights: list[tuple[int, int, str]] = []
        self._matches: list[tuple[int, int]] = []
        self._match_index = -1
        self._plain = ""
        self.base_point_size = 11.0
        self.zoom = 1.0

    # ---- 読み込み ---------------------------------------------------------

    def load(self, path: str) -> None:
        source = open(path, encoding="utf-8", errors="replace").read()
        if path.lower().endswith((".md", ".markdown")):
            self.setMarkdown(source)
        else:
            self.setPlainText(source)
        self._plain = self.toPlainText()
        self._highlights = []
        self._matches = []
        self._match_index = -1
        self.apply_theme_colors()

    @property
    def plain_text(self) -> str:
        return self._plain

    def apply_theme_colors(self, colors: dict[str, str] | None = None) -> None:
        if colors:
            self.setStyleSheet(
                f"QTextBrowser {{ background: {colors['base']};"
                f" color: {colors['text']}; border: none; }}"
            )
        self.set_zoom(self.zoom)

    def set_zoom(self, zoom: float) -> None:
        self.zoom = max(0.5, min(3.0, zoom))
        font = self.font()
        font.setPointSizeF(self.base_point_size * self.zoom)
        self.setFont(font)
        self._repaint_selections()

    # ---- ハイライト -------------------------------------------------------

    def set_highlights(self, marks: list[tuple[int, int, str]]) -> None:
        self._highlights = marks
        self._repaint_selections()

    def highlight_query(self, query: str) -> int:
        self._matches = []
        self._match_index = -1
        query = query.strip()
        if query and self._plain:
            hay, needle = fold(self._plain), fold(query)
            if len(hay) == len(self._plain):
                start = 0
                while (pos := hay.find(needle, start)) >= 0:
                    self._matches.append((pos, pos + len(needle)))
                    start = pos + max(1, len(needle))
        self._repaint_selections()
        return len(self._matches)

    @property
    def match_count(self) -> int:
        return len(self._matches)

    @property
    def match_index(self) -> int:
        return self._match_index

    def focus_match(self, index: int) -> bool:
        if not 0 <= index < len(self._matches):
            return False
        self._match_index = index
        start, end = self._matches[index]
        cursor = self.textCursor()
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)
        self.ensureCursorVisible()
        return True

    def _selection(self, start: int, end: int, color: QColor) -> QTextEdit.ExtraSelection:
        selection = QTextEdit.ExtraSelection()
        fmt = QTextCharFormat()
        fmt.setBackground(color)
        selection.format = fmt
        cursor = QTextCursor(self.document())
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        selection.cursor = cursor
        return selection

    def _repaint_selections(self) -> None:
        out = [
            self._selection(s, e, COLORS.get(c, COLORS["yellow"]))
            for s, e, c in self._highlights
        ]
        out += [self._selection(s, e, QUERY_MATCH) for s, e in self._matches]
        self.setExtraSelections(out)

    # ---- 選択 -------------------------------------------------------------

    def _on_selection(self) -> None:
        cursor = self.textCursor()
        if not cursor.hasSelection():
            return
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        self.selectionMade.emit(1, start, end, cursor.selection().toPlainText())

    def select_range(self, start: int, end: int) -> None:
        cursor = self.textCursor()
        cursor.setPosition(max(0, start))
        cursor.setPosition(min(len(self._plain), end),
                           QTextCursor.MoveMode.KeepAnchor)
        self.blockSignals(True)
        self.setTextCursor(cursor)
        self.blockSignals(False)
        self.ensureCursorVisible()

    def clear_selection(self) -> None:
        cursor = self.textCursor()
        cursor.clearSelection()
        self.blockSignals(True)
        self.setTextCursor(cursor)
        self.blockSignals(False)

    def copy_selection(self) -> bool:
        if not self.textCursor().hasSelection():
            return False
        self.copy()
        return True

    def selection_bbox(self):
        """PDF側と同じ名前で呼べるように。テキストに矩形は無い。"""
        return None
