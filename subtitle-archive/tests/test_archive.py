from __future__ import annotations

import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from subtitle_archive.meter import Meter  # noqa: E402
from subtitle_archive.store import ArchiveStore  # noqa: E402
from subtitle_archive.tokenize import normalize_word, tokenize  # noqa: E402


class TokenizerTests(unittest.TestCase):
    def test_word_runs_nfc_and_casefold(self) -> None:
        self.assertEqual(
            tokenize("Hello, WORLD! ß 中文123"),
            ["hello", "world", "ss", "中文123"],
        )
        decomposed = "café"
        self.assertEqual(normalize_word(decomposed), "café".casefold())
        self.assertEqual(tokenize("ＡＢＣ"), ["ａｂｃ"])  # full-width letters fold separately


class ArchiveDomainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "archive.db"
        self.meter = Meter()
        self.store = ArchiveStore(self.db_path, meter=self.meter)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_search_normalizes_and_dedupes_line(self) -> None:
        self.store.import_play(
            play_id="basic",
            lines=[
                "Hello hello HELLO",
                "世界 你好",
                "Hello world",
                "same text",
            ],
        )
        page = self.store.search("basic", 1, "HELLO", limit=50)
        self.assertEqual([r["line"] for r in page["results"]], [1, 3])
        self.assertEqual(page["results"][0]["text"], "Hello hello HELLO")
        self.assertFalse(page["has_more"])

        world = self.store.search("basic", 1, "world")
        self.assertEqual([r["line"] for r in world["results"]], [3])

        chinese = self.store.search("basic", 1, "你好")
        self.assertEqual([r["line"] for r in chinese["results"]], [2])

    def test_cursor_pagination(self) -> None:
        lines = [f"common token number {i}" for i in range(1, 61)]
        self.store.import_play(play_id="pages", lines=lines)
        first = self.store.search("pages", 1, "common", limit=50)
        self.assertEqual([r["line"] for r in first["results"]], list(range(1, 51)))
        self.assertTrue(first["has_more"])
        self.assertIsNotNone(first["next_cursor"])

        second = self.store.search(
            "pages", 1, "common", limit=50, cursor=first["next_cursor"]
        )
        self.assertEqual([r["line"] for r in second["results"]], list(range(51, 61)))
        self.assertFalse(second["has_more"])
        self.assertIsNone(second["next_cursor"])

    def test_insert_shift_citation_expiry_and_reinsert_identity(self) -> None:
        initial = [
            "alpha 演出 1",
            "beta 演出 2",
            "常见字幕 晚安",
            "cited 演出 4",
            "final 演出 5",
        ]
        self.store.import_play(play_id="scenario", lines=initial)

        staged = self.store.stage_correction(
            "scenario",
            operation="insert",
            base_version=1,
            before_line=3,
            lines=["插入行 请安静"],
        )
        published = self.store.publish_correction(staged["correction_id"])
        self.assertEqual(published["version"], 2)
        self.assertEqual(self.store.get_play("scenario")["current_version"], 2)

        shifted = self.store.verify_citation("scenario", 1, 4, target_version=2)
        self.assertTrue(shifted["valid"], shifted)
        self.assertEqual(shifted["target_line"], 5)
        self.assertEqual(shifted["target_text"], initial[3])

        anchor = self.store.verify_citation("scenario", 1, 3, target_version=2)
        self.assertTrue(anchor["valid"], anchor)
        self.assertEqual(anchor["target_line"], 4)

        inserted_v2 = self.store.get_line("scenario", 2, 3)
        self.assertEqual(inserted_v2["text"], "插入行 请安静")

        replacement = self.store.stage_correction(
            "scenario",
            operation="replace",
            base_version=2,
            start_line=3,
            end_line=3,
            lines=["插入行 请安静"],
        )
        self.store.publish_correction(replacement["correction_id"])

        expired = self.store.verify_citation("scenario", 2, 3, target_version=3)
        self.assertFalse(expired["valid"])
        self.assertEqual(expired["reason"], "line_occurrence_removed")

        new_hit = self.store.search("scenario", 3, "请安静")
        self.assertEqual([r["line"] for r in new_hit["results"]], [3])
        self.assertEqual(new_hit["results"][0]["text"], "插入行 请安静")

        old_hit = self.store.search("scenario", 2, "请安静")
        self.assertEqual([r["line"] for r in old_hit["results"]], [3])

        new_line = self.store.get_line("scenario", 3, 3)
        self.assertNotEqual(inserted_v2["line_uid"], new_line["line_uid"])
        self.assertEqual(inserted_v2["text"], new_line["text"])

    def test_staged_correction_survives_store_reopen(self) -> None:
        self.store.import_play(play_id="recovery", lines=["old one", "old two"])
        staged = self.store.stage_correction(
            "recovery",
            operation="replace",
            base_version=1,
            start_line=1,
            end_line=2,
            lines=["new complete edition"],
        )
        correction_id = staged["correction_id"]

        # A new repository/process opening the same database sees only v1 until
        # the staged correction is published atomically.
        reopened = ArchiveStore(self.db_path)
        versions = reopened.list_versions("recovery")
        self.assertEqual([v["version"] for v in versions], [1])
        pending = reopened.get_correction(correction_id)
        self.assertEqual(pending["status"], "staged")

        publication = reopened.publish_correction(correction_id)
        self.assertEqual(publication["version"], 2)
        self.assertEqual(
            reopened.search("recovery", 2, "complete")["results"][0]["line"], 1
        )

    def test_rare_page_record_budget(self) -> None:
        lines = [f"rareword line {i}" for i in range(1, 61)]
        self.store.import_play(play_id="budget", lines=lines)
        self.meter.reset()
        page = self.store.search("budget", 1, "rareword", limit=50)
        counts = self.meter.snapshot()
        self.assertEqual(len(page["results"]), 50)
        self.assertLessEqual(
            counts["index_reads"] + counts["metadata_reads"], 512
        )
        self.assertLessEqual(counts["body_reads"], len(page["results"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
