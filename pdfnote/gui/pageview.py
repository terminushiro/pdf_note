"""連続スクロールのページ表示。

全ページを縦に並べた1枚のキャンバスとして扱う。ウィジェットの大きさは
全ページ分の高さを持つが、**描くのは見えているページだけ**。
paintEvent に渡される露出矩形と重なるページだけを描画・キャッシュする。

PDF座標は左下原点・Y上向き、ウィジェットは左上原点・Y下向き。
変換は page_rect() / to_pdf() に閉じ込めてある。

テキスト選択は1ページ内に限る。ノートが「ページ＋文字位置」で記録される以上、
ページをまたいだ選択には置き場所が無いため。
"""

from __future__ import annotations

import pypdfium2 as pdfium
from PIL import ImageOps
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QScrollArea, QWidget

from ..extract import char_rects

COLORS = {
    "yellow": QColor(255, 214, 0, 90),
    "green": QColor(64, 200, 120, 90),
    "blue": QColor(70, 150, 255, 90),
    "pink": QColor(255, 105, 160, 90),
}
SELECTION = QColor(70, 130, 255, 80)
QUERY_MATCH = QColor(255, 140, 0, 95)

SUPERSAMPLE = 2.0
GAP = 14          # ページ間の隙間（論理ピクセル）
KEEP_RENDERED = 6  # 画面外でも残しておくページ数
KEEP_TEXT = 8      # textpage を開いたままにするページ数

# 全角英数→半角。1文字が1文字に対応するので文字オフセットが動かない。
_WIDTH_MAP = {c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)}
_WIDTH_MAP[0x3000] = 0x20


def fold(text: str) -> str:
    """検索用の正規化。**文字数を変えないものだけ**。"""
    return text.translate(_WIDTH_MAP).lower()


