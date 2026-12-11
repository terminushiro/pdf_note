"""ビューア本体。左=本棚と検索、中央=ページ、右=ノート。"""

from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QIcon, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QHeaderView,
    QInputDialog, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
    QProgressDialog, QPushButton, QSizePolicy, QSpinBox, QSplitter,
    QStackedWidget, QTextEdit,
    QToolBar, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .. import (
    db, extract, ignore, indexer, links as links_api, notes as notes_api,
    search as search_api, tags as tags_api, watch,
)
from . import theme
from .pageview import COLORS, PageCanvas, PageScroll
from .textview import TextView
from .thumbnails import ThumbnailBar

ASSETS = Path(__file__).resolve().parent.parent.parent / "assets"

# 実画素の何倍で描くか。上げるほど文字が締まるが、描画時間とメモリが増える。
QUALITY = [("標準", 1.0), ("高", 2.0), ("最高", 3.0)]

# 本棚のまとめ方。同じタイトルのPDFが何本もあるので既定はシリーズ。
GROUPING = [("シリーズ", "series"), ("タグ", "tag"), ("フォルダ", "folder"),
            ("まとめない", "none")]
ALL_TAGS = "すべて"


class MainWindow(QMainWindow):
    def __init__(self, db_path: Path) -> None:
        super().__init__()
        self.con = db.connect(db_path)
        self.db_path = db_path
        self._rebuilt = db.ensure_index_current(self.con)
        self.doc_id: int | None = None
        self.doc_path: str | None = None
        self._pending: tuple[int, int, str] | None = None
        self._editing_id: int | None = None
        self.is_text_doc = False   # Markdown / テキストを開いているか

        self.theme_name = db.get_setting(self.con, "theme", "dark")
        self.invert_pages = db.get_setting(self.con, "invert_pages", "0") == "1"
        self.supersample = float(db.get_setting(self.con, "supersample", "2.0"))
        self.group_mode = db.get_setting(self.con, "group_mode", "series")
        self.shelf_visible = db.get_setting(self.con, "shelf_visible", "1") == "1"
        self.dedupe = db.get_setting(self.con, "dedupe", "1") == "1"
        self.tag_filter = db.get_setting(self.con, "tag_filter", ALL_TAGS)
        self.thumbs_visible = db.get_setting(self.con, "thumbs_visible", "1") == "1"
        self.note_scope = db.get_setting(self.con, "note_scope", "doc")

        self.setWindowTitle("pdfnote")
        self.resize(1500, 980)
        icon = ASSETS / "pdfnote.ico"
        if icon.exists():
            self.setWindowIcon(QIcon(str(icon)))

        self.setAcceptDrops(True)
        self._build_ui()
        self._build_shortcuts()
        self.apply_theme(self.theme_name)
        self.view.invert = self.invert_pages
        self.view.supersample = self.supersample
        self.refresh_tag_filter()
        self.refresh_documents()
        self._start_command_poll()
        self._start_folder_watch()
        QTimer.singleShot(0, self._open_first)

    # ---- フォルダの監視 ---------------------------------------------------

    def _start_folder_watch(self) -> None:
        """取り込み済みフォルダを見張り、増減があれば取り込み直す。

        変更のたびに走らせると、書き込み途中のファイルを掴んでしまう。
        少し待ってからまとめて処理する。
        """
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._folder_changed)

        self._rescan_timer = QTimer(self)
        self._rescan_timer.setSingleShot(True)
        self._rescan_timer.setInterval(2500)
        self._rescan_timer.timeout.connect(lambda: self.rescan(manual=False))

        self._refresh_watch_paths()
        # 起動直後は他の初期化を邪魔しないよう、少し置いてから一度見に行く
        QTimer.singleShot(1500, lambda: self.rescan(manual=False))

    def _refresh_watch_paths(self) -> None:
        current = self._watcher.directories()
        if current:
            self._watcher.removePaths(current)
        paths = watch.directories_to_watch(self.con)
        if paths:
            self._watcher.addPaths(paths)

    def _folder_changed(self, _path: str) -> None:
        self._rescan_timer.start()

    def rescan(self, manual: bool = False) -> None:
        if getattr(self, "_scanning", False):
            return
        self._scanning = True
        self.act_refresh.setEnabled(False)
        try:
            result = watch.scan(self.con)
        finally:
            self._scanning = False
            self.act_refresh.setEnabled(True)

        if result.changed or result.missing or manual:
            self.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.refresh_tag_filter()
            self.refresh_documents()
            self._refresh_watch_paths()

        if result.changed:
            self.statusBar().showMessage(f"更新: {result.summary()}", 8000)
        elif manual:
            self.statusBar().showMessage(f"更新: {result.summary()}", 5000)

        if manual and result.missing:
            self._offer_prune(result.missing)

    def _offer_prune(self, missing: list[str]) -> None:
        """消えたファイルは自動では外さない。外付けが未接続なだけかもしれない。"""
        box = QMessageBox(self)
        box.setWindowTitle("pdfnote")
        box.setText(f"見つからないファイルが {len(missing)} 件あります。")
        box.setInformativeText(
            "本棚から外しますか？\n"
            "外付けドライブが未接続なだけの場合は「いいえ」を選んでください。"
        )
        box.setDetailedText("\n".join(missing[:50]))
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        if box.exec() == QMessageBox.StandardButton.Yes:
            removed = indexer.prune_missing(self.con)
            self.refresh_tag_filter()
            self.refresh_documents()
            self.statusBar().showMessage(f"{len(removed)} 件を外しました", 5000)

    def _start_command_poll(self) -> None:
        """ローカルAPI（マスコット）からの指示を拾う。

        別プロセスなので直接は呼べない。commands テーブルを定期的に見に行く。
        ポーリングは無粋だが、ソケットを増やさずビューア未起動時も
        指示を取りこぼさない利点のほうが大きい。
        """
        self._command_timer = QTimer(self)
        self._command_timer.setInterval(1500)
        self._command_timer.timeout.connect(self._drain_commands)
        self._command_timer.start()

    def _drain_commands(self) -> None:
        rows = self.con.execute(
            "SELECT id, kind, payload FROM commands WHERE consumed_at IS NULL"
            " ORDER BY id"
        ).fetchall()
        for row in rows:
            try:
                payload = json.loads(row["payload"])
                if row["kind"] == "open":
                    doc_id = int(payload["doc_id"])
                    self.open_document(doc_id, int(payload.get("page", 1)))
                    self._select_in_tree(doc_id)
                    self.statusBar().showMessage(
                        f"マスコットの指示で開きました: {self.windowTitle()}", 5000
                    )
            except Exception as exc:
                self.statusBar().showMessage(f"指示を処理できません: {exc}", 5000)
            self.con.execute(
                "UPDATE commands SET consumed_at=datetime('now') WHERE id=?",
                (row["id"],),
            )
        if rows:
            self.con.commit()

    def _build_shortcuts(self) -> None:
        def bind(keys: str, slot) -> None:
            action = QAction(self)
            action.setShortcut(QKeySequence(keys))
            action.triggered.connect(slot)
            self.addAction(action)

        bind("Ctrl+F", lambda: (self.search_box.setFocus(),
                                self.search_box.selectAll()))
        bind("Ctrl+C", self._copy_selection)
        bind("Ctrl+=", lambda: self.zoom_by(1.2))
        bind("Ctrl++", lambda: self.zoom_by(1.2))
        bind("Ctrl+-", lambda: self.zoom_by(1 / 1.2))
        bind("Ctrl+0", self.fit_width)
        bind("Escape", self._clear_search)
        bind("Delete", self._remove_selected)
        bind("F3", lambda: self.step_match(+1))
        bind("Shift+F3", lambda: self.step_match(-1))

    def _remove_selected(self) -> None:
        # 本棚に focus があるときだけ。メモ入力中の Delete を奪わないため。
        if self.doc_tree.hasFocus():
            self.remove_documents(self._selected_doc_ids(None))

    def zoom_by(self, factor: float) -> None:
        """PDFは倍率、テキストは文字の大きさ。押す側は同じ操作でよい。"""
        if self.is_text_doc:
            self.textview.set_zoom(self.textview.zoom * factor)
        else:
            self.scroll.zoom_around_cursor(self.view, factor)

    def _copy_selection(self) -> None:
        if self.reader.copy_selection():
            self.statusBar().showMessage("選択した文字をコピーしました", 2000)

    def _update_match_status(self) -> None:
        if self.reader.match_count:
            index = max(0, self.reader.match_index) + 1
            self.match_label.setText(f"  {index} / {self.reader.match_count}  ")
            self.match_action.setVisible(True)
        else:
            self.match_action.setVisible(False)

    def step_match(self, step: int) -> None:
        """F3 / Shift+F3。ヒットは文書全体で通し番号になっている。"""
        total = self.reader.match_count
        if not total:
            return
        index = self.reader.match_index
        if index < 0:
            index = 0 if step > 0 else total - 1
        else:
            index = (index + step) % total  # 端まで来たら反対側へ回る
        self._focus_match(index)

    def _focus_match(self, index: int) -> None:
        if self.is_text_doc:
            if self.textview.focus_match(index):
                self._update_match_status()
            return
        found = self.view.focus_match(index)
        if found is None:
            return
        page_no, rect = found
        self.scroll.scroll_to(rect.top())
        self.on_page_changed(page_no)
        self._update_match_status()

    def _clear_search(self) -> None:
        self.search_box.clear()
        self.run_search()
        self.reader.clear_selection()

    # ---- 見た目 -----------------------------------------------------------

    def apply_theme(self, name: str) -> None:
        self.theme_name = name
        app = QApplication.instance()
        self.colors = theme.apply(app, name)
        # ページの余白（キャンバス）はスタイルシートが届かないので直接塗る
        self.scroll.viewport().setStyleSheet(f"background: {self.colors['canvas']};")
        self.textview.apply_theme_colors(self.colors)

    def toggle_theme(self, dark: bool) -> None:
        self.apply_theme("dark" if dark else "light")
        db.set_setting(self.con, "theme", self.theme_name)
        self.refresh_documents()  # 行の色をテーマに合わせ直す

    def toggle_thumbs(self, visible: bool) -> None:
        self.thumbs_visible = visible
        self.thumbs.setVisible(visible)
        db.set_setting(self.con, "thumbs_visible", "1" if visible else "0")
        if visible and self.doc_path and self.thumbs.count() == 0:
            self.thumbs.load(self.doc_path, self.view.page_count)
            self.thumbs.highlight(self.view.page_no)
        QTimer.singleShot(0, self.fit_width)

    def toggle_shelf(self, visible: bool) -> None:
        self.shelf_visible = visible
        self.left_panel.setVisible(visible)
        db.set_setting(self.con, "shelf_visible", "1" if visible else "0")
        QTimer.singleShot(0, self.fit_width)

    def change_quality(self) -> None:
        self.supersample = float(self.quality_box.currentData())
        self.view.set_supersample(self.supersample)
        db.set_setting(self.con, "supersample", str(self.supersample))

    def toggle_invert(self, invert: bool) -> None:
        self.invert_pages = invert
        self.view.set_invert(invert)
        self.thumbs.set_invert(invert)
        db.set_setting(self.con, "invert_pages", "1" if invert else "0")

    # ---- 組み立て ---------------------------------------------------------

    def _build_ui(self) -> None:
        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.left_panel = self._build_left()
        splitter.addWidget(self.left_panel)
        splitter.addWidget(self._build_center())
        splitter.addWidget(self._build_right())
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([300, 860, 340])
        self.setCentralWidget(splitter)
        self.left_panel.setVisible(self.shelf_visible)
        self._build_toolbar()
        self.statusBar().showMessage(str(self.db_path))

    def _build_toolbar(self) -> None:
        bar = QToolBar("main")
        bar.setMovable(False)
        self.addToolBar(bar)

        self.act_shelf = QAction("☰ 本棚", self)
        self.act_shelf.setCheckable(True)
        self.act_shelf.setChecked(self.shelf_visible)
        self.act_shelf.setShortcut(QKeySequence("Ctrl+B"))
        self.act_shelf.setToolTip("本棚の開閉 (Ctrl+B)")
        self.act_shelf.toggled.connect(self.toggle_shelf)
        bar.addAction(self.act_shelf)

        act_index = QAction("フォルダを取り込む", self)
        act_index.triggered.connect(self.index_folder)
        bar.addAction(act_index)

        self.act_refresh = QAction("⟳ 更新", self)
        self.act_refresh.setShortcut(QKeySequence("F5"))
        self.act_refresh.setToolTip(
            "取り込み済みフォルダを見直して、増えたファイルを取り込む (F5)"
        )
        self.act_refresh.triggered.connect(lambda: self.rescan(manual=True))
        bar.addAction(self.act_refresh)

        act_export = QAction("ノートを書き出す", self)
        act_export.setToolTip("全ノートを Markdown で保存")
        act_export.triggered.connect(self.export_notes)
        bar.addAction(act_export)
        bar.addSeparator()

        self.act_prev = QAction("◀", self)
        self.act_prev.triggered.connect(lambda: self.go_page(self.view.page_no - 1))
        bar.addAction(self.act_prev)

        self.spin = QSpinBox()
        self.spin.setMinimum(1)
        self.spin.setMaximum(1)
        self.spin.valueChanged.connect(self.go_page)
        bar.addWidget(self.spin)

        self.page_label = QLabel(" / 0 ")
        bar.addWidget(self.page_label)

        self.act_next = QAction("▶", self)
        self.act_next.triggered.connect(lambda: self.go_page(self.view.page_no + 1))
        bar.addAction(self.act_next)
        bar.addSeparator()

        for label, factor in (("−", 1 / 1.2), ("＋", 1.2)):
            act = QAction(label, self)
            act.triggered.connect(lambda _=False, f=factor: self.zoom_by(f))
            bar.addAction(act)
        act_fit = QAction("幅に合わせる", self)
        act_fit.triggered.connect(self.fit_width)
        bar.addAction(act_fit)
        bar.addSeparator()

        self.act_thumbs = QAction("サムネイル", self)
        self.act_thumbs.setCheckable(True)
        self.act_thumbs.setChecked(self.thumbs_visible)
        self.act_thumbs.setToolTip("ページ一覧の開閉 (Ctrl+T)")
        self.act_thumbs.setShortcut(QKeySequence("Ctrl+T"))
        self.act_thumbs.toggled.connect(self.toggle_thumbs)
        bar.addAction(self.act_thumbs)

        prev_hit = QAction("◂ヒット", self)
        prev_hit.setToolTip("前のヒット (Shift+F3)")
        prev_hit.triggered.connect(lambda: self.step_match(-1))
        bar.addAction(prev_hit)
        self.match_label = QLabel()
        # QToolBar.addWidget は QWidgetAction で包むので、ウィジェット側の
        # show()/hide() は効かない。返ってくるアクションを切り替えること。
        self.match_action = bar.addWidget(self.match_label)
        self.match_action.setVisible(False)
        next_hit = QAction("ヒット▸", self)
        next_hit.setToolTip("次のヒット (F3)")
        next_hit.triggered.connect(lambda: self.step_match(+1))
        bar.addAction(next_hit)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        bar.addWidget(spacer)

        bar.addWidget(QLabel("画質 "))
        self.quality_box = QComboBox()
        for label, factor in QUALITY:
            self.quality_box.addItem(label, factor)
        index = self.quality_box.findData(self.supersample)
        self.quality_box.setCurrentIndex(index if index >= 0 else 1)
        self.quality_box.currentIndexChanged.connect(self.change_quality)
        bar.addWidget(self.quality_box)

        self.act_invert = QAction("ページを反転", self)
        self.act_invert.setCheckable(True)
        self.act_invert.setChecked(self.invert_pages)
        self.act_invert.toggled.connect(self.toggle_invert)
        bar.addAction(self.act_invert)

        self.act_dark = QAction("ダーク", self)
        self.act_dark.setCheckable(True)
        self.act_dark.setChecked(self.theme_name == "dark")
        self.act_dark.toggled.connect(self.toggle_theme)
        bar.addAction(self.act_dark)

    def _build_left(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)

        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText("本文とメモを横断検索…")
        self.search_box.returnPressed.connect(self.run_search)
        self.search_box.textChanged.connect(self._search_later)
        layout.addWidget(self.search_box)

        self.result_label = QLabel("検索結果")
        self.result_label.hide()
        layout.addWidget(self.result_label)
        # 文書ごとにまとめる。フラットに33件並ぶと同じ文書のヒットが埋もれた。
        self.result_tree = QTreeWidget()
        self.result_tree.setColumnCount(2)
        self.result_tree.setHeaderHidden(True)
        self.result_tree.setIndentation(12)
        self.result_tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        result_header = self.result_tree.header()
        result_header.setStretchLastSection(False)
        result_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        result_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.result_tree.itemClicked.connect(self.open_result)
        self.result_tree.hide()
        layout.addWidget(self.result_tree, 2)

        head = QHBoxLayout()
        head.addWidget(QLabel("本棚"))
        head.addStretch(1)
        self.group_box = QComboBox()
        for label, mode in GROUPING:
            self.group_box.addItem(label, mode)
        index = self.group_box.findData(self.group_mode)
        self.group_box.setCurrentIndex(index if index >= 0 else 0)
        self.group_box.currentIndexChanged.connect(self.change_grouping)
        head.addWidget(self.group_box)
        layout.addLayout(head)

        filt = QHBoxLayout()
        filt.addWidget(QLabel("タグ"))
        self.tag_box = QComboBox()
        self.tag_box.currentIndexChanged.connect(self.change_tag_filter)
        filt.addWidget(self.tag_box, 1)
        layout.addLayout(filt)

        self.dedupe_box = QCheckBox("同じ中身の重複を隠す")
        self.dedupe_box.setChecked(self.dedupe)
        self.dedupe_box.toggled.connect(self.toggle_dedupe)
        layout.addWidget(self.dedupe_box)

        # 2列にする。1行1項目にして、ページ数は右端へ小さく逃がす。
        # 「タイトル＋改行＋ページ数」の1列だと行が高く、下の行が別項目に見えた。
        self.doc_tree = QTreeWidget()
        self.doc_tree.setColumnCount(2)
        self.doc_tree.setHeaderHidden(True)
        self.doc_tree.setIndentation(16)
        self.doc_tree.setUniformRowHeights(True)
        self.doc_tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.doc_tree.setExpandsOnDoubleClick(False)
        self.doc_tree.setSelectionMode(
            QTreeWidget.SelectionMode.ExtendedSelection
        )  # まとめてタグ付けできるように
        self.doc_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.doc_tree.customContextMenuRequested.connect(self.show_shelf_menu)
        header = self.doc_tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.doc_tree.itemClicked.connect(self.on_tree_click)
        layout.addWidget(self.doc_tree, 3)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.run_search)
        return panel

    def _build_center(self) -> QWidget:
        self.view = PageCanvas()
        self.view.selectionChanged.connect(self.on_selection)
        self.view.pageChanged.connect(self.on_page_changed)

        self.scroll = PageScroll()
        self.scroll.setWidget(self.view)

        self.thumbs = ThumbnailBar()
        self.thumbs.setFixedWidth(170)
        self.thumbs.pageChosen.connect(self.go_page)
        self.thumbs.setVisible(self.thumbs_visible)

        # Markdown / テキストはページも座標も無いので別の読み手に切り替える
        self.textview = TextView()
        self.textview.selectionMade.connect(self.on_selection)

        self.reader_stack = QStackedWidget()
        self.reader_stack.addWidget(self.scroll)     # 0: PDF
        self.reader_stack.addWidget(self.textview)   # 1: テキスト

        wrapper = QWidget()
        row = QHBoxLayout(wrapper)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        row.addWidget(self.thumbs)
        row.addWidget(self.reader_stack, 1)
        return wrapper

    @property
    def reader(self):
        """いま使っている読み手。PDF なら PageCanvas、テキストなら TextView。"""
        return self.textview if self.is_text_doc else self.view

    def _build_right(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)

        head = QHBoxLayout()
        head.addWidget(QLabel("ノート"))
        head.addStretch(1)
        self.note_scope_box = QComboBox()
        self.note_scope_box.addItem("この文書", "doc")
        self.note_scope_box.addItem("すべての文書", "all")
        index = self.note_scope_box.findData(self.note_scope)
        self.note_scope_box.setCurrentIndex(max(0, index))
        self.note_scope_box.currentIndexChanged.connect(self.change_note_scope)
        head.addWidget(self.note_scope_box)
        layout.addLayout(head)

        self.note_list = QListWidget()
        self.note_list.itemClicked.connect(self.jump_to_note)
        layout.addWidget(self.note_list, 3)

        self.delete_btn = QPushButton("選択中のノートを削除")
        self.delete_btn.clicked.connect(self.delete_note)
        layout.addWidget(self.delete_btn)

        # 編集欄は選択したときだけ出す。常に置いておくと場所を取るだけで、
        # ノート一覧が押し潰されていた。
        self.editor_box = QWidget()
        editor = QVBoxLayout(self.editor_box)
        editor.setContentsMargins(0, 8, 0, 0)

        editor.addWidget(QLabel("選択した箇所"))
        self.quote_view = QTextEdit()
        self.quote_view.setReadOnly(True)
        self.quote_view.setMaximumHeight(80)
        editor.addWidget(self.quote_view)

        editor.addWidget(QLabel("メモ"))
        self.body_edit = QTextEdit()
        self.body_edit.setMinimumHeight(120)
        self.body_edit.setPlaceholderText("ここに書いた内容も横断検索の対象になります")
        editor.addWidget(self.body_edit, 1)

        row = QHBoxLayout()
        self.color_box = QComboBox()
        for name in COLORS:
            self.color_box.addItem(name)
        row.addWidget(self.color_box)
        self.save_btn = QPushButton("ノートを保存")
        self.save_btn.clicked.connect(self.save_note)
        row.addWidget(self.save_btn, 1)
        cancel = QPushButton("やめる")
        cancel.clicked.connect(self._cancel_edit)
        row.addWidget(cancel)
        editor.addLayout(row)

        layout.addWidget(self.editor_box, 2)
        self.editor_box.hide()

        self.hint_label = QLabel("ページ上でドラッグすると、ここにメモ欄が出ます")
        self.hint_label.setWordWrap(True)
        layout.addWidget(self.hint_label)
        return panel

    # ---- 本棚 -------------------------------------------------------------

    def _group_keys(self, row, tag_map: dict[int, list[str]]) -> list[str]:
        """束ねる見出し。タグは複数付くので、その文書は各タグの下に出る。"""
        if self.group_mode == "folder":
            return [str(Path(row["path"]).parent)]
        if self.group_mode == "tag":
            return tag_map.get(row["id"]) or [tags_api.UNTAGGED]
        return [row["title"] or Path(row["path"]).stem]

    def refresh_documents(self) -> None:
        # 入れ子になるので、開いている見出しは階層をたどって全部覚える
        expanded: set[str] = set()

        def remember(item: QTreeWidgetItem) -> None:
            if item.isExpanded():
                expanded.add(item.text(0))
            for i in range(item.childCount()):
                remember(item.child(i))

        for i in range(self.doc_tree.topLevelItemCount()):
            remember(self.doc_tree.topLevelItem(i))
        self.doc_tree.clear()

        rows = self.con.execute(
            """SELECT d.id, d.title, d.path, d.page_count, d.content_hash,
                      (SELECT COUNT(*) FROM notes n WHERE n.doc_id=d.id) AS notes
                 FROM documents d ORDER BY d.title, d.path"""
        ).fetchall()

        # 中身が同じファイルが別フォルダにも置いてあることがある。
        # 件数が嘘にならないよう、既定では1本だけ見せる（メモ付きを優先）。
        hidden = 0
        if self.dedupe:
            best: dict[str, object] = {}
            for row in rows:
                key = row["content_hash"] or f"id:{row['id']}"
                current = best.get(key)
                if current is None or row["notes"] > current["notes"]:
                    if current is not None:
                        hidden += 1
                    best[key] = row
                else:
                    hidden += 1
            rows = sorted(best.values(), key=lambda r: (r["title"] or "", r["path"]))

        tag_map = tags_api.tags_by_document(self.con)
        if self.tag_filter != ALL_TAGS:
            if self.tag_filter == tags_api.UNTAGGED:
                rows = [r for r in rows if not tag_map.get(r["id"])]
            else:
                # 親を選んだら配下のサブタグも含める
                rows = [
                    r for r in rows
                    if any(tags_api.covers(self.tag_filter, t)
                           for t in tag_map.get(r["id"], []))
                ]

        link_map: dict[int, list[str]] = {}
        for link in self.con.execute("SELECT doc_id, label FROM doc_links"):
            link_map.setdefault(link["doc_id"], []).append(link["label"])

        dim = QColor(self.colors["dim"])
        tint = QColor(self.colors["alt_base"])

        def leaf(row, label: str) -> QTreeWidgetItem:
            # テキスト文書に「1p」は嘘なので、種類を出す
            suffix = Path(row["path"]).suffix.lower()
            size = suffix.lstrip(".") if suffix in extract.TEXT_SUFFIXES \
                else f"{row['page_count']}p"
            meta = f"✎{row['notes']}  {size}" if row["notes"] else size
            item = QTreeWidgetItem([label, meta])
            item.setData(0, Qt.ItemDataRole.UserRole, row["id"])
            item.setForeground(1, dim)
            item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight
                                  | Qt.AlignmentFlag.AlignVCenter)
            attached = tag_map.get(row["id"])
            tip = f"{row['title']}\n{row['path']}"
            if attached:
                tip += "\nタグ: " + " / ".join(attached)
            sources = link_map.get(row["id"])
            if sources:
                tip += "\n出どころ: " + " / ".join(sources)
            item.setToolTip(0, tip)
            return item

        def head_item(name: str, count: int, tag_path: str | None = None):
            item = QTreeWidgetItem([name, str(count)])
            item.setData(0, Qt.ItemDataRole.UserRole, None)
            if tag_path:
                item.setData(0, Qt.ItemDataRole.UserRole + 1, tag_path)
            font = item.font(0)
            font.setBold(True)
            item.setFont(0, font)
            item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight
                                  | Qt.AlignmentFlag.AlignVCenter)
            for column in (0, 1):
                item.setBackground(column, tint)
            item.setForeground(1, dim)
            return item

        if self.group_mode == "tag":
            self._build_tag_tree(rows, tag_map, leaf, head_item, expanded)
            note = f"  （重複 {hidden} 件を非表示）" if hidden else ""
            self.statusBar().showMessage(
                f"{len(rows)} 文書{note}  —  {self.db_path}"
            )
            return

        groups: dict[str, list] = {}
        for row in rows:
            for key in self._group_keys(row, tag_map):
                groups.setdefault(key, []).append(row)

        def sort_key(key: str) -> tuple[int, str]:
            # 「タグなし」は最後に回す
            return (1 if key == tags_api.UNTAGGED else 0, key.lower())

        for key in sorted(groups, key=sort_key):
            members = groups[key]
            # シリーズ表示のときだけ、1本しかないものは見出しを作らず直に並べる。
            # タグ／フォルダでは見出しそのものが情報なので必ず残す。
            collapse = self.group_mode == "none" or (
                self.group_mode == "series" and len(members) == 1
            )
            if collapse:
                for row in members:
                    self.doc_tree.addTopLevelItem(leaf(row, row["title"]))
                continue

            name = Path(key).name if self.group_mode == "folder" else key
            head = head_item(name, len(members))
            head.setToolTip(0, f"{name}（{len(members)} 件）")
            # 日付入りのファイル名なら新しい方が上に来る
            ordered = sorted(members, key=lambda r: r["path"], reverse=True)
            titles = [r["title"] for r in ordered]
            for row in ordered:
                # シリーズ内はタイトルが全部同じなのでファイル名で見分ける。
                # タグ／フォルダではタイトルの方が読みやすいが、
                # 同名が複数あるときはやはりファイル名に落とす。
                use_stem = (
                    self.group_mode == "series"
                    or titles.count(row["title"]) > 1
                )
                head.addChild(
                    leaf(row, Path(row["path"]).stem if use_stem else row["title"])
                )
            self.doc_tree.addTopLevelItem(head)
            head.setExpanded(head.text(0) in expanded)

        note = f"  （重複 {hidden} 件を非表示）" if hidden else ""
        rebuilt = f"  検索索引を作り直しました（{self._rebuilt}件）" if self._rebuilt else ""
        self.statusBar().showMessage(
            f"{len(rows)} 文書{note}{rebuilt}  —  {self.db_path}"
        )

    # ---- タグ -------------------------------------------------------------

    def refresh_tag_filter(self) -> None:
        """タグ一覧を絞り込みコンボへ流し込む。選択中のタグは保つ。"""
        current = self.tag_filter
        self.tag_box.blockSignals(True)
        self.tag_box.clear()
        self.tag_box.addItem(ALL_TAGS)
        # 階層が分かるよう字下げして並べる（中身が空の中間タグも出す）
        counts = {r["name"]: r["doc_count"] for r in tags_api.list_tags(self.con)}
        paths: set[str] = set()
        for name in counts:
            paths.update(tags_api.ancestors(name))
        for path in sorted(paths, key=str.lower):
            depth = path.count(tags_api.SEP)
            label = "    " * depth + tags_api.leaf_of(path)
            if counts.get(path):
                label += f"  ({counts[path]})"
            self.tag_box.addItem(label, path)
        self.tag_box.addItem(tags_api.UNTAGGED, tags_api.UNTAGGED)
        index = 0
        for i in range(self.tag_box.count()):
            if (self.tag_box.itemData(i) or ALL_TAGS) == current:
                index = i
                break
        self.tag_box.setCurrentIndex(index)
        self.tag_box.blockSignals(False)
        self.tag_filter = self.tag_box.itemData(index) or ALL_TAGS

    def change_tag_filter(self) -> None:
        self.tag_filter = self.tag_box.currentData() or ALL_TAGS
        db.set_setting(self.con, "tag_filter", self.tag_filter)
        self.refresh_documents()

    def _selected_doc_ids(self, clicked: QTreeWidgetItem | None) -> list[int]:
        """右クリック対象。見出しなら配下の文書すべて。"""
        items = list(self.doc_tree.selectedItems())
        if clicked is not None and clicked not in items:
            items = [clicked]
        doc_ids: list[int] = []

        def collect(item: QTreeWidgetItem) -> None:
            doc_id = item.data(0, Qt.ItemDataRole.UserRole)
            if doc_id is not None:
                doc_ids.append(doc_id)
            # タグは入れ子になるので孫まで降りる
            for i in range(item.childCount()):
                collect(item.child(i))

        for item in items:
            collect(item)
        return list(dict.fromkeys(doc_ids))

    def show_shelf_menu(self, pos) -> None:
        clicked = self.doc_tree.itemAt(pos)
        menu = self.build_shelf_menu(clicked)
        if not menu.isEmpty():
            menu.exec(self.doc_tree.viewport().mapToGlobal(pos))

    def build_shelf_menu(self, clicked: QTreeWidgetItem | None) -> QMenu:
        """メニューの組み立て。exec と分けてあるのは中身を確かめられるように。"""
        doc_ids = self._selected_doc_ids(clicked)
        menu = QMenu(self)

        if doc_ids:
            label = f"{len(doc_ids)} 件にタグを付ける" if len(doc_ids) > 1 \
                else "タグを付ける"
            menu.addAction(label).setEnabled(False)
            menu.addSeparator()

            attached = [set(tags_api.tags_for_document(self.con, d)) for d in doc_ids]
            self._add_tag_actions(menu, doc_ids, attached)
            menu.addSeparator()
            menu.addAction("新しいタグを作って付ける…").triggered.connect(
                lambda: self._new_tag(doc_ids)
            )
            if clicked is not None:
                under = clicked.data(0, Qt.ItemDataRole.UserRole + 1)
                if under:
                    menu.addAction(
                        f"「{tags_api.leaf_of(under)}」の下にサブタグを作って付ける…"
                    ).triggered.connect(lambda: self._new_tag(doc_ids, parent=under))

        # 出どころ（元データCSVなど）への帰り道
        if len(doc_ids) == 1:
            sources = links_api.for_document(self.con, doc_ids[0])
            if sources:
                menu.addSeparator()
                menu.addAction("出どころを開く").setEnabled(False)
                for link in sources:
                    action = menu.addAction(f"　{link['label']}")
                    action.setToolTip(link["target"])
                    action.triggered.connect(
                        lambda _=False, t=link["target"]: self._open_source(t)
                    )

        if doc_ids:
            menu.addSeparator()
            label = f"{len(doc_ids)} 件を本棚から外す" if len(doc_ids) > 1 \
                else "本棚から外す"
            menu.addAction(label).triggered.connect(
                lambda: self.remove_documents(doc_ids)
            )

        tag_name = None if clicked is None else clicked.data(
            0, Qt.ItemDataRole.UserRole + 1
        )
        if tag_name:
            menu.addSeparator()
            menu.addAction(f"「{tag_name}」の名前を変える…").triggered.connect(
                lambda: self._rename_tag(tag_name)
            )
            menu.addAction(f"「{tag_name}」を削除").triggered.connect(
                lambda: self._delete_tag(tag_name)
            )

        return menu

    def remove_documents(self, doc_ids: list[int]) -> None:
        """本棚から外す。PDFファイルそのものは消さない。

        ただ消すだけだと、そのフォルダを取り込み直したときに戻ってきてしまう。
        既定で除外パターンにも入れて、二度と拾わないようにする。
        """
        if not doc_ids:
            return
        marks = ",".join("?" * len(doc_ids))
        rows = self.con.execute(
            f"""SELECT d.id, d.title, d.path,
                       (SELECT COUNT(*) FROM notes n WHERE n.doc_id=d.id) AS notes
                  FROM documents d WHERE d.id IN ({marks})""",
            doc_ids,
        ).fetchall()
        if not rows:
            return
        note_count = sum(r["notes"] for r in rows)

        box = QMessageBox(self)
        box.setWindowTitle("pdfnote")
        head = rows[0]["title"] if len(rows) == 1 else f"{len(rows)} 件"
        box.setText(f"「{head}」を本棚から外します。" if len(rows) == 1
                    else f"{head}を本棚から外します。")
        detail = "PDFファイル自体は削除しません。"
        if note_count:
            detail += f"\n\n⚠ この文書に付けたノート {note_count} 件も消えます。"
        box.setInformativeText(detail)
        box.setDetailedText("\n".join(r["path"] for r in rows))
        keep_out = QCheckBox("今後この名前のファイルを取り込まない")
        keep_out.setChecked(True)
        box.setCheckBox(keep_out)
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
        )
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return

        if keep_out.isChecked():
            for row in rows:
                ignore.add_pattern(self.con, Path(row["path"]).name)

        removed = indexer.remove_documents(self.con, [r["id"] for r in rows])
        if self.doc_id in doc_ids:
            self.doc_id = None
            self.view.close_document()
            self.setWindowTitle("pdfnote")
            self.note_list.clear()
            self._reset_editor()
        self.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.refresh_tag_filter()
        self.refresh_documents()
        if self.doc_id is None:
            QTimer.singleShot(0, self._open_first)
        self.statusBar().showMessage(
            f"{len(removed)} 件を本棚から外しました（PDFは残っています）", 6000
        )

    def _add_tag_actions(self, menu: QMenu, doc_ids: list[int],
                         attached: list[set[str]]) -> None:
        """タグの階層をそのまま入れ子のメニューにする。

        パスをベタに並べると `ニュース/朝のダイジェスト` のような行が
        延々と続いて選べなくなる（実際に16行並んだ）。
        """
        existing = {row["name"] for row in tags_api.list_tags(self.con)}
        paths: set[str] = set()
        for name in existing:
            paths.update(tags_api.ancestors(name))

        submenus: dict[str, QMenu] = {}

        def checkable(parent: QMenu, path: str, text: str) -> None:
            action = parent.addAction(text)
            action.setCheckable(True)
            action.setChecked(all(path in s for s in attached))
            action.setToolTip(path)
            action.triggered.connect(
                lambda checked, n=path, ids=doc_ids: self._set_tag(n, ids, checked)
            )

        for path in sorted(paths, key=lambda p: (p.count(tags_api.SEP), p.lower())):
            parent_path = tags_api.parent_of(path)
            parent_menu = submenus.get(parent_path, menu) if parent_path else menu
            leaf = tags_api.leaf_of(path)
            has_children = any(
                p != path and p.startswith(path + tags_api.SEP) for p in paths
            )
            if has_children:
                sub = parent_menu.addMenu(leaf)
                submenus[path] = sub
                if path in existing:
                    # 親そのものにも付けられるようにしておく
                    checkable(sub, path, f"「{leaf}」自体に付ける")
                    sub.addSeparator()
            else:
                checkable(parent_menu, path, leaf)

    def _open_source(self, target: str) -> None:
        self.statusBar().showMessage(links_api.reveal(target), 6000)

    def _set_tag(self, name: str, doc_ids: list[int], on: bool) -> None:
        if on:
            tags_api.attach(self.con, name, doc_ids)
        else:
            tags_api.detach(self.con, name, doc_ids)
        self.refresh_tag_filter()
        self.refresh_documents()
        self.statusBar().showMessage(
            f"「{name}」を {len(doc_ids)} 件に{'付けました' if on else '外しました'}",
            3000,
        )

    def _new_tag(self, doc_ids: list[int], parent: str = "") -> None:
        prompt = f"「{parent}」の下に作るタグ名" if parent else \
            "タグ名（/ で階層になります: ニュース/朝のダイジェスト）"
        name, ok = QInputDialog.getText(self, "新しいタグ", prompt)
        if not ok or not name.strip():
            return
        full = f"{parent}{tags_api.SEP}{name.strip()}" if parent else name.strip()
        self._set_tag(tags_api.normalize_path(full), doc_ids, True)

    def _rename_tag(self, old: str) -> None:
        name, ok = QInputDialog.getText(
            self, "タグの名前を変える",
            "新しい名前（/ で階層。配下のサブタグも一緒に移ります）", text=old
        )
        if ok and tags_api.rename(self.con, old, name.strip()):
            if self.tag_filter and tags_api.covers(old, self.tag_filter):
                self.tag_filter = ALL_TAGS
            self.refresh_tag_filter()
            self.refresh_documents()

    def _delete_tag(self, name: str) -> None:
        children = [
            r["name"] for r in tags_api.list_tags(self.con)
            if r["name"] != name and tags_api.covers(name, r["name"])
        ]
        detail = f"\n配下のサブタグ {len(children)} 個も消えます。" if children else ""
        confirm = QMessageBox.question(
            self, "pdfnote",
            f"タグ「{name}」を削除します。{detail}\nPDFやノートは消えません。",
        )
        if confirm == QMessageBox.StandardButton.Yes:
            tags_api.delete(self.con, name)
            if self.tag_filter and tags_api.covers(name, self.tag_filter):
                self.tag_filter = ALL_TAGS
            self.refresh_tag_filter()
            self.refresh_documents()

    def toggle_dedupe(self, on: bool) -> None:
        self.dedupe = on
        db.set_setting(self.con, "dedupe", "1" if on else "0")
        self.refresh_documents()

    def _build_tag_tree(self, rows, tag_map, leaf, head_item, expanded) -> None:
        """タグのパス（`ニュース/朝のダイジェスト`）から入れ子の本棚を組む。

        文書は「付いているタグそのもの」の下に置く。親に出す件数は
        **配下を合計したもの**にしないと、親を畳んだときに数が合わなくなる。
        """
        by_tag: dict[str, list] = {}
        untagged: list = []
        for row in rows:
            names = tag_map.get(row["id"]) or []
            if not names:
                untagged.append(row)
            for name in names:
                by_tag.setdefault(name, []).append(row)

        # 中身が空でも途中の階層は出す（`a/b` があれば `a` も出す）
        paths: set[str] = set()
        for name in by_tag:
            paths.update(tags_api.ancestors(name))

        totals: dict[str, int] = {}
        for path in paths:
            seen = {r["id"] for p, members in by_tag.items() if
                    tags_api.covers(path, p) for r in members}
            totals[path] = len(seen)

        nodes: dict[str, QTreeWidgetItem] = {}
        for path in sorted(paths, key=lambda p: (p.count(tags_api.SEP), p.lower())):
            item = head_item(tags_api.leaf_of(path), totals[path], path)
            item.setToolTip(0, f"{path}（{totals[path]} 件）")
            nodes[path] = item
            parent = tags_api.parent_of(path)
            if parent and parent in nodes:
                nodes[parent].addChild(item)
            else:
                self.doc_tree.addTopLevelItem(item)

        for path, members in by_tag.items():
            node = nodes.get(path)
            if node is None:
                continue
            ordered = sorted(members, key=lambda r: r["path"], reverse=True)
            titles = [r["title"] for r in ordered]
            for row in ordered:
                label = (Path(row["path"]).stem
                         if titles.count(row["title"]) > 1 else row["title"])
                node.addChild(leaf(row, label))

        if untagged:
            head = head_item(tags_api.UNTAGGED, len(untagged))
            for row in untagged:
                head.addChild(leaf(row, row["title"]))
            self.doc_tree.addTopLevelItem(head)

        for path, item in nodes.items():
            item.setExpanded(item.text(0) in expanded)

    def change_grouping(self) -> None:
        self.group_mode = self.group_box.currentData()
        db.set_setting(self.con, "group_mode", self.group_mode)
        self.refresh_documents()

    def _iter_leaves(self):
        for i in range(self.doc_tree.topLevelItemCount()):
            top = self.doc_tree.topLevelItem(i)
            if top.data(0, Qt.ItemDataRole.UserRole) is not None:
                yield top
            for j in range(top.childCount()):
                yield top.child(j)

    def _open_first(self) -> None:
        """前回の続きから開く。無ければ本棚の先頭。"""
        recent = notes_api.recent_reading(self.con, limit=1)
        if recent and Path(recent[0]["path"]).exists():
            self.open_document(recent[0]["doc_id"], recent[0]["page_no"])
            self._select_in_tree(recent[0]["doc_id"])
            return
        for item in self._iter_leaves():
            self.open_document(item.data(0, Qt.ItemDataRole.UserRole))
            return

    def _select_in_tree(self, doc_id: int) -> None:
        for item in self._iter_leaves():
            if item.data(0, Qt.ItemDataRole.UserRole) == doc_id:
                parent = item.parent()
                if parent is not None:
                    parent.setExpanded(True)
                self.doc_tree.setCurrentItem(item)
                self.doc_tree.scrollToItem(item)
                return

    def on_tree_click(self, item: QTreeWidgetItem, _column: int = 0) -> None:
        doc_id = item.data(0, Qt.ItemDataRole.UserRole)
        if doc_id is None:  # 見出しは開閉だけ
            item.setExpanded(not item.isExpanded())
            return
        self.open_document(doc_id)

    def open_document(self, doc_id: int, page_no: int = 1) -> None:
        row = self.con.execute(
            "SELECT id, path, title, page_count FROM documents WHERE id=?", (doc_id,)
        ).fetchone()
        if row is None:
            return
        path = Path(row["path"])
        if not path.exists():
            QMessageBox.warning(self, "pdfnote", f"ファイルが見つかりません:\n{path}")
            return

        if self.doc_id != doc_id:
            self.is_text_doc = path.suffix.lower() in extract.TEXT_SUFFIXES
            self.doc_id = doc_id
            self.doc_path = str(path)
            self.setWindowTitle(f"pdfnote — {row['title']}")

            if self.is_text_doc:
                self.view.close_document()
                self.thumbs.clear_document()
                self.textview.load(str(path))
                self.textview.apply_theme_colors(self.colors)
                self.reader_stack.setCurrentIndex(1)
                self.spin.setMaximum(1)
                self.page_label.setText(" / 1 ")
            else:
                # ページ本文はDBに入れてあるので、検索のたびにPDFを開き直さずに済む
                texts = {
                    r["page_no"]: r["text"]
                    for r in self.con.execute(
                        "SELECT page_no, text FROM pages WHERE doc_id=?", (doc_id,)
                    )
                }
                self.view.load(str(path), texts)
                self.reader_stack.setCurrentIndex(0)
                self.spin.setMaximum(max(1, self.view.page_count))
                self.page_label.setText(f" / {self.view.page_count} ")
                if self.thumbs_visible:
                    self.thumbs.set_invert(self.invert_pages)
                    self.thumbs.load(str(path), self.view.page_count)
                else:
                    self.thumbs.clear_document()
                QTimer.singleShot(0, self.fit_width)

            self._update_page_controls()
            self.reader.highlight_query(self.search_box.text())
        self.refresh_notes()
        if not self.is_text_doc:
            self.go_page(page_no)
        self._update_match_status()

    def _update_page_controls(self) -> None:
        """テキスト文書ではページやサムネイルの操作を伏せる。"""
        page_related = [self.act_prev, self.act_next, self.act_thumbs]
        for action in page_related:
            action.setEnabled(not self.is_text_doc)
        self.spin.setEnabled(not self.is_text_doc)
        self.thumbs.setVisible(self.thumbs_visible and not self.is_text_doc)

    def go_page(self, page_no: int) -> None:
        if self.doc_id is None or not self.view.page_count:
            return
        page_no = max(1, min(self.view.page_count, page_no))
        self.scroll.scroll_to_page(page_no)
        self.on_page_changed(page_no)

    def on_page_changed(self, page_no: int) -> None:
        """スクロールで表示中のページが変わったときに追従するもの。"""
        if self.doc_id is None:
            return
        self.view.page_no = page_no
        if self.spin.value() != page_no:
            self.spin.blockSignals(True)
            self.spin.setValue(page_no)
            self.spin.blockSignals(False)
        self.thumbs.highlight(page_no)
        notes_api.set_reading_state(self.con, self.doc_id, page_no)

    def fit_width(self) -> None:
        self.scroll.auto_fit = True
        self.scroll.refit()

    # ---- ノート -----------------------------------------------------------

    def _apply_highlights(self) -> None:
        """連続スクロールなので、文書全体のノートをページごとに渡す。"""
        if self.doc_id is None:
            self.view.set_highlights({})
            self.textview.set_highlights([])
            return
        rows = [
            r for r in notes_api.notes_for_document(self.con, self.doc_id)
            if r["char_start"] is not None
        ]
        if self.is_text_doc:
            self.textview.set_highlights(
                [(r["char_start"], r["char_end"], r["color"]) for r in rows]
            )
            return
        by_page: dict[int, list] = {}
        for row in rows:
            by_page.setdefault(row["page_no"], []).append(
                (row["char_start"], row["char_end"], row["color"])
            )
        self.view.set_highlights(by_page)

    def refresh_notes(self) -> None:
        self.note_list.clear()
        if self.note_scope == "all":
            rows = self.con.execute(
                """SELECT n.*, d.title FROM notes n
                     JOIN documents d ON d.id = n.doc_id
                    ORDER BY d.title, n.page_no, n.id"""
            ).fetchall()
        elif self.doc_id is not None:
            rows = notes_api.notes_for_document(self.con, self.doc_id)
        else:
            rows = []

        current_title = None
        for row in rows:
            data = dict(row)
            if self.note_scope == "all" and row["title"] != current_title:
                current_title = row["title"]
                header = QListWidgetItem(current_title)
                font = header.font()
                font.setBold(True)
                header.setFont(font)
                header.setFlags(Qt.ItemFlag.NoItemFlags)
                self.note_list.addItem(header)
            body = (row["body"] or row["quote"]).strip().replace("\n", " ")
            item = QListWidgetItem(f"p.{row['page_no']}  {body[:60]}")
            item.setData(Qt.ItemDataRole.UserRole, data)
            item.setToolTip(f"{row['quote']}\n\n{row['body']}".strip())
            self.note_list.addItem(item)

        if not rows:
            empty = QListWidgetItem("まだノートがありません")
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.note_list.addItem(empty)
        self._apply_highlights()

    def change_note_scope(self) -> None:
        self.note_scope = self.note_scope_box.currentData()
        db.set_setting(self.con, "note_scope", self.note_scope)
        self.refresh_notes()

    def _show_editor(self, show: bool) -> None:
        self.editor_box.setVisible(show)
        self.hint_label.setVisible(not show)

    def _cancel_edit(self) -> None:
        self._reset_editor()
        self.reader.clear_selection()

    def on_selection(self, page_no: int, start: int, end: int, text: str) -> None:
        """ページ上で選択したら新規ノートの入力へ切り替える。"""
        if not text.strip():
            return
        self._editing_id = None
        self._pending = (page_no, start, end, text)
        self.quote_view.setPlainText(text.strip())
        self.save_btn.setText("ノートを保存")
        self.save_btn.setEnabled(True)
        self._show_editor(True)
        self.body_edit.setFocus()

    def save_note(self) -> None:
        if self.doc_id is None:
            return
        body = self.body_edit.toPlainText().strip()

        if self._editing_id is not None:
            notes_api.update_note(
                self.con, self._editing_id,
                body=body, color=self.color_box.currentText(),
            )
        elif self._pending is not None:
            page_no, start, end, quote = self._pending
            notes_api.add_note(
                self.con, self.doc_id, page_no,
                quote=quote.strip(), body=body,
                char_start=start, char_end=end,
                bbox=self.reader.selection_bbox(),
                color=self.color_box.currentText(),
            )
        else:
            return

        self._reset_editor()
        self.reader.clear_selection()
        self.refresh_notes()
        self.refresh_documents()

    def _reset_editor(self) -> None:
        self._pending = None
        self._editing_id = None
        self.body_edit.clear()
        self.quote_view.clear()
        self.save_btn.setText("ノートを保存")
        self.save_btn.setEnabled(False)
        self._show_editor(False)

    def jump_to_note(self, item: QListWidgetItem) -> None:
        """その箇所へ飛び、同時に編集できる状態にする。"""
        row = item.data(Qt.ItemDataRole.UserRole)
        if row is None:  # 見出し行
            return
        if row["doc_id"] != self.doc_id:  # 「すべての文書」からの飛び先
            self.open_document(row["doc_id"], row["page_no"])
            self._select_in_tree(row["doc_id"])
        if row["char_start"] is None:
            return
        if self.is_text_doc:
            self.textview.select_range(row["char_start"], row["char_end"])
        else:
            self.go_page(row["page_no"])
            self.view.select_range(
                row["page_no"], row["char_start"], row["char_end"]
            )

        self._editing_id = row["id"]
        self._pending = None
        self.quote_view.setPlainText(row["quote"])
        self.body_edit.setPlainText(row["body"])
        index = self.color_box.findText(row["color"])
        if index >= 0:
            self.color_box.setCurrentIndex(index)
        self.save_btn.setText("ノートを更新")
        self.save_btn.setEnabled(True)
        self._show_editor(True)

    def delete_note(self) -> None:
        item = self.note_list.currentItem()
        if item is None:
            return
        row = item.data(Qt.ItemDataRole.UserRole)
        notes_api.delete_note(self.con, row["id"])
        self._reset_editor()
        self.refresh_notes()
        self.refresh_documents()

    def export_notes(self) -> None:
        """全ノートを Markdown に書き出す。文書ごと・ページ順。"""
        rows = self.con.execute(
            """SELECT d.title, d.path, n.page_no, n.quote, n.body, n.color,
                      n.created_at
                 FROM notes n JOIN documents d ON d.id = n.doc_id
                ORDER BY d.title, n.page_no, n.id"""
        ).fetchall()
        if not rows:
            QMessageBox.information(self, "pdfnote", "書き出すノートがありません。")
            return

        path, _ = QFileDialog.getSaveFileName(
            self, "ノートを書き出す", "pdfnote-notes.md", "Markdown (*.md)"
        )
        if not path:
            return

        lines: list[str] = ["# pdfnote のノート", ""]
        current = None
        for row in rows:
            if row["title"] != current:
                current = row["title"]
                lines += [f"## {current}", "", f"`{row['path']}`", ""]
            lines.append(f"### p.{row['page_no']}")
            if row["quote"].strip():
                for quoted in row["quote"].strip().splitlines():
                    lines.append(f"> {quoted}")
                lines.append("")
            if row["body"].strip():
                lines += [row["body"].strip(), ""]
        Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.statusBar().showMessage(f"{len(rows)} 件のノートを書き出しました: {path}")

    # ---- ドラッグ＆ドロップ -----------------------------------------------

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        added = 0
        for url in event.mimeData().urls():
            path = Path(url.toLocalFile())
            if path.is_dir():
                result = indexer.index_folder(self.con, path)
                watch.add_folder(self.con, path)
                added += result.added + result.updated
            elif path.suffix.lower() == ".pdf":
                if indexer.index_document(self.con, path) != "skipped":
                    added += 1
        if added:
            self.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.refresh_tag_filter()
            self.refresh_documents()
        self.statusBar().showMessage(f"{added} 件を取り込みました")
        event.acceptProposedAction()

    # ---- 検索 -------------------------------------------------------------

    def _search_later(self) -> None:
        self._search_timer.start()

    def run_search(self) -> None:
        query = self.search_box.text().strip()
        self.result_tree.clear()
        # 開いている文書の中の出現も同時に光らせる
        in_doc = self.reader.highlight_query(query)
        self._update_match_status()
        if not query:
            self.result_tree.hide()
            self.result_label.hide()
            return
        if in_doc:
            self.statusBar().showMessage(f"この文書に {in_doc} 件", 3000)

        hits = search_api.search(self.con, query, limit=80)
        dim = QColor(self.colors["dim"])
        tint = QColor(self.colors["alt_base"])

        grouped: dict[str, list] = {}
        for hit in hits:
            grouped.setdefault(hit.doc_title, []).append(hit)

        for title, items in grouped.items():
            head = QTreeWidgetItem([title, str(len(items))])
            font = head.font(0)
            font.setBold(True)
            head.setFont(0, font)
            head.setForeground(1, dim)
            head.setTextAlignment(1, Qt.AlignmentFlag.AlignRight
                                  | Qt.AlignmentFlag.AlignVCenter)
            for column in (0, 1):
                head.setBackground(column, tint)
            for hit in items:
                mark = "✎ " if hit.kind == "note" else ""
                text = hit.text.replace("\n", " ").strip()
                child = QTreeWidgetItem([f"{mark}{text}", f"p.{hit.page_no}"])
                child.setData(0, Qt.ItemDataRole.UserRole, hit)
                child.setForeground(1, dim)
                child.setTextAlignment(1, Qt.AlignmentFlag.AlignRight
                                       | Qt.AlignmentFlag.AlignVCenter)
                child.setToolTip(0, hit.text)
                head.addChild(child)
            self.result_tree.addTopLevelItem(head)
            head.setExpanded(len(grouped) <= 3 or len(items) <= 3)

        self.result_label.setText(
            f"検索結果  {len(hits)} 件 / {len(grouped)} 文書"
        )
        self.result_label.show()
        self.result_tree.show()

    def open_result(self, item: QTreeWidgetItem, _column: int = 0) -> None:
        """検索結果からその箇所へ飛ぶ。

        チャンク全体を選択すると段落まるごと青く塗られて肝心の語が埋もれるので、
        選ぶのは検索語そのもの。見つからないときだけチャンクの先頭を見せる。
        """
        hit = item.data(0, Qt.ItemDataRole.UserRole)
        if hit is None:  # 見出しは開閉だけ
            item.setExpanded(not item.isExpanded())
            return
        self.open_document(hit.doc_id, hit.page_no)
        self._select_in_tree(hit.doc_id)

        if self.is_text_doc:
            if self.reader.match_count:
                self._focus_match(0)
            elif hit.char_start is not None:
                self.textview.select_range(hit.char_start, hit.char_end)
            return

        # そのページにあるヒットのうち最初のものへ寄せる
        for index, (page_no, _, _) in enumerate(self.view._matches):
            if page_no == hit.page_no:
                self._focus_match(index)
                return
        if hit.char_start is not None:
            self.view.select_range(
                hit.page_no, hit.char_start, min(hit.char_start + 40, hit.char_end)
            )

    # ---- 取り込み ---------------------------------------------------------

    def index_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "取り込むフォルダを選ぶ")
        if not folder:
            return
        dialog = QProgressDialog("取り込み中…", "中止", 0, 0, self)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.show()

        def progress(path: Path, outcome: str) -> None:
            dialog.setLabelText(f"{outcome}: {path.name}")
            QApplication.processEvents()

        result = indexer.index_folder(self.con, folder, progress=progress)
        watch.add_folder(self.con, folder)  # 以後この場所は自動で見に行く
        self.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        dialog.close()
        self._refresh_watch_paths()
        self.refresh_tag_filter()
        self.refresh_documents()
        QMessageBox.information(
            self, "pdfnote",
            f"新規 {result.added} / 更新 {result.updated} / "
            f"変更なし {result.skipped} / 失敗 {len(result.failed)}",
        )

    def closeEvent(self, event) -> None:  # noqa: N802
        self.thumbs.clear_document()
        self.view.close_document()
        self.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.con.close()
        super().closeEvent(event)


def run(db_path: Path | None = None) -> int:
    app = QApplication.instance() or QApplication([])
    # 家族名は決め打ちしない。日本語Windowsの既定は Yu Gothic UI で、
    # 決め打ちすると環境によっては存在せず豆腐になる。大きさだけ整える。
    font = app.font()
    font.setPointSize(10)
    app.setFont(font)
    window = MainWindow(db_path or db.user_db_path())
    window.show()
    return app.exec()
