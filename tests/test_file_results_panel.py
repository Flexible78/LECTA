"""Regression tests for the 'MP3 files of project' results panel.

Covers selective delete, delete all, selective zip download, select/deselect
all, and single-file download — the bulk/row actions visible next to the
player in the TTS tab.
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import gr_tabs.tts_tab as tt


class FileResultsPanelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.project = "ZZ_TEST_PROJECT"
        self.mp3_dir = self.data / self.project / "mp3"
        self.mp3_dir.mkdir(parents=True)
        self.names = ["a.mp3", "b.mp3", "c.mp3"]
        for name in self.names:
            (self.mp3_dir / name).write_bytes(b"ID3\x03\x00\x00\x00\x00\x00\x00" + name.encode())

        stack = mock.patch.object(tt, "data_path", self.data)
        stack.start()
        self.addCleanup(stack.stop)
        tt._synthesis_completed = True
        self.addCleanup(setattr, tt, "_synthesis_completed", True)

        self.rows = tt.get_files_list(self.project)
        self.index = tt._build_file_index(self.project, self.rows)

    def _row(self, name):
        return [name, "F5-ESp", "0.1M", "0:01", "N/A"]

    def test_checkbox_choices_and_select_deselect_all(self):
        upd = tt.get_file_checkbox_choices(self.project, self.rows)
        self.assertEqual(upd["choices"], self.names)
        self.assertEqual(upd["value"], [])
        self.assertIn(self.project, upd["label"])

        selected = tt.select_all_files(self.project, self.rows)
        self.assertEqual(selected["value"], self.names)
        self.assertEqual(tt.deselect_all_files()["value"], [])

    def test_select_all_matches_checkbox_choices_for_batch_display_names(self):
        batch_rows = [self._row(f"{self.project} | {name}") for name in self.names]
        choices = tt.get_file_checkbox_choices(self.project, batch_rows)
        self.assertEqual(choices["choices"], self.names)
        selected = tt.select_all_files(self.project, batch_rows)
        self.assertEqual(sorted(selected["value"]), sorted(choices["choices"]),
                         "Select all must return values that exist in the checkbox choices")

    def test_download_selected_zip_contains_only_selected(self):
        upd = tt.download_selected_files_zip(self.project, ["a.mp3", "c.mp3"], self.index)
        zip_path = Path(upd["value"])
        self.assertTrue(zip_path.is_file())
        with zipfile.ZipFile(zip_path) as zf:
            self.assertEqual(sorted(zf.namelist()), ["a.mp3", "c.mp3"])
        zip_path.unlink(missing_ok=True)

    def test_download_selected_zip_strips_batch_display_prefix(self):
        prefixed = [f"{self.project} | a.mp3", f"{self.project} | b.mp3"]
        upd = tt.download_selected_files_zip(self.project, prefixed, self.index)
        zip_path = Path(upd["value"])
        with zipfile.ZipFile(zip_path) as zf:
            self.assertEqual(sorted(zf.namelist()), ["a.mp3", "b.mp3"])
        zip_path.unlink(missing_ok=True)

    def test_delete_selected_files_requires_confirmation_then_deletes(self):
        rows = list(self.rows)
        # First click only warns and asks for confirmation.
        out_df, btn, state, choices, idx = tt.delete_selected_files(
            ["b.mp3"], self.project, "idle", dict(self.index), rows
        )
        self.assertEqual(state, "confirm")
        self.assertTrue((self.mp3_dir / "b.mp3").exists())
        # First click returns gr.update() (no change to the table).
        self.assertEqual(out_df, {"__type__": "update"})

        # Second click deletes only the selected file.
        out_df, btn, state, choices, idx = tt.delete_selected_files(
            ["b.mp3"], self.project, "confirm", dict(self.index), rows
        )
        self.assertEqual(state, "idle")
        self.assertFalse((self.mp3_dir / "b.mp3").exists())
        self.assertTrue((self.mp3_dir / "a.mp3").exists())
        self.assertTrue((self.mp3_dir / "c.mp3").exists())
        self.assertEqual([r[0] for r in out_df], ["a.mp3", "c.mp3"])
        self.assertEqual(choices["value"], [],
                         "Deleted names must not remain selected in the checkbox group")

    def test_delete_all_project_files_requires_confirmation_then_deletes_all(self):
        rows = list(self.rows)
        out_df, btn, state, choices, idx = tt.delete_all_project_files(
            self.project, "idle", rows
        )
        self.assertEqual(state, "confirm")
        self.assertEqual(len(list(self.mp3_dir.glob("*.mp3"))), 3)
        self.assertEqual(out_df, rows)

        out_df, btn, state, choices, idx = tt.delete_all_project_files(
            self.project, "confirm", rows
        )
        self.assertEqual(state, "idle")
        self.assertEqual(list(self.mp3_dir.glob("*.mp3")), [])
        self.assertEqual(out_df, [])
        self.assertEqual(choices["choices"], [])

    def test_delete_all_confirmation_is_reset_by_project_change(self):
        """Switching project / deleting a file must not leave a pending 'delete ALL' confirm."""
        reset = tt._reset_delete_all_confirm()
        self.assertEqual(reset, "idle")

    def test_download_current_file_and_del_file(self):
        path = str(self.mp3_dir / "a.mp3")
        self.assertEqual(tt.download_current_file(path)["value"], path)
        tt.del_file(path, self.project, dict(self.index), self.rows)
        self.assertFalse((self.mp3_dir / "a.mp3").exists())
        self.assertTrue((self.mp3_dir / "b.mp3").exists())


if __name__ == "__main__":
    unittest.main()