class PageCanvas(QWidget):
    selectionChanged = Signal(int, int, int, str)  # page_no, start, end, text
    pageChanged = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.IBeamCursor)

        self._pdf: pdfium.PdfDocument | None = None
        self._sizes: list[tuple[float, float]] = []   # PDF単位
        self._tops: list[float] = []                  # 論理ピクセル
        self._page_texts: dict[int, str] = {}

        self._pixmaps: dict[int, QPixmap] = {}
        self._pix_key: dict[int, tuple] = {}
        self._text_cache: dict[int, tuple] = {}       # page_no -> (textpage, boxes)

        self.zoom = 1.25
        self.invert = False
        self.supersample = SUPERSAMPLE
        self.page_no = 1

        self._sel: tuple[int, int, int] | None = None   # page_no, start, end
        self._anchor: tuple[int, int] | None = None
        self._highlights: dict[int, list[tuple[int, int, str]]] = {}
        self._matches: list[tuple[int, int, int]] = []
        self._match_index = -1
        self._query = ""

    # ---- 読み込み ---------------------------------------------------------

    def load(self, path: str, page_texts: dict[int, str] | None = None) -> None:
        self.close_document()
        self._pdf = pdfium.PdfDocument(path)
        # get_page_size は page を開かない。全ページ分でも実測0.5ms/11枚。
        self._sizes = [self._pdf.get_page_size(i) for i in range(len(self._pdf))]
        self._page_texts = dict(page_texts or {})
        self.page_no = 1
        self._relayout()

    def close_document(self) -> None:
        for page, textpage, _ in self._text_cache.values():
            textpage.close()
            page.close()
        self._text_cache.clear()
        self._pixmaps.clear()
        self._pix_key.clear()
        if self._pdf is not None:
            self._pdf.close()
            self._pdf = None
        self._sizes = []
        self._tops = []
        self._page_texts = {}
        self._sel = None
        self._matches = []
        self._match_index = -1
        self._highlights = {}

    @property
    def page_count(self) -> int:
        return len(self._sizes)

    # ---- レイアウト -------------------------------------------------------

    def _relayout(self) -> None:
        """全ページを縦に積み、ウィジェットの大きさを決める。"""
        self._pixmaps.clear()
        self._pix_key.clear()
        if not self._sizes:
            self.setFixedSize(1, 1)
            self.update()
            return
        width = max(w for w, _ in self._sizes) * self.zoom
        tops: list[float] = []
        y = float(GAP)
        for _, height in self._sizes:
            tops.append(y)
            y += height * self.zoom + GAP
        self._tops = tops
        self.setFixedSize(int(round(width)) + GAP * 2, int(round(y)))
        self.update()

    def page_rect(self, index: int) -> QRectF:
        """ページ index（0始まり）のウィジェット座標での矩形。"""
        w, h = self._sizes[index]
        width = w * self.zoom
        left = (self.width() - width) / 2
        return QRectF(left, self._tops[index], width, h * self.zoom)

    def page_top(self, page_no: int) -> int:
        index = max(0, min(len(self._tops) - 1, page_no - 1))
        return int(self._tops[index]) - GAP if self._tops else 0

    def visible_pages(self, rect: QRectF) -> list[int]:
        """矩形と重なるページ番号（1始まり）。"""
        out = []
        for index in range(len(self._sizes)):
            page = self.page_rect(index)
            if page.bottom() < rect.top():
                continue
            if page.top() > rect.bottom():
                break
            out.append(index + 1)
        return out

    def page_at(self, y: float) -> int:
        """その高さにあるページ。隙間なら直前のページ扱い。"""
        for index in range(len(self._sizes)):
            if y <= self.page_rect(index).bottom():
                return index + 1
        return max(1, len(self._sizes))

    # ---- 表示設定 ---------------------------------------------------------

    def set_zoom(self, zoom: float) -> None:
        self.zoom = max(0.15, min(6.0, zoom))
        self._relayout()

    def fit_width(self, available: int) -> None:
        if self._sizes:
            widest = max(w for w, _ in self._sizes)
            self.set_zoom((available - GAP * 2 - 20) / widest)

    def set_invert(self, invert: bool) -> None:
        self.invert = invert
        self._pixmaps.clear()
        self._pix_key.clear()
        self.update()

    def set_supersample(self, factor: float) -> None:
        self.supersample = max(1.0, min(4.0, factor))
        self._pixmaps.clear()
        self._pix_key.clear()
        self.update()

    def set_highlights(self, by_page: dict[int, list[tuple[int, int, str]]]) -> None:
        self._highlights = by_page
        self.update()

    # ---- ページの中身（遅延で開く） ---------------------------------------

    def _text_for(self, page_no: int) -> tuple:
        """textpage と文字ボックス。開いたものは少しだけ持ち回す。

        **page を先に閉じてはいけない。** pypdfium2 は親を閉じると
        そこから取った textpage も無効になり、あとで矩形を引いた瞬間に落ちる。
        page と textpage は必ず組で保持し、組で閉じる。
        """
        cached = self._text_cache.get(page_no)
        if cached is not None:
            return cached[1], cached[2]

        page = self._pdf[page_no - 1]
        textpage = page.get_textpage()
        boxes = [textpage.get_charbox(i) for i in range(textpage.count_chars())]
        self._text_cache[page_no] = (page, textpage, boxes)

        if len(self._text_cache) > KEEP_TEXT:
            # いま取ったページは捨てない。呼び出し側が直後に使う。
            candidates = [p for p in self._text_cache if p != page_no]
            for old in sorted(candidates, key=lambda p: abs(p - page_no))[
                KEEP_TEXT - 1:
            ]:
                old_page, old_textpage, _ = self._text_cache.pop(old)
                old_textpage.close()
                old_page.close()
        return textpage, boxes

    def page_text(self, page_no: int) -> str:
        """本文。取り込み時にDBへ入れたものを使い、無ければ実物から取る。"""
        text = self._page_texts.get(page_no)
        if text is None:
            textpage, boxes = self._text_for(page_no)
            text = textpage.get_text_range(0, len(boxes))
            self._page_texts[page_no] = text
        return text

    def _pixmap_for(self, page_no: int) -> QPixmap:
        dpr = self.devicePixelRatioF() or 1.0
        density = dpr * self.supersample
        key = (round(self.zoom, 4), self.invert, density)
        if self._pix_key.get(page_no) == key:
            return self._pixmaps[page_no]

        page = self._pdf[page_no - 1]
        pil = page.render(scale=self.zoom * density).to_pil().convert("RGB")
        page.close()
        if self.invert:
            pil = ImageOps.invert(pil)
        image = QImage(
            pil.tobytes("raw", "RGB"), pil.width, pil.height,
            pil.width * 3, QImage.Format.Format_RGB888,
        ).copy()
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(density)
        self._pixmaps[page_no] = pixmap
        self._pix_key[page_no] = key

        if len(self._pixmaps) > KEEP_RENDERED:
            for old in sorted(self._pixmaps, key=lambda p: abs(p - self.page_no))[
                KEEP_RENDERED:
            ]:
                self._pixmaps.pop(old, None)
                self._pix_key.pop(old, None)
        return pixmap

    # ---- 描画 -------------------------------------------------------------

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        if self._pdf is None:
            return

        exposed = QRectF(event.rect())
        for page_no in self.visible_pages(exposed):
            rect = self.page_rect(page_no - 1)
            painter.drawPixmap(rect.topLeft(), self._pixmap_for(page_no))
            painter.setPen(Qt.PenStyle.NoPen)
            self._paint_overlays(painter, page_no, rect)

    def _paint_overlays(self, painter: QPainter, page_no: int, rect: QRectF) -> None:
        marks = self._highlights.get(page_no)
        matches = [m for m in self._matches if m[0] == page_no]
        selected = self._sel if self._sel and self._sel[0] == page_no else None
        if not marks and not matches and not selected:
            return

        textpage, boxes = self._text_for(page_no)
        count = len(boxes)

        def draw(start: int, end: int) -> None:
            for box in char_rects(textpage, start, end, count):
                painter.drawRect(self._to_widget(page_no, rect, *box))

        for start, end, color in marks or ():
            painter.setBrush(COLORS.get(color, COLORS["yellow"]))
            draw(start, end)

        painter.setBrush(QUERY_MATCH)
        for _, start, end in matches:
            draw(start, end)

        if selected:
            painter.setBrush(SELECTION)
            draw(selected[1], selected[2])

    def _to_widget(self, page_no: int, rect: QRectF,
                   x0: float, y0: float, x1: float, y1: float) -> QRectF:
        height = self._sizes[page_no - 1][1]
        z = self.zoom
        return QRectF(
            rect.left() + x0 * z,
            rect.top() + (height - y1) * z,
            (x1 - x0) * z,
            (y1 - y0) * z,
        )

    # ---- 検索 -------------------------------------------------------------

    def highlight_query(self, query: str) -> int:
        """文書全体からヒットを拾う。ページ本文はDB由来なのでPDFを開かずに済む。"""
        self._query = query.strip()
        self._matches = []
        self._match_index = -1
        if self._query and self._pdf is not None:
            needle = fold(self._query)
            for page_no in range(1, self.page_count + 1):
                text = self._page_texts.get(page_no)
                if text is None:
                    continue  # DBに無いページは表示時に拾う
                hay = fold(text)
                if len(hay) != len(text):
                    continue
                start = 0
                while (pos := hay.find(needle, start)) >= 0:
                    self._matches.append((page_no, pos, pos + len(needle)))
                    start = pos + max(1, len(needle))
        self.update()
        return len(self._matches)

    @property
    def match_count(self) -> int:
        return len(self._matches)

    @property
    def match_index(self) -> int:
        return self._match_index

    def focus_match(self, index: int) -> tuple[int, QRectF] | None:
        """そのヒットを選択する。戻り値は (ページ番号, ウィジェット座標の矩形)。"""
        if not 0 <= index < len(self._matches):
            return None
        page_no, start, end = self._matches[index]
        self._match_index = index
        self._sel = (page_no, start, end)
        self.update()
        textpage, boxes = self._text_for(page_no)
        rects = char_rects(textpage, start, end, len(boxes))
        rect = self.page_rect(page_no - 1)
        if not rects:
            return page_no, rect
        return page_no, self._to_widget(page_no, rect, *rects[0])

    # ---- 選択 -------------------------------------------------------------

    def selected(self) -> tuple[int, int, int] | None:
        return self._sel

    def selected_text(self) -> str:
        if not self._sel:
            return ""
        page_no, start, end = self._sel
        textpage, _ = self._text_for(page_no)
        return textpage.get_text_range(start, end - start)

    def clear_selection(self) -> None:
        self._sel = None
        self.update()

    def select_range(self, page_no: int, start: int, end: int) -> None:
        self._sel = (page_no, start, end)
        self.update()

    def selection_bbox(self) -> tuple[float, float, float, float] | None:
        if not self._sel:
            return None
        page_no, start, end = self._sel
        _, boxes = self._text_for(page_no)
        valid = [
            b for b in boxes[start:end]
            if b[2] - b[0] > 0 and b[3] - b[1] > 0
        ]
        if not valid:
            return None
        return (min(b[0] for b in valid), min(b[1] for b in valid),
                max(b[2] for b in valid), max(b[3] for b in valid))

    def copy_selection(self) -> bool:
        text = self.selected_text().strip()
        if not text:
            return False
        QGuiApplication.clipboard().setText(text)
        return True

    def _char_at(self, point: QPointF, page_no: int) -> int | None:
        _, boxes = self._text_for(page_no)
        if not boxes:
            return None
        rect = self.page_rect(page_no - 1)
        height = self._sizes[page_no - 1][1]
        x = (point.x() - rect.left()) / self.zoom
        y = height - (point.y() - rect.top()) / self.zoom

        best, best_dist = None, float("inf")
        for i, (bx0, by0, bx1, by1) in enumerate(boxes):
            x0, x1 = min(bx0, bx1), max(bx0, bx1)
            y0, y1 = min(by0, by1), max(by0, by1)
            if x0 <= x <= x1 and y0 <= y <= y1:
                return i
            dx = max(x0 - x, 0.0, x - x1)
            dy = max(y0 - y, 0.0, y - y1)
            dist = dx * dx + dy * dy
            if dist < best_dist:
                best, best_dist = i, dist
        return best

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton or self._pdf is None:
            return
        page_no = self.page_at(event.position().y())
        index = self._char_at(event.position(), page_no)
        self._anchor = (page_no, index) if index is not None else None
        self._sel = None
        self.update()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._anchor is None:
            return
        page_no, anchor = self._anchor
        # 選択は開始したページ内に限る。ノートがページ単位で記録されるため。
        index = self._char_at(event.position(), page_no)
        if index is None:
            return
        start, end = sorted((anchor, index))
        self._sel = (page_no, start, end + 1)
        self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._anchor is None:
            return
        self._anchor = None
        if self._sel:
            page_no, start, end = self._sel
            self.selectionChanged.emit(page_no, start, end, self.selected_text())

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        """行まるごと選択。1文字ずつドラッグしなくて済むように。"""
        if self._pdf is None:
            return
        page_no = self.page_at(event.position().y())
        index = self._char_at(event.position(), page_no)
        if index is None:
            return
        text = self.page_text(page_no)
        start = text.rfind("\n", 0, index) + 1
        end = text.find("\n", index)
        end = len(text) if end < 0 else end
        self._sel = (page_no, start, end)
        self.update()
        self.selectionChanged.emit(page_no, start, end, self.selected_text())

    # ---- 現在ページ -------------------------------------------------------

    def update_current_page(self, viewport_top: float, viewport_height: float) -> None:
        """見えている中で主役のページを現在ページとする。"""
        if not self._sizes:
            return
        page_no = self.page_at(viewport_top + viewport_height * 0.35)
        if page_no != self.page_no:
            self.page_no = page_no
            self.pageChanged.emit(page_no)


