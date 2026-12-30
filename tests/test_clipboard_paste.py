"""Regression tests for clipboard paste in the Library tab.

Bug (v18.1): "📋 Paste file paths" never found files copied in Explorer:
  * PowerShell command `Get-Clipboard -Format FileDropList | Select-Object
    -ExpandProperty FullName` fails (FileDropList returns strings without
    FullName) and its stdout was decoded with the wrong code page, so
    Cyrillic paths crashed with UnicodeDecodeError;
  * on an empty clipboard the handler returned 3 values for 4 outputs.

Fix: read the clipboard directly through Win32 (CF_HDROP / CF_UNICODETEXT,
UTF-16 strings) and always return 4 outputs.
"""
from __future__ import annotations

import ast
import logging
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import gradio as gr

ROOT = Path(__file__).resolve().parents[1]


def load_definitions(path, names, env):
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    selected = [node for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), env)
    return env


def _clip_env(read_result=None):
    env = dict(
        os=os, Path=Path, gr=SimpleNamespace(
            update=gr.update, Info=mock.Mock(), Warning=mock.Mock()),
        logger=logging.getLogger("clipboard-fixture"),
        read_clipboard_path=lambda: read_result,
        _queue_counter_html=lambda n: f"counter:{n}",
        _queue_df_update=lambda paths: {"rows": list(paths)},
    )
    load_definitions(ROOT / "app.py", {"_norm_key", "_dedup_append", "queue_add_clipboard"}, env)
    return env


class ClipboardReaderTests(unittest.TestCase):
    def test_clipboard_reader_does_not_shell_out_to_powershell(self):
        src = (ROOT / "app.py").read_text(encoding="utf-8-sig")
        tree = ast.parse(src)
        fn = next(n for n in tree.body
                  if isinstance(n, ast.FunctionDef) and n.name == "read_clipboard_path")
        code = ast.get_source_segment(src, fn)
        self.assertNotIn("powershell", code.lower())
        self.assertIn("_win_clipboard_read", code)

    def test_paths_from_text_keeps_existing_files_including_cyrillic(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "Тестовый рассказ.txt"
            txt.write_text("привет", encoding="utf-8")
            env = load_definitions(ROOT / "app.py", {"_paths_from_text"}, dict(os=os))
            paths = env["_paths_from_text"](
                f'"{txt}"\n\n  нет-такого-файла.txt  \n{txt.parent}\n')
            self.assertEqual(paths, [str(txt), str(txt.parent)])

    def test_win32_reader_returns_files_and_text_pair(self):
        env = load_definitions(ROOT / "app.py", {"_win_clipboard_read"}, dict(os=os))
        files, text = env["_win_clipboard_read"]()
        self.assertIsInstance(files, list)
        self.assertIsInstance(text, str)


class QueueAddClipboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.txt = self.dir / "Книга.txt"
        self.zip = self.dir / "Архив.zip"
        self.txt.write_text("текст", encoding="utf-8")
        self.zip.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    def test_files_copied_in_explorer_are_added_to_queue(self):
        env = _clip_env(f"{self.txt}\n{self.zip}")
        counter, table, new_list, sel = env["queue_add_clipboard"]([])
        self.assertEqual(new_list, [str(self.txt), str(self.zip)])
        self.assertEqual(table["rows"], new_list)
        self.assertEqual(counter, "counter:2")
        self.assertIsNone(sel)
        env["gr"].Warning.assert_not_called()

    def test_existing_queue_is_kept_and_duplicates_skipped(self):
        env = _clip_env(f"{self.txt}\n{self.zip}")
        _, _, new_list, _ = env["queue_add_clipboard"]([str(self.txt)])
        self.assertEqual(new_list, [str(self.txt), str(self.zip)])
        _, _, again, _ = env["queue_add_clipboard"](new_list)
        self.assertEqual(again, new_list)
        env["gr"].Info.assert_called()

    def test_empty_clipboard_returns_four_outputs_and_keeps_state(self):
        env = _clip_env("")
        result = env["queue_add_clipboard"](["old.txt"])
        self.assertEqual(len(result), 4, "handler must return one value per output")
        self.assertEqual(result[2], ["old.txt"])
        env["gr"].Warning.assert_called_once()

    def test_folder_in_clipboard_is_not_queued(self):
        env = _clip_env(str(self.dir))
        result = env["queue_add_clipboard"]([])
        self.assertEqual(len(result), 4)
        self.assertEqual(result[2], [])
        env["gr"].Warning.assert_called_once()


if __name__ == "__main__":
    unittest.main()
