"""Tests: ZIP-архив с несколькими текстами → отдельный проект на каждый файл."""
from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

import libs.document_parser as dp


class DocumentZipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="lecta_zip_test_")
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir(parents=True)
        self.original_data_path = dp.data_path
        dp.data_path = self.data

    def tearDown(self):
        dp.data_path = self.original_data_path
        self.tmp.cleanup()

    def _make_zip(self, entries: dict[str, str], nested: dict[str, dict] | None = None):
        zpath = self.root / "books.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            for name, text in entries.items():
                zf.writestr(name, text)
            for name, inner in (nested or {}).items():
                with zf.open(name, "w") as inner_file:
                    with zipfile.ZipFile(inner_file, "w") as izf:
                        for iname, itext in inner.items():
                            izf.writestr(iname, itext)
        return zpath

    def test_multiple_txt_become_separate_projects(self):
        zpath = self._make_zip({
            "02_Глава вторая.txt": "Вторая глава. Ещё текст.",
            "01_Глава первая.txt": "Первая глава. Начало.",
            "notes.md": "# Заметки\nСтрока.",
        })
        collected: list[str] = []
        first, err = dp.parse_and_save_document(str(zpath), False, collect=collected)
        self.assertIsNone(err, err)
        self.assertEqual(len(collected), 3)
        self.assertEqual(first, collected[0])
        # Каждый файл = свой проект со своим fb2
        for name in collected:
            fb2 = self.data / name / f"{name}.fb2"
            self.assertTrue(fb2.exists(), f"missing {fb2}")
            text = fb2.read_text(encoding="utf-8")
            self.assertIn("<p>", text)
        # Порядок не важен, но имена должны быть без пробелов/точек
        for name in collected:
            self.assertEqual(name, dp._sanitize_project_name(name))
        # Нет пустого проекта по имени архива
        self.assertFalse((self.data / "books").exists())

    def test_zip_junk_project_not_created(self):
        zpath = self._make_zip({"a.txt": "A."})
        collected: list[str] = []
        first, err = dp.parse_and_save_document(str(zpath), False, collect=collected)
        self.assertIsNone(err, err)
        self.assertEqual(collected, ["a"])
        self.assertFalse((self.data / "books").exists())

    def test_temp_dir_cleaned(self):
        before = set(Path(tempfile.gettempdir()).glob("fb2tts_zip_*"))
        zpath = self._make_zip({"a.txt": "A.", "b.txt": "B."})
        dp.parse_and_save_document(str(zpath), False)
        after = set(Path(tempfile.gettempdir()).glob("fb2tts_zip_*"))
        self.assertEqual(before, after)

    def test_empty_zip_returns_error(self):
        zpath = self._make_zip({})
        first, err = dp.parse_and_save_document(str(zpath), False)
        self.assertIsNone(first)
        self.assertIn("no supported files", err)

    def test_unsupported_files_skipped(self):
        zpath = self._make_zip({"a.txt": "A.", "image.jpg": "junk"})
        collected: list[str] = []
        first, err = dp.parse_and_save_document(str(zpath), False, collect=collected)
        self.assertIsNone(err, err)
        self.assertEqual(collected, ["a"])

    def test_source_path_points_to_archive(self):
        zpath = self._make_zip({"a.txt": "A."})
        collected: list[str] = []
        dp.parse_and_save_document(str(zpath), False, collect=collected)
        src = (self.data / "a" / "_source_path.txt").read_text(encoding="utf-8")
        self.assertEqual(Path(src), zpath.resolve())

    def test_single_plain_txt_still_works(self):
        tpath = self.root / "plain.txt"
        tpath.write_text("Простой текст.", encoding="utf-8")
        collected: list[str] = []
        first, err = dp.parse_and_save_document(str(tpath), False, collect=collected)
        self.assertIsNone(err, err)
        self.assertEqual(collected, ["plain"])
        self.assertTrue((self.data / "plain" / "plain.fb2").exists())


if __name__ == "__main__":
    unittest.main()
