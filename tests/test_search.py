"""日本語検索・タグ・除外のテスト。PDFは使わず、Markdownと一時フォルダだけで確かめる。

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pdfnote import db, ignore, indexer, ngram, search, tags


class NgramTests(unittest.TestCase):
    def test_japanese_becomes_overlapping_bigrams(self) -> None:
        self.assertEqual(ngram.ngramize("日本語検索"), "日本 本語 語検 検索")

    def test_width_and_case_are_normalized(self) -> None:
        # 全角英数と大文字は、索引でも検索でも同じ形になる
        self.assertEqual(ngram.ngramize("ＰＤＦ Note"), "pdf note")

    def test_query_is_split_where_script_changes(self) -> None:
        self.assertEqual(ngram.query_terms("三連複BOX6 的中率"), ["三連複", "box", "6", "的中率"])

    def test_single_kanji_is_dropped_from_match_but_not_an_error(self) -> None:
        self.assertIsNone(ngram.match_expression("株"))
        self.assertEqual(ngram.match_expression("株価"), '"株価"')

    def test_contains_checks_each_word_not_the_whole_phrase(self) -> None:
        text = "三連複BOX6 の的中率をまとめたメモ"
        self.assertTrue(ngram.contains(text, "三連複BOX6 的中率"))
        self.assertFalse(ngram.contains(text, "三連単"))


class TagPathTests(unittest.TestCase):
    def test_tags_form_a_tree(self) -> None:
        self.assertEqual(tags.ancestors("研究/相場/BTC"), ["研究", "研究/相場", "研究/相場/BTC"])
        self.assertEqual(tags.parent_of("研究/相場/BTC"), "研究/相場")
        self.assertEqual(tags.leaf_of("研究/相場/BTC"), "BTC")
        self.assertEqual(tags.normalize_path(" 研究 // 相場 "), "研究/相場")

    def test_covers_does_not_match_a_sibling_with_the_same_prefix(self) -> None:
        self.assertTrue(tags.covers("研究", "研究/相場"))
        self.assertFalse(tags.covers("研究", "研究ノート"))


class IgnoreTests(unittest.TestCase):
    def test_patterns_match_file_name_case_insensitively(self) -> None:
        patterns = ["*.bak", "draft_*"]
        self.assertTrue(ignore.is_ignored(Path("notes/OLD.BAK"), patterns))
        self.assertTrue(ignore.is_ignored(Path("notes/draft_01.md"), patterns))
        self.assertFalse(ignore.is_ignored(Path("notes/final.md"), patterns))


class IndexAndSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "docs").mkdir()
        (self.root / "docs" / "boat.md").write_text(
            "# 競艇メモ\n\n三連複BOX6 の的中率は、季節によって変わる。\n", encoding="utf-8"
        )
        (self.root / "docs" / "market.md").write_text(
            "# 相場メモ\n\n移動平均の交差は、手数料を入れると勝てなかった。\n", encoding="utf-8"
        )
        self.con = db.connect(self.root / "index.sqlite3")
        db.init_db(self.con)

    def tearDown(self) -> None:
        self.con.close()
        self._tmp.cleanup()

    def test_japanese_query_finds_the_right_document(self) -> None:
        indexer.index_folder(self.con, self.root / "docs")
        hits = search.search(self.con, "的中率")
        self.assertTrue(hits)
        self.assertEqual({Path(h.doc_path).name for h in hits}, {"boat.md"})

    def test_multi_word_query_is_and_not_phrase(self) -> None:
        indexer.index_folder(self.con, self.root / "docs")
        self.assertTrue(search.search(self.con, "手数料 移動平均"))
        self.assertEqual(search.search(self.con, "手数料 的中率"), [])

    def test_unchanged_files_are_skipped_on_second_pass(self) -> None:
        first = indexer.index_folder(self.con, self.root / "docs")
        second = indexer.index_folder(self.con, self.root / "docs")
        self.assertEqual(first.added, 2)
        self.assertEqual((second.added, second.updated, second.skipped), (0, 0, 2))


if __name__ == "__main__":
    unittest.main()
