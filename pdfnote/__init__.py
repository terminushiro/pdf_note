"""pdfnote — PDF をノートとして管理するためのデータ層。

GUI は本体ではない。この層がひとつあって、
ビューア（PySide6）とマスコット（ローカルAPI）が同じものを読む。
"""

__version__ = "0.1.0"

from . import db, extract, indexer, notes, search  # noqa: F401