class PageScroll(QScrollArea):
    """連続スクロールの器。Ctrl+ホイールで拡大縮小する。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(False)
        self.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.verticalScrollBar().valueChanged.connect(self._track_page)
        # 幅に合わせたまま追従する。開いた直後はレイアウトが確定しておらず、
        # 1回きりの fit_width だと呼ぶ時機で倍率が変わってしまう。
        self.auto_fit = True
        self._fitting = False

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.refit()

    def refit(self) -> None:
        canvas = self.canvas()
        if not self.auto_fit or self._fitting or canvas is None:
            return
        if not canvas.page_count:
            return
        self._fitting = True
        try:
            canvas.fit_width(self.viewport().width())
        finally:
            self._fitting = False

    def canvas(self) -> PageCanvas | None:
        widget = self.widget()
        return widget if isinstance(widget, PageCanvas) else None

    def _track_page(self) -> None:
        canvas = self.canvas()
        if canvas is not None:
            canvas.update_current_page(
                self.verticalScrollBar().value(), self.viewport().height()
            )

    def scroll_to_page(self, page_no: int) -> None:
        canvas = self.canvas()
        if canvas is None:
            return
        bar = self.verticalScrollBar()
        bar.setValue(max(bar.minimum(), min(bar.maximum(), canvas.page_top(page_no))))

    def scroll_to(self, y: float, margin_ratio: float = 0.3) -> None:
        bar = self.verticalScrollBar()
        target = int(y) - int(self.viewport().height() * margin_ratio)
        bar.setValue(max(bar.minimum(), min(bar.maximum(), target)))

    def wheelEvent(self, event) -> None:  # noqa: N802
        canvas = self.canvas()
        if canvas is not None and (
            event.modifiers() & Qt.KeyboardModifier.ControlModifier
        ):
            delta = event.angleDelta().y()
            if delta:
                self.zoom_around_cursor(canvas, 1.1 if delta > 0 else 1 / 1.1)
            event.accept()
            return
        super().wheelEvent(event)

    def zoom_around_cursor(self, canvas: PageCanvas, factor: float) -> None:
        """拡大しても今見ている場所を見失わないよう、位置を保つ。"""
        self.auto_fit = False  # 手で倍率を決めたら幅追従はやめる
        bar = self.verticalScrollBar()
        before = bar.value()
        page_no = canvas.page_at(before)
        offset = before - canvas.page_top(page_no)
        canvas.set_zoom(canvas.zoom * factor)
        QTimer.singleShot(0, lambda: bar.setValue(
            canvas.page_top(page_no) + int(offset * factor)
        ))
