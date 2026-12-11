"""ライト／ダークのテーマ。

Windows 既定スタイルはパレットを部分的にしか見ないので、
色を確実に効かせるために Fusion スタイルへ切り替えてから適用する。
"""

from __future__ import annotations

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

DARK = {
    "window": "#1e2127",
    "base": "#171a1f",
    "alt_base": "#22262e",
    "text": "#e6e6e6",
    "dim": "#9aa0aa",
    "button": "#2a2f38",
    "highlight": "#3b82f6",
    "highlight_text": "#ffffff",
    "border": "#333944",
    "canvas": "#101216",
}

LIGHT = {
    "window": "#f3f3f5",
    "base": "#ffffff",
    "alt_base": "#f7f7f9",
    "text": "#1b1d21",
    "dim": "#6a707a",
    "button": "#e9eaee",
    "highlight": "#2563eb",
    "highlight_text": "#ffffff",
    "border": "#d3d6dc",
    "canvas": "#9aa0aa",
}


def _palette(c: dict[str, str]) -> QPalette:
    p = QPalette()
    p.setColor(QPalette.ColorRole.Window, QColor(c["window"]))
    p.setColor(QPalette.ColorRole.WindowText, QColor(c["text"]))
    p.setColor(QPalette.ColorRole.Base, QColor(c["base"]))
    p.setColor(QPalette.ColorRole.AlternateBase, QColor(c["alt_base"]))
    p.setColor(QPalette.ColorRole.Text, QColor(c["text"]))
    p.setColor(QPalette.ColorRole.Button, QColor(c["button"]))
    p.setColor(QPalette.ColorRole.ButtonText, QColor(c["text"]))
    p.setColor(QPalette.ColorRole.ToolTipBase, QColor(c["base"]))
    p.setColor(QPalette.ColorRole.ToolTipText, QColor(c["text"]))
    p.setColor(QPalette.ColorRole.Highlight, QColor(c["highlight"]))
    p.setColor(QPalette.ColorRole.HighlightedText, QColor(c["highlight_text"]))
    p.setColor(QPalette.ColorRole.PlaceholderText, QColor(c["dim"]))
    for group in (QPalette.ColorGroup.Disabled,):
        p.setColor(group, QPalette.ColorRole.Text, QColor(c["dim"]))
        p.setColor(group, QPalette.ColorRole.ButtonText, QColor(c["dim"]))
        p.setColor(group, QPalette.ColorRole.WindowText, QColor(c["dim"]))
    return p


def colors(name: str) -> dict[str, str]:
    return DARK if name == "dark" else LIGHT


def apply(app: QApplication, name: str) -> dict[str, str]:
    c = colors(name)
    app.setStyle("Fusion")
    app.setPalette(_palette(c))
    app.setStyleSheet(f"""
        QToolBar {{
            background: {c["window"]};
            border-bottom: 1px solid {c["border"]};
            padding: 4px;
            spacing: 2px;
        }}
        QToolBar QToolButton {{ padding: 4px 10px; border-radius: 4px; }}
        QToolBar QToolButton:hover {{ background: {c["alt_base"]}; }}
        QListWidget, QTreeWidget {{
            background: {c["base"]};
            border: 1px solid {c["border"]};
            border-radius: 6px;
            padding: 2px;
            outline: none;
        }}
        QListWidget::item {{ padding: 6px 6px; border-radius: 4px; }}
        QListWidget::item:selected {{
            background: {c["highlight"]};
            color: {c["highlight_text"]};
        }}
        /* 本棚は1行1項目。行を詰めて一覧性を上げる */
        QTreeWidget::item {{ padding: 5px 4px; border: none; }}
        QTreeWidget::item:selected {{
            background: {c["highlight"]};
            color: {c["highlight_text"]};
        }}
        /* ホバーは選択と紛れないよう下線だけにする */
        QTreeWidget::item:hover:!selected {{
            background: transparent;
            border-bottom: 1px solid {c["highlight"]};
        }}
        /* QTreeWidget::branch には触らないこと。
           一度でも指定すると Qt が既定の開閉マーク（三角）を描かなくなり、
           見出しが開けるものだと分からなくなる。 */
        QLineEdit, QTextEdit, QSpinBox, QComboBox {{
            background: {c["base"]};
            border: 1px solid {c["border"]};
            border-radius: 6px;
            padding: 5px 7px;
        }}
        QPushButton {{
            background: {c["button"]};
            border: 1px solid {c["border"]};
            border-radius: 6px;
            padding: 7px 12px;
        }}
        QPushButton:hover:enabled {{ background: {c["alt_base"]}; }}
        QPushButton:disabled {{ color: {c["dim"]}; }}
        QScrollArea {{ border: none; background: {c["canvas"]}; }}
        QScrollArea > QWidget > QWidget {{ background: {c["canvas"]}; }}
        QStatusBar {{ color: {c["dim"]}; }}
        QLabel {{ color: {c["dim"]}; }}
    """)
    return c
