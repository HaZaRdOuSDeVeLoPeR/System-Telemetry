from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.hwmon import PersistentTextReader


class PersistentTextReaderTests(unittest.TestCase):
    def test_reuses_descriptor_and_reads_updated_contents(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "attribute"
            path.write_text("first\n", encoding="utf-8")
            reader = PersistentTextReader()
            try:
                self.assertEqual(reader.read_text(path), "first")
                first_fd = reader._entries[path].fd
                path.write_text("second\n", encoding="utf-8")
                self.assertEqual(reader.read_text(path), "second")
                self.assertEqual(reader._entries[path].fd, first_fd)
            finally:
                reader.close()

    def test_reopens_after_explicit_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "attribute"
            path.write_text("old", encoding="utf-8")
            reader = PersistentTextReader()
            try:
                self.assertEqual(reader.read_text(path), "old")
                reader.invalidate(path)
                path.write_text("new", encoding="utf-8")
                self.assertEqual(reader.read_text(path), "new")
            finally:
                reader.close()

    def test_close_is_idempotent_and_reader_can_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "attribute"
            path.write_text("value", encoding="utf-8")
            reader = PersistentTextReader()
            self.assertEqual(reader.read_text(path), "value")
            reader.close()
            reader.close()
            self.assertEqual(reader.read_text(path), "value")
            reader.close()


if __name__ == "__main__":
    unittest.main()
