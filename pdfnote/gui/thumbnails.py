"""ページのサムネイル一覧。

取り込んだPDFに目次（しおり）を持つものが1つも無かったので、
長い文書の中を見渡す手段はこれしかない。

まとめて一気に描くと開いた瞬間に固まるので、タイマーで少しずつ描く。
"""

from __future__ import annotations

import pypdfium2 as pdfium
from PIL import ImageOps
from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtWidgets import QListWidget, QListWidgetItem

WIDTH = 128           # 論理ピクセルでの横幅
BATCH = 4             # 1回のタイマーで描く枚数
INTERVAL = 16         # ms


class ThumbnailBar(QListWidget):
    pageChosen = Signal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setUniformItemSizes(True)
        self.setIconSize(QSize(WIDTH, int(WIDTH * 1.45)))
        self.setSpacing(4)
        self.setMovement(QListWidget.Movement.Static)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.itemClicked.connect(self._chosen)

        self._pdf: pdfium.PdfDocument | None = None
        self._next = 0
        self.invert = False
        self._timer = QTimer(self)
        self._timer.setInterval(INTERVAL)
        self._timer.timeout.connect(self._render_batch)

    # ---- 読み込み ---------------------------------------------------------

    def load(self, path: str, page_count: int) -> None:
        self.clear_document()
        self._pdf = pdfium.PdfDocument(path)
        for page_no in range(1, page_count + 1):
            item = QListWidgetItem(str(page_no))
            item.setData(Qt.ItemDataRole.UserRole, page_no)
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
            self.addItem(item)
        self._next = 0
        self._timer.start()

    def clear_document(self) -> None:
        self._timer.stop()
        self.clear()
        if self._pdf is not None:
            self._pdf.close()
            self._pdf = None
        self._next = 0

    def set_invert(self, invert: bool) -> None:
        """ページ反転に合わせる。描き直すので開き直しと同じ扱い。"""
        if invert == self.invert:
            return
        self.invert = invert
        self._next = 0
        if self._pdf is not None:
            self._timer.start()

    def _render_batch(self) -> None:
        if self._pdf is None or self._next >= self.count():
            self._timer.stop()
            return
        dpr = self.devicePixelRatioF() or 1.0
        for _ in range(BATCH):
            if self._next >= self.count():
                self._timer.stop()
                return
            item = self.item(self._next)
            page_no = item.data(Qt.ItemDataRole.UserRole)
            try:
                page = self._pdf[page_no - 1]
                scale = (WIDTH * dpr) / page.get_size()[0]
                pil = page.render(scale=scale).to_pil().convert("RGB")
                page.close()
                if self.invert:
                    pil = ImageOps.invert(pil)
                image = QImage(
                    pil.tobytes("raw", "RGB"), pil.width, pil.height,
                    pil.width * 3, QImage.Format.Format_RGB888,
                ).copy()
                pixmap = QPixmap.fromImage(image)
                pixmap.setDevicePixelRatio(dpr)
                item.setIcon(QIcon(pixmap))
            except Exception:
                pass  # 1ページ描けなくても一覧全体は出す
            self._next += 1

    # ---- 選択 -------------------------------------------------------------

    def _chosen(self, item: QListWidgetItem) -> None:
        self.pageChosen.emit(item.data(Qt.ItemDataRole.UserRole))

    def highlight(self, page_no: int) -> None:
        """本文側のページ移動に追従して選択を合わせる。"""
        if not 1 <= page_no <= self.count():
            return
        item = self.item(page_no - 1)
        self.blockSignals(True)
        self.setCurrentItem(item)
        self.blockSignals(False)
        self.scrollToItem(item)
