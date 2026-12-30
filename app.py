import os
os.environ["GRADIO_LANGUAGE"] = "en"

# ── Фикс UnicodeEncodeError: консоль Windows (cp1251) не умеет эмодзи (🔧☁️✅).
# Переводим stdout/stderr на UTF-8 с replace, чтобы логи не падали на эмодзи.
import sys as _sys
for _stream in (_sys.stdout, _sys.stderr):
    try:
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import gradio as gr
from pathlib import Path
import shutil
import re
import sys
import logging
import inspect
import numpy as np
import pandas as pd
import threading
import webbrowser
import subprocess
import json
import tkinter as tk

from libs.utils import get_data_list, data_path, change_pitch
from libs.accent import accentizer
from libs.tts import synth, set_tts_device
from libs.tts_preprocessor import TextParse
from config import AppConfig
import config as config_module
from gr_tabs.parse_tab import parse_tab, get_all_projects_xml, get_xml_files
from gr_tabs.tts_tab import tts_tab
from gr_tabs.settings_tab import settings_tab
from gr_tabs.audio_tools_tab import audio_tools_tab
from gr_tabs.cover_tab import cover_tab
from gr_tabs.vocab_tab import vocab_tab
from libs.russian import normalize_russian

from libs.document_parser import parse_and_save_document
from libs.web_scraper import scrape_and_save_article
from libs.ui_assets import (
    custom_css, custom_head, get_upload_progress_html,
    help_overlay_html, workflow_steps_html,
)
from libs.thermal import get_gpu_temp
from libs.project_manager import (
    refresh_data, remove_dataset, remove_all_datasets,
    create_fb2_file, update_existing_fb2, delete_created_file
)
from libs.system_tools import (
    clean_tmp_folder, get_installed_models, get_models_disk_info,
    delete_selected_model,
    get_voice_models_choices, update_voice_model, update_all_voice_models,
    check_all_voice_models, stop_model_update, quick_check_models_local
)
from libs.voice_preview import preview_voice, PREVIEW_PHRASES
from libs.multilingual_router import process_multilingual_text
import libs.multilingual_router as router
from libs.fb2_processor import FB2Processor 

os.system("color")

# ═══ ЗАГРУЗКА СОХРАНЁННЫХ ФЛАГОВ EDGE TTS И АУДИО-ПОЛИТИКИ ═══
try:
    saved = AppConfig.load_user_settings()
    router.USE_EDGE_FOR_ENGLISH = getattr(saved, 'use_edge_english', False)
    router.USE_EDGE_FOR_RUSSIAN = getattr(saved, 'use_edge_russian', False)
    router.USE_EDGE_FOR_HEBREW = getattr(saved, 'use_edge_hebrew', True)
    router.DICTIONARY_MODE = getattr(saved, 'dict_mode', False)
    router.apply_generation_settings({
        "generation_preset": getattr(saved, 'generation_preset', router.DEFAULT_GENERATION_PRESET),
        "pause_intra_ms": getattr(saved, 'pause_intra_ms', None),
        "pause_sentence_ms": getattr(saved, 'pause_sentence_ms', None),
        "pause_paragraph_ms": getattr(saved, 'pause_paragraph_ms', None),
        "pause_language_ms": getattr(saved, 'pause_language_ms', None),
        "pause_learning_ms": getattr(saved, 'pause_learning_ms', None),
        "pause_internal_ms": getattr(saved, 'pause_internal_ms', None),
        "explicit_break_max_ms": getattr(saved, 'explicit_break_max_ms', None),
        "edge_trim_ms": getattr(saved, 'edge_trim_ms', None),
        "micro_fade_ms": getattr(saved, 'micro_fade_ms', None),
    })
except Exception:
    saved = AppConfig()
    pass  # fallback to defaults 

class FullColorFormatter(logging.Formatter):
    def format(self, record):
        msg = super().format(record)
        if record.levelno >= logging.ERROR: return f"\033[91m{msg}\033[0m" 
        if record.levelno == logging.INFO: return f"\033[92m{msg}\033[0m" 
        return msg

CURRENT_DIR = Path(__file__).resolve().parent

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
if logger.hasHandlers(): logger.handlers.clear()
sh = logging.StreamHandler(sys.stdout)
sh.setFormatter(FullColorFormatter("%(asctime)s | %(levelname)s | %(message)s"))
logger.addHandler(sh)
logger.propagate = False

class RedStderr:
    def __init__(self, original_stderr): self.original_stderr = original_stderr
    def write(self, msg): self.original_stderr.write(f"\033[91m{msg}\033[0m")
    def flush(self): self.original_stderr.flush()
sys.stderr = RedStderr(sys.stderr)

def global_exception_handler(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    logger.error("CRITICAL ERROR:", exc_info=(exc_type, exc_value, exc_traceback))

sys.excepthook = global_exception_handler

# ==============================================================================
# ЧТЕНИЕ ИЗ БУФЕРА ОБМЕНА WINDOWS
# ==============================================================================
def _win_clipboard_read() -> tuple:
    """Читает буфер обмена напрямую через Win32 API (без PowerShell).

    Возвращает (files, text):
      files — пути файлов/архивов, скопированных в Проводнике (Ctrl+C, CF_HDROP);
      text  — текст из буфера (CF_UNICODETEXT), например путь из «Копировать как путь».
    Строки приходят в UTF-16, поэтому кириллица в путях не портится.
    """
    import time
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    shell32.DragQueryFileW.argtypes = [
        wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    shell32.DragQueryFileW.restype = wintypes.UINT

    CF_HDROP, CF_UNICODETEXT = 15, 13
    files, text = [], ""

    # Проводник может на мгновение держать буфер открытым — пара коротких попыток
    opened = False
    for _ in range(6):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        return files, text
    try:
        if user32.IsClipboardFormatAvailable(CF_HDROP):
            hdrop = user32.GetClipboardData(CF_HDROP)
            if hdrop:
                count = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                for i in range(count):
                    length = shell32.DragQueryFileW(hdrop, i, None, 0)
                    if not length:
                        continue
                    buf = ctypes.create_unicode_buffer(length + 1)
                    if shell32.DragQueryFileW(hdrop, i, buf, length + 1):
                        files.append(buf.value)
        if not files and user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if handle:
                ptr = kernel32.GlobalLock(handle)
                if ptr:
                    try:
                        text = ctypes.wstring_at(ptr)
                    finally:
                        kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()
    return files, text


def _paths_from_text(text: str) -> list:
    """Существующие пути из текста буфера (по одному пути на строку, кавычки снимаются)."""
    result = []
    for line in (text or "").splitlines():
        p = line.strip().strip('"').strip("'")
        if p and os.path.exists(p):
            result.append(p)
    return result


def read_clipboard_path() -> str:
    """Извлекает пути к файлам из буфера обмена Windows.

    1) Файлы/архивы, скопированные в Проводнике (Ctrl+C) — CF_HDROP;
    2) Текстовые пути («Копировать как путь», строки с путями) — CF_UNICODETEXT;
    3) tkinter — запасной вариант, если Win32 API недоступен.
    Возвращает пути через перевод строки или пустую строку.
    """
    if os.name == "nt":
        try:
            files, text = _win_clipboard_read()
            if files:
                return "\n".join(files)
            paths = _paths_from_text(text)
            if paths:
                return "\n".join(paths)
        except Exception as e:
            logger.debug(f"Win32 clipboard read failed: {e}")

    # Запасной вариант: tkinter (только текстовые пути)
    try:
        root = tk.Tk(); root.withdraw()
        try:
            clip_text = root.clipboard_get()
        finally:
            root.destroy()
        paths = _paths_from_text(clip_text)
        if paths:
            return "\n".join(paths)
    except Exception:
        pass

    return ""

def read_clipboard_text() -> str:
    try:
        root = tk.Tk(); root.withdraw()
        clip_text = root.clipboard_get()
        root.destroy()
        if clip_text: return clip_text.strip()
    except Exception: pass
    return ""

gr.set_static_paths(paths=[str(data_path),])
app_config = AppConfig.parse_args()
txt_parser = TextParse(False)

def process_url_wrapper(url, remove_ru):
    if not url or not url.strip(): return gr.update(), gr.update()
    gr.Info("Fetching the webpage and extracting text...", duration=3)
    ab_name, error_msg = scrape_and_save_article(url, remove_ru)
    if error_msg:
        gr.Warning(error_msg)
        return gr.update(), gr.update()
    gr.Info("Article downloaded successfully!", duration=4)
    return refresh_data(ab_name), refresh_data(ab_name)

def _extract_file_path(file_obj):
    """Extract path from a Gradio file object (string or object with .name)"""
    if isinstance(file_obj, str):
        return file_obj
    if hasattr(file_obj, 'name'):
        return file_obj.name
    return str(file_obj)

def _norm_key(p: str) -> str:
    """Normalized key for path dedup (case-insensitive on Windows)."""
    return os.path.normcase(os.path.normpath(p))

def _human_size(num) -> str:
    """Human-readable file size."""
    try:
        n = float(num)
    except Exception:
        return "—"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"

def _dedup_append(existing: list, new_paths):
    """Append new paths to the queue list, skipping duplicates. Returns (new_list, added_list)."""
    seen = {_norm_key(p) for p in existing}
    added = []
    for p in new_paths or []:
        p = (p or "").strip().strip('"').strip("'")
        if not p:
            continue
        key = _norm_key(p)
        if key in seen:
            continue
        seen.add(key)
        added.append(p)
    return list(existing) + added, added

def _status_bg(status: str) -> str:
    """Цвет фона строки очереди по статусу (тёмная тема)."""
    s = (status or "").strip()
    if s.startswith("❌") or s.startswith("⚠️"):
        return "rgba(244,63,94,0.30)"    # красный — ошибка
    if s.startswith("🔊"):
        return "rgba(56,189,248,0.22)"   # голубой — идёт озвучка
    if s.startswith("⏳"):
        return "rgba(245,158,11,0.26)"   # янтарный — в работе
    if s.startswith("✅"):
        return "rgba(16,185,129,0.26)"   # зелёный — готово
    return "rgba(148,163,184,0.10)"      # серый — ожидание

def _queue_styler(rows):
    """pandas Styler с подсветкой строк очереди по статусу."""
    df = pd.DataFrame(rows, columns=["File", "Size", "Status", "Path"])
    if df.empty:
        return df
    def _paint(row):
        color = _status_bg(row["Status"])
        return [f"background-color: {color}"] * len(df.columns)
    try:
        return df.style.apply(_paint, axis=1)
    except Exception:
        return df

def _play_done_sound():
    """🔊 Короткий системный сигнал по завершению (отключается чекбоксом)."""
    try:
        if sys.platform == "win32":
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        else:
            print("\a", end="", flush=True)
    except Exception:
        pass

def _queue_counter_html(n: int) -> str:
    """Яркий счётчик добавленных файлов (обновляется при каждом изменении очереди)."""
    return (
        "<div style='padding:6px 12px;border-radius:8px;background:#1e293b;border:1px solid #334155;"
        "text-align:center;font-size:13px;color:#38bdf8;'>"
        f"📁 Added files: <b style='color:#ffffff;font-size:15px;'>{n}</b></div>"
    )

def _queue_df_update(paths):
    """Render the queue table (rows + label with counter) from a list of paths."""
    rows = []
    for p in paths:
        exists = os.path.exists(p)
        rows.append([
            Path(p).name,
            _human_size(os.path.getsize(p)) if exists else "⚠️ missing",
            "⏳ pending",
            str(p),
        ])
    return gr.update(value=_queue_styler(rows), label=f"📁 Queue ({len(paths)} files)")

def _remaining_queue_update(failed_paths, errors):
    """Queue table after the run: only failed files remain, with the error text visible."""
    err_by_name = {}
    for e in errors or []:
        name, _, msg = e.partition(": ")
        err_by_name[name] = msg
    rows = []
    for p in failed_paths:
        err_txt = str(err_by_name.get(Path(p).name, "error"))
        exists = os.path.exists(p)
        rows.append([
            Path(p).name,
            _human_size(os.path.getsize(p)) if exists else "⚠️ missing",
            f"❌ {err_txt[:60]}",
            str(p),
        ])
    return gr.update(value=_queue_styler(rows), label=f"📁 Queue ({len(failed_paths)} files)")

def queue_add_clipboard(paths_list):
    """📋 Add from clipboard: ADD paths to the queue (does not replace old ones)."""
    raw = read_clipboard_path()
    if not raw:
        gr.Warning(
            "No files found in clipboard! Copy files in Explorer (Ctrl+C) "
            "or copy a file path as text, then click 📋 Paste file paths again.",
            duration=5,
        )
        return gr.update(), gr.update(), paths_list, None
    paths = [p for p in raw.split('\n') if p and os.path.isfile(p)]
    if not paths:
        gr.Warning("Clipboard has no files (folders are not supported) — copy files in Explorer with Ctrl+C.", duration=5)
        return gr.update(), gr.update(), paths_list, None
    new_list, added = _dedup_append(paths_list, paths)
    if added:
        names = ", ".join(Path(p).name for p in added[:5]) + ("…" if len(added) > 5 else "")
        gr.Info(f"➕ Added {len(added)} file(s) to the queue: {names}", duration=4)
    else:
        gr.Info("ℹ️ All clipboard files are already in the queue", duration=3)
    return _queue_counter_html(len(new_list)), _queue_df_update(new_list), new_list, None

def queue_add_dropped(paths_list, drop_files):
    """Drag&drop: ADD dropped files to the queue and clear the drop zone,
    so the user can drop the next batch right away."""
    files = drop_files if isinstance(drop_files, list) else ([drop_files] if drop_files else [])
    paths = []
    for f in files:
        fp = _extract_file_path(f)
        if fp and os.path.exists(fp):
            paths.append(fp)
    if not paths:
        return gr.update(), paths_list, None
    new_list, added = _dedup_append(paths_list, paths)
    gr.Info(f"➕ Added {added} file(s) to the queue", duration=3)
    return _queue_counter_html(len(new_list)), _queue_df_update(new_list), new_list, gr.update(value=None)

def queue_select_row(data: gr.SelectData):
    """Remember the row selected in the queue table."""
    try:
        return int(data.index[0])
    except Exception:
        return None

def queue_remove_selected(paths_list, sel):
    """➖ Remove the selected row from the queue."""
    if sel is None or not isinstance(sel, int) or not (0 <= sel < len(paths_list)):
        gr.Warning("Select a file in the queue table first!")
        return gr.update(), paths_list, None
    new_list = list(paths_list)
    removed = new_list.pop(sel)
    gr.Info(f"➖ Removed: {Path(removed).name}", duration=2)
    return _queue_counter_html(len(new_list)), _queue_df_update(new_list), new_list, None

def queue_clear_all():
    """🗑 Clear the whole file queue."""
    return _queue_counter_html(0), _queue_df_update([]), [], None, gr.update(value=None)

def process_file_wrapper(queue_paths, drop_files, remove_ru, bg_mode=False, auto_open=True, sound_done=True):
    """ГЕНЕРАТОР: берёт файлы из ОЧЕРЕДИ (queue_paths + drop_files) → создаёт FB2 →
    парсит с прогресс-баром. Каждый yield обновляет: dropdown проектов + прогресс + статус
    + таблицу очереди (живой статус каждого файла: ⏳ → ✅/❌ → 🔊 %).
    Успешные файлы удаляются из очереди, проблемные остаются с текстом ошибки.
    Если bg_mode=True — после конвертации в FB2 запускает ПОЛНЫЙ цикл
    (парсинг + озвучка + пакет из 3 файлов) в фоновом воркере, который
    переживает закрытие GUI/браузера."""
    # ── Шаг 1: Сбор путей из очереди ──
    file_paths = list(queue_paths or [])
    if drop_files is not None:
        files = drop_files if isinstance(drop_files, list) else [drop_files]
        for f in files:
            fp = _extract_file_path(f)
            if fp and os.path.exists(fp) and not any(_norm_key(fp) == _norm_key(x) for x in file_paths):
                file_paths.append(fp)
    if not file_paths:
        gr.Warning("Queue is empty — add files via clipboard or drag&drop first!")
        yield gr.update(), gr.update(), "", "", gr.update(), gr.update(), _queue_counter_html(0), gr.update()
        return

    # Живые статусы для таблицы очереди (по одному на файл)
    statuses = ["⏳ pending"] * len(file_paths)

    def df_update():
        """Собирает gr.update для таблицы очереди из текущих путей/статусов."""
        rows = []
        for p, st in zip(file_paths, statuses):
            exists = os.path.exists(p)
            rows.append([Path(p).name, _human_size(os.path.getsize(p)) if exists else "⚠️ missing", st, str(p)])
        return gr.update(value=_queue_styler(rows), label=f"📁 Queue ({len(file_paths)} files)")
    
    # ── Шаг 2: Конвертация в FB2 (быстро, без парсинга) ──
    processed = []       # имена созданных проектов
    processed_idx = []   # индексы успешных файлов в file_paths
    errors = []
    failed_paths = []    # пути, которые ОСТАЮТСЯ в очереди
    for i, fp in enumerate(file_paths, 1):
        fname = Path(fp).name
        statuses[i - 1] = f"⏳ converting [{i}/{len(file_paths)}]"
        yield gr.update(), gr.update(), gr.update(), f"📦 [{i}/{len(file_paths)}] Converting: {fname}", gr.update(), df_update(), _queue_counter_html(len(file_paths)), gr.update()
        gr.Info(f"[{i}/{len(file_paths)}] Loading: {fname}...", duration=2)
        collected = []
        ab_name, error_msg = parse_and_save_document(
            fp, remove_ru, collect=collected, source_path=fp)
        if error_msg:
            errors.append(f"{fname}: {error_msg}")
            failed_paths.append(fp)
            statuses[i - 1] = f"❌ {str(error_msg)[:60]}"
        else:
            # ZIP-архив может создать несколько проектов сразу — берём все
            names = collected or ([ab_name] if ab_name else [])
            processed.extend(names)
            processed_idx.extend([i - 1] * len(names))
            statuses[i - 1] = (
                f"✅ converted → {len(names)} projects" if len(names) > 1
                else "✅ converted"
            )
            if len(names) > 1:
                gr.Info(
                    f"🗜 {fname}: {len(names)} projects created: "
                    + ", ".join(names[:5])
                    + ("…" if len(names) > 5 else ""),
                    duration=4,
                )
    if errors:
        for err in errors:
            gr.Warning(err)
    if not processed:
        # Ничего не сконвертировано — очередь остаётся (❌ видны в таблице, можно повторить)
        yield gr.update(), gr.update(), "", "", gr.update(), df_update(), _queue_counter_html(len(failed_paths)), gr.update()
        return
    
    first_ab = processed[0]
    total = len(processed)
    drop_update = refresh_data(first_ab)
    
    # ── Режим «в фоне»: конвертация сделана, дальше всё делает воркер ──
    if bg_mode:
        try:
            from gr_tabs.tts_tab import launch_background_job
            msg = launch_background_job(None, selected_projects=processed, auto_open=auto_open, sound_done=sound_done)
            yield drop_update, drop_update, "", f"🎉 {msg}", failed_paths, _remaining_queue_update(failed_paths, errors), _queue_counter_html(len(failed_paths)), gr.update(value=None)
            return
        except Exception as e:
            logger.warning(f"⚠️ Background launch failed, falling back to inline parse: {e}")
            # fallback — парсим как обычно
    
    # ── Первый yield: обновляем dropdown + показываем начало прогресса ──
    yield drop_update, drop_update, get_upload_progress_html(0, 0, total, "Starting..."), f"📦 Loaded {total} projects. Starting parse...", gr.update(), df_update(), _queue_counter_html(len(file_paths)), gr.update()
    
    # ── Шаг 3: Парсинг каждого проекта с живым прогрессом ──
    # Читаем сохранённые настройки парсинга
    try:
        fresh_cfg = AppConfig.load_user_settings()
        ps_ch_size = getattr(fresh_cfg, 'ch_size', 200)
        ps_punctuation = getattr(fresh_cfg, 'punctuation', False)
        ps_translit = getattr(fresh_cfg, 'translit', True)
        ps_sound_effect = getattr(fresh_cfg, 'sound_effect', False)
    except Exception:
        ps_ch_size, ps_punctuation, ps_translit, ps_sound_effect = 200, False, True, False
    
    for i, ab_name in enumerate(processed):
        orig_i = processed_idx[i]
        try:
            proc = FB2Processor()
            for pct, msg in proc.process_book(
                ab_path=ab_name, replace=True,
                sound_effect=ps_sound_effect,
                punctuation=ps_punctuation,
                translit=ps_translit,
                ch_size=ps_ch_size
            ):
                overall_pct = int((i + pct / 100) / total * 100)
                statuses[orig_i] = f"🔊 {int(pct)}%"
                yield (
                    gr.update(), gr.update(),
                    get_upload_progress_html(overall_pct, i + 1, total, f"{ab_name}: {msg}"),
                    f"📄 [{i+1}/{total}] Parsing: {ab_name} — {msg}",
                    gr.update(), df_update(), gr.update(), gr.update()
                )
        except Exception as e:
            logger.warning(f"⚠️ Auto-parse error {ab_name}: {e}")
            statuses[orig_i] = "⚠️ parse error"
            yield (
                gr.update(), gr.update(),
                get_upload_progress_html(int((i+1)/total*100), i + 1, total, f"⚠️ Error: {ab_name}"),
                f"⚠️ [{i+1}/{total}] Parse error {ab_name}: {e}",
                gr.update(), df_update(), gr.update(), gr.update()
            )
    
    # ── Финальный yield: скрываем прогресс-бар ──
    gr.Info(f"✅ Loaded and parsed: {total} projects", duration=5)
    if sound_done:
        _play_done_sound()
    yield (
        gr.update(), gr.update(),
        "",  # сбрасываем прогресс-бар
        f"🎉 All {total} projects parsed! Ready for TTS.",
        failed_paths,  # из очереди уходят только проблемные файлы
        _remaining_queue_update(failed_paths, errors),
        _queue_counter_html(len(failed_paths)),
        gr.update(value=None)      # очищаем зону drag&drop
    )

def clean_srt_timings(text):
    """Clean SRT timecodes from text (for dictionary preparation)"""
    if not text: return text
    # Удаляем таймкоды 00:00:19,560 --> 00:00:21,570
    text = re.sub(r'\d{2}:\d{2}:\d{2}[,\.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,\.]\d{3}', '', text)
    # Удаляем одиночные номера строк SRT
    text = re.sub(r'(?m)^\d+$\n?', '', text)
    # Удаляем JSON структуру, если вставили JSON массив
    text = re.sub(r'[{}[\]",:]|id|time|ORIGINAL|EN|RU', '', text)
    # Чистим лишние переносы строк
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()

def toggle_tab(ab_path): return gr.update(visible=True, selected=0), ab_path
def toggle_tab_parse(ab_path): return gr.update(visible=True), ab_path

def open_analyze_tab():
    """Select ANALYZE in a response of its own.

    Gradio 6 marks a tab as selected but does not mount its panel when the
    visibility flip and the selection arrive in the same update — the tab looked
    chosen while the whole analysis section stayed empty.
    """
    return gr.update(visible=True, selected="analyze")

def select_uploaded_next(ab_path, upload_status):
    # Empty/failed queues must not navigate to a previously selected project.
    if not ab_path or not upload_status or not str(upload_status).startswith("🎉"):
        return gr.update(), gr.update()
    # Auto-analysis is already done — open ANALYZE so the split can be checked.
    # The tab itself is selected by open_analyze_tab() in the next step.
    return gr.update(visible=True), ab_path

def show_project_tabs(ab_path):
    # Programmatic project updates must not race explicit tab navigation.
    return gr.update(visible=bool(ab_path)), ab_path
def put_accents(string): return accentizer.process_accent(string, r'\+\w+|\w+\+\w+')

def text_to_audio(string, spk, rate=1, noise=None, pitch=None, ref_audio=None, ref_text=''):
    if not synth: return gr.update(label = "Model not loaded!")
    def safe_synth(t, disable_norm=False):
        txt = t if disable_norm else txt_parser.garbage(normalize_russian(t))
        res = synth.synth_audio(txt, spk, rate, noise, ref_audio, ref_text)
        if res is None: return None, None
        a, b = res
        if isinstance(a, (int, float)): return int(a), b
        elif isinstance(b, (int, float)): return int(b), a
        else: return 24000, a 
    try:
        sr, np_audio = process_multilingual_text(
            string, safe_synth,
            use_edge_en=router.USE_EDGE_FOR_ENGLISH,
            use_edge_he=router.USE_EDGE_FOR_HEBREW,
            use_edge_ru=router.USE_EDGE_FOR_RUSSIAN,
            dict_mode=router.DICTIONARY_MODE
        )
        if np_audio is None: return None
        if pitch != 50: np_audio = change_pitch(np_audio, sr, pitch)
        # Конвертируем float32 в int16 для Gradio (чтобы избежать предупреждения)
        if np_audio.dtype == np.float32 or np_audio.dtype == np.float64:
            np_audio = np.clip(np_audio, -1.0, 1.0)
            np_audio = (np_audio * 32767).astype(np.int16)
        return (sr, np_audio)
    except Exception as e:
        logger.error(f"Router error: {e}", exc_info=True)
        return None

def rename_project_folder(old_name, new_name):
    if not old_name or not new_name: return gr.update(), gr.update(), gr.update(visible=False)
    safe_new_name = "".join([c for c in new_name if c.isalnum() or c in (' ', '_', '-')]).rstrip()
    if not safe_new_name: 
        gr.Warning("Invalid project name!")
        return gr.update(), gr.update(), gr.update(visible=False)
    old_dir = data_path / old_name
    new_dir = data_path / safe_new_name
    if not old_dir.exists():
        gr.Warning(f"Project {old_name} not found!")
        return gr.update(), gr.update(), gr.update(visible=False)
    if new_dir.exists():
        gr.Warning(f"Project named {safe_new_name} already exists!")
        return gr.update(), gr.update(), gr.update()
    try:
        old_dir.rename(new_dir)
        gr.Info(f"Project renamed to {safe_new_name}")
        new_choices = sorted(get_data_list())
        return gr.update(choices=new_choices, value=safe_new_name), gr.update(choices=new_choices, value=safe_new_name), gr.update(visible=False)
    except Exception as e:
        logger.error(f"Rename error: {e}", exc_info=True)
        gr.Warning(f"Error: {e}")
        return gr.update(), gr.update(), gr.update(visible=False)

tts_models_list = [
    ('ESpeech-TTS (F5-TTS) — best RU/EN quality', 6),
    ('Misha24-10 (F5-TTS) — lighter Russian voice', 5),
    ('Silero v5_6 (Russian, 5 voices) — fast', 3),
    ('Silero v5_cis (60 voices) — many timbres', 4),
    ('Vosk 0.10 (56 voices) — draft speed', 2),
    ('Silero English v3 (English only)', 7),
]
accent_models_list = [('RuAccent — best stress placement', 1), ('Silero stress — lighter', 2)]

def tts_model_load(ver, progress=gr.Progress()): return synth.load(ver)
def acc_model_load(ver, progress=gr.Progress()): return accentizer.load(ver)

def change_tts_model(mver):
    # `sp_list[0]` was indexed before checking that the list was non-empty, so a
    # model that was not loaded (or failed to load) raised IndexError here and
    # left both the sidebar model list and the voice dropdown blank.
    try:
        sp_list = list(synth.speakers_list() or [])
    except Exception:
        sp_list = []
    ref_group = gr.update(visible=True) if mver in [5, 6] else gr.update(visible=False)
    if not sp_list:
        return gr.update(choices=[], value=""), gr.update(visible=True), gr.update(interactive=True), ref_group
    speaker = sp_list[0][1] if isinstance(sp_list[0], tuple) else sp_list[0]
    return gr.update(value=speaker, choices=sp_list), gr.update(visible=True), gr.update(interactive=True), ref_group

def change_acc_model(mver): return gr.update(interactive=True)

def load_existing_fb2(ab_name):
    if not ab_name: return "", ""
    fb2_path = data_path / ab_name / f"{ab_name}.fb2"
    if not fb2_path.exists(): return ab_name, ""
    try:
        content = fb2_path.read_text(encoding="utf-8")
        paras = re.findall(r'<p[^>]*>(.*?)</p>', content, flags=re.DOTALL | re.IGNORECASE)
        if not paras: raw_text = re.sub(r'<[^>]+>', '', content).strip()
        else: raw_text = "\n".join(paras).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
        return ab_name, raw_text
    except Exception as e: return ab_name, f"Error: {e}"

global_shortcuts = """
<style>
.gradio-container { max-width: 100% !important; padding: 12px !important; }
.form { border-radius: 8px !important; box-shadow: none !important; }
div[data-testid="file-name"], span[data-testid="file-name"], .file-name, .file-preview {
    white-space: pre-wrap !important; word-break: break-all !important; overflow-wrap: break-word !important; overflow: visible !important; font-size: 13px !important; line-height: 1.2 !important;
}
.small-column { min-width: 260px !important; }
.small-column .upload-container { padding: 5px !important; }
.uniform-row { align-items: flex-end !important; }
.fixed-height-btn { height: 42px !important; display: flex; align-items: center; justify-content: center; font-weight: bold !important; }

/* ОЧЕРЕДЬ ФАЙЛОВ: компактная наглядная таблица */
#file_queue_table { font-size: 12px !important; }
#file_queue_table td, #file_queue_table th { padding: 3px 8px !important; font-size: 12px !important; }

/* УБИВАЕМ УРОДЛИВЫЕ СКРОЛЛБАРЫ ИЗ ТЕКСТОВЫХ СТАТУСОВ */
textarea[readonly] { overflow-y: hidden !important; resize: none !important; }

#tts_btn, #batch_tts_btn, #demo_tts_btn, #fb2_gen_btn { background: linear-gradient(135deg, var(--lecta-accent) 0%, var(--lecta-accent-2) 100%) !important; color: var(--lecta-on-accent) !important; border: none !important; box-shadow: inset 0px 1px 2px rgba(255, 255, 255, 0.28), 0 4px 12px rgba(226, 163, 60, 0.28) !important; border-radius: 9px !important; }
#tts_btn:hover, #batch_tts_btn:hover, #demo_tts_btn:hover, #fb2_gen_btn:hover { background: linear-gradient(135deg, #efb459 0%, #d9952f 100%) !important; }
#batch_tts_btn { background: linear-gradient(135deg, #1f8f95 0%, #146a72 100%) !important; color: #eafafa !important; box-shadow: inset 0px 1px 2px rgba(255, 255, 255, 0.22), 0 4px 12px rgba(31, 143, 149, 0.32) !important; }
#batch_tts_btn:hover { background: linear-gradient(135deg, #26a3a9 0%, #1a7c84 100%) !important; }
</style>
<script>
document.addEventListener('keydown', function(e) {
    function clickVisibleButton(selector) {
        let btns = document.querySelectorAll(selector);
        for (let b of btns) { if (b.offsetParent !== null) { b.click(); return; } }
    }
    if (e.key === 'Delete') clickVisibleButton('#del_file_btn');
    if (e.key === 'F2') clickVisibleButton('#rename_file_btn, #show_rename_btn');
    if (e.ctrlKey && e.key === 'Enter') clickVisibleButton('#parse_btn, #tts_btn, #fb2_gen_btn, #demo_tts_btn');
});
</script>
"""

def _build_stamp():
    """Short commit id + date, so the running build is visible at a glance.

    Without it "nothing changed" is impossible to argue with: the browser shows
    whatever a long-running process loaded at start-up.
    """
    try:
        root = os.path.dirname(os.path.abspath(__file__))
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=root,
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        when = subprocess.run(
            ["git", "log", "-1", "--format=%cd", "--date=format:%Y-%m-%d %H:%M"], cwd=root,
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        if head:
            return f"{head} · {when}"
    except Exception:
        pass
    return ""


BUILD_STAMP = _build_stamp()

with gr.Blocks(title="LECTA — Text-to-Speech for Russian, English and Hebrew") as App:
    gr.HTML(global_shortcuts, visible=False)
    gr.Markdown(
        "<div id='lecta-header'>"
        "<h1>LECTA <span>Text-to-Speech · русский / English / עברית</span></h1>"
        "<p>Add your text → choose a voice → generate an audiobook</p>"
        + (f"<span id='lecta-build'>build {BUILD_STAMP}</span>" if BUILD_STAMP else "") +
        "</div>",
        elem_id="lecta-header"
    )

    # Floating “?” button (top right) + full reference overlay.
    gr.HTML(help_overlay_html(), elem_id="lecta-help")
    
    tts_state = gr.State()
    acc_state = gr.State()
    ab_state = gr.State()

    # ── GPU temperature: auto-refresh every 5 seconds via gr.Timer ──
    gpu_temp_timer = gr.Timer(5, active=True)
    
    with gr.Sidebar(open=True):
        with gr.Accordion("🎙 Voice & language", open=True):
            tts_sel = gr.Dropdown(
                value='', allow_custom_value=True, label='Voice model',
                choices=tts_models_list, interactive=True,
                elem_id='tts_model_sel',
                info="ESpeech-TTS = best quality · Silero = ~10× faster · Vosk = draft only",
            )
            tts_status = gr.Textbox(show_label=False, visible=True, lines=1)
            acc_sel = gr.Dropdown(
                value='', allow_custom_value=True, label='Russian stress marks',
                choices=accent_models_list, interactive=True,
                elem_id='acc_model_sel',
                info="RuAccent = best · Silero stress = lighter on CPU",
            )
            acc_status = gr.Textbox(show_label=False, visible=True, lines=1)
            with gr.Row():
                preview_voice_btn = gr.Button("▶ Preview voice", size="sm", elem_id="preview_voice_btn")
            preview_audio = gr.Audio(label="Voice preview", type="filepath", interactive=False, autoplay=True, visible=False)
            preview_status = gr.Markdown("")

        with gr.Accordion("🌍 Language routing", open=True):
            fast_ru_cb = gr.Checkbox(
                label="⚡ Russian via cloud",
                value=router.USE_EDGE_FOR_RUSSIAN,
                info="Fast, needs internet; text goes to Microsoft",
            )
            fast_eng_cb = gr.Checkbox(
                label="⚡ English via cloud",
                value=router.USE_EDGE_FOR_ENGLISH,
                info="Fast cloud voice instead of local model",
            )
            fast_heb_cb = gr.Checkbox(
                label="⚡ Hebrew via cloud",
                value=router.USE_EDGE_FOR_HEBREW,
                info="Required for Hebrew",
            )
            dict_mode_cb = gr.Checkbox(
                label="📚 Dictionary mode",
                value=router.DICTIONARY_MODE,
                info="Longer pauses between languages (for word lists)",
            )

        with gr.Accordion("✂️ Pauses", open=False):
            gen_preset_sel = gr.Radio(
                choices=[("compact", "compact"), ("natural", "natural"), ("learning", "learning")],
                value=getattr(saved, "generation_preset", "compact"),
                label="Pause profile",
                info="compact = tight · natural = narration · learning = language study",
            )
            internal_slider = gr.Slider(
                0.1, 1.2, value=router.PAUSE_INTERNAL_MS / 1000.0, step=0.01,
                label="Max pause inside a phrase (s)",
                info="Longer engine pauses are trimmed to this value",
            )
            with gr.Row():
                overlap_slider = gr.Slider(
                    0.0, 0.5, value=router.PAUSE_LANGUAGE_MS / 1000.0, step=0.01,
                    label="Language switch (s)",
                    info="Gap between RU / EN / HE fragments",
                )
                pad_slider = gr.Slider(
                    0.0, 0.12, value=router.EDGE_TRIM_MS / 1000.0, step=0.005,
                    label="Edge pad (s)",
                    info="Silence kept at fragment edges",
                )
                fade_slider = gr.Slider(
                    0.0, 0.05, value=router.MICRO_FADE_MS / 1000.0, step=0.002,
                    label="Anti-click fade (s)",
                    info="Tiny fade at cut points",
                )

        with gr.Accordion("🖥 Performance & GPU", open=False):
            device_radio = gr.Radio(
                choices=["auto", "cpu"],
                value="auto",
                label="Compute device",
                info="auto = GPU (fast) · cpu = RAM (slower, keeps GPU free)",
                interactive=True
            )
            with gr.Row():
                eco_btn = gr.Button("♻ ECO mode", size="sm", elem_id="eco_btn",
                    variant="secondary")
            gr.Markdown(
                "ECO = quieter / cooler (2 workers, 15 s cooldown, 78 °C limit)"
            )
            gpu_temp_display = gr.HTML(value="<div style='padding:8px 12px; border-radius:9px; background:var(--lecta-surface-2); border:1px solid var(--lecta-border); text-align:center;'><span style='color:var(--lecta-text-dim); font-size:13px;'>GPU: checking...</span></div>", elem_id="gpu_temp_display")

        gr.Markdown("---")
        with gr.Row():
            restart_btn = gr.Button("🔄 Restart", variant="primary")
            quit_btn = gr.Button("🚪 Quit", variant="stop")
        
        def restart_app():
            # Re-exec the interpreter with the same command line. os._exit(42)
            # only restarts when a watchdog launcher is watching, so from a normal
            # console the Restart button killed the app instead of reloading it.
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            try:
                os.execv(sys.executable, [sys.executable] + sys.argv)
            except Exception:
                os._exit(42)

        def stop_app(): os._exit(0)
        
        js_restart = "function(){ document.body.innerHTML = '<h1 style=\"color:#38bdf8; text-align:center; margin-top:20%; font-family:sans-serif;\">🔄 Restarting server...<br>Please wait.</h1>'; setTimeout(() => location.reload(), 2000); }"
        js_exit = "function(){ document.body.innerHTML = '<h1 style=\"color:#f8fafc; text-align:center; margin-top:20%; font-family:sans-serif;\">Server stopped 🛑<br><br>You can close this tab.</h1>'; setTimeout(() => { window.open('', '_self', ''); window.close(); }, 500); }"

    with gr.Tabs() as project_tabs:
        with gr.Tab("📁 Library", id="fb2tts") as fb2tts_tab:
            gr.HTML(workflow_steps_html(1), elem_id="lecta-steps")
            with gr.Row(visible=False): remove_ru_cb = gr.Checkbox(label="Remove Russian text", value=False)
            
            with gr.Row(elem_classes=["uniform-row"]):
                with gr.Column(scale=5):
                    ab_path = gr.Dropdown(value='', label="Select project", allow_custom_value=True, choices=get_data_list(), interactive=True)
                with gr.Column(scale=3):
                    with gr.Row():
                        show_rename_btn = gr.Button("✏️ Rename", elem_id="show_rename_btn", elem_classes=["fixed-height-btn"])
                        rm_dataset = gr.Button("❌ Delete", variant="secondary", elem_classes=["fixed-height-btn"])
                        rm_all_dataset = gr.Button("💣 Delete ALL", variant="stop", elem_classes=["fixed-height-btn"])
            
            with gr.Row():
                with gr.Column(scale=1):
                    with gr.Group(elem_classes="block-card"):
                        with gr.Row(elem_classes=["uniform-row"]):
                            paste_file_btn = gr.Button("📋 Paste file paths", variant="secondary", elem_classes=["fixed-height-btn"], scale=1)
                        file_queue_state = gr.State([])      # список полных путей в очереди
                        selected_queue_row = gr.State(None)  # выбранная строка таблицы
                        queue_counter = gr.HTML(value=_queue_counter_html(0))
                        queue_table = gr.Dataframe(
                            headers=["File", "Size", "Status", "Path"],
                            datatype=["str", "str", "str", "str"],
                            value=[],
                            interactive=False,
                            label="📁 Queue (0 files)",
                            max_height=200,
                            type="array",
                            wrap=True,
                            elem_id="file_queue_table",
                        )
                        with gr.Row():
                            queue_remove_btn = gr.Button("➖ Remove selected", variant="secondary")
                            clear_queue_btn = gr.Button("🗑 Clear queue", variant="secondary")
                        upload_text_file = gr.File(
                            label="Drop files here (PDF, DOCX, EPUB, FB2, ZIP…)",
                            file_count="multiple", height=80,
                        )
                        with gr.Accordion("⚙️ Upload options", open=False):
                            bg_mode_cb = gr.Checkbox(
                                label="⚡ Background mode (parse + TTS, GUI can be closed)",
                                value=False,
                                interactive=True,
                            )
                            auto_open_upload_cb = gr.Checkbox(
                                label="📂 Open output folder when done",
                                value=True,
                                interactive=True,
                            )
                            try:
                                _saved_cfg = AppConfig.load_user_settings()
                                _sound_done_default = bool(getattr(_saved_cfg, "sound_done", True))
                            except Exception:
                                _sound_done_default = True
                            sound_done_upload_cb = gr.Checkbox(
                                label="🔊 Sound signal when done",
                                value=_sound_done_default,
                                interactive=True,
                            )
                        process_file_btn = gr.Button("⬇️ Add to library", variant="primary")
                
                with gr.Column(scale=1):
                    with gr.Group(elem_classes="block-card"):
                        with gr.Row(elem_classes=["uniform-row"]):
                            paste_url_btn = gr.Button("📋 Paste URL", variant="secondary", elem_classes=["fixed-height-btn"], scale=1)
                            url_input = gr.Textbox(label="🌐 Article URL or text", lines=1, scale=4)
                        url_btn = gr.Button("⬇️ Add article", variant="primary")
            
            with gr.Row():
                upload_progress_html = gr.HTML(value="", visible=True)
                upload_status_text = gr.Textbox(label="Upload status", lines=1, interactive=False, visible=True)
            
            with gr.Row(visible=False) as rename_proj_panel:
                new_proj_name = gr.Textbox(label="Enter new project name", scale=4)
                confirm_rename_btn = gr.Button("💾 Save new name", scale=1, variant="primary")
                
            with gr.Tabs(visible=False) as inner_tabs:
                cover_tab(ab_path, ab_state)
                file_content_box, parse_df_output = parse_tab(ab_path, acc_state, tts_state, inner_tabs)
                vocab_tab(ab_path, file_content_box)
                tts_tab(ab_path, tts_state)

        with gr.Tab("✏️ Editor"):
            gr.Markdown("### ✨ Create a new project or edit an existing one")
            
            with gr.Row():
                with gr.Column(scale=2):
                    with gr.Group():
                        gr.Markdown("#### 📥 Load existing")
                        load_project_dropdown = gr.Dropdown(
                            label="Select project",
                            choices=get_data_list(),
                            interactive=True,
                            info="Will load the project's FB2 file into the editor below"
                        )
                
                with gr.Column(scale=1):
                    with gr.Group():
                        gr.Markdown("#### 🗑 Delete")
                        fb2_delete_btn = gr.Button(
                            "🗑 Delete project (Delete)",
                            variant="stop",
                            elem_id="del_file_btn",
                            elem_classes=["fixed-height-btn"]
                        )
            
            gr.Markdown("---")
            
            with gr.Row():
                with gr.Column(scale=4):
                    fb2_title_input = gr.Textbox(
                        label="📛 Project name",
                        value="MyAudiobook",
                        placeholder="Enter a name (used as folder and file name)"
                    )
                    fb2_text_input = gr.Textbox(
                        label="📝 Text (Enter-separated lines = new paragraphs)",
                        lines=14,
                        placeholder="Paste text here...\nEach line becomes a separate paragraph in FB2.\n\nYou can also paste SRT subtitles and clean them with the button below."
                    )
                
                with gr.Column(scale=1, min_width=200):
                    with gr.Group():
                        gr.Markdown("#### ⚡ Actions")
                        fb2_generate_btn = gr.Button(
                            "✨ Save (Ctrl+Enter)",
                            variant="primary",
                            elem_id="fb2_gen_btn",
                            elem_classes=["fixed-height-btn"]
                        )
                        fb2_update_btn = gr.Button(
                            "🔄 Overwrite",
                            variant="secondary",
                            elem_classes=["fixed-height-btn"]
                        )
                        clean_srt_btn = gr.Button(
                            "✂️ Clean SRT (timecodes)",
                            variant="secondary",
                            elem_classes=["fixed-height-btn"]
                        )
                    
                    with gr.Group():
                        gr.Markdown("#### 📦 Result")
                        fb2_file_output = gr.File(label="Download FB2", height=80)
                        editor_status = gr.Textbox(
                            label="Status",
                            lines=2,
                            interactive=False,
                            placeholder="The operation result will appear here..."
                        )

        with gr.Tab(label="🎙️ Demo"):
            with gr.Group(visible=False) as f5_gr:
                with gr.Row(): 
                    ref_audio = gr.Audio(label='Your voice sample', elem_classes="small-audio")
                with gr.Row(): 
                    ref_text = gr.Textbox(label='Text in sample', lines=1, placeholder="Enter the text spoken in the sample", interactive=True)
            with gr.Row():
                spk_sel = gr.Dropdown(value='', label='Select voice', choices=[''], interactive=True)
                speech_rate = gr.Slider(0, 3, 1, step=0.1, label="Set speed", interactive=True)
                noise_lvl = gr.Slider(4, 32, 10, step=2, label="F5-TTS steps (lower=faster)", interactive=True)
                pitch_sel = gr.Slider(0, 100, 50, step=1, label="Pitch", interactive=True)
            with gr.Row():
                text_input = gr.Textbox(label='Text', lines=2, placeholder="English | עברית | Russian", interactive=True, max_length=220)
                audio_output = gr.Audio(interactive=False, buttons=[])
            with gr.Row():
                accent_button = gr.Button("Add stress marks", interactive=False, elem_classes=["fixed-height-btn"])
                tts_button = gr.Button("Convert to speech (Ctrl+Enter)", interactive=False, elem_id="demo_tts_btn", elem_classes=["fixed-height-btn"])

        with gr.Tab("🛠️ Tools") as system_tab:
            with gr.Row():
                with gr.Column(scale=1):
                    clean_tmp_btn = gr.Button("🧹 Clean tmp folder", variant="primary")
                    tmp_status = gr.Textbox(label="Result", interactive=False, lines=1)
                with gr.Column(scale=1):
                    model_to_del = gr.Dropdown(choices=get_installed_models(), label="Delete model")
                    with gr.Row():
                        confirm_del_cb = gr.Checkbox(label="I understand this deletes files from disk", value=False, scale=2)
                        del_model_btn = gr.Button("🗑 Delete model", variant="stop", scale=1)
                    model_del_status = gr.Textbox(label="Result", interactive=False, lines=1)
                    disk_space_display = gr.Textbox(label="Disk space", interactive=False, lines=1, value=get_models_disk_info()[0])
            gr.Markdown("---")
            with gr.Row():
                with gr.Column(scale=2):
                    gr.Markdown("### 🔄 Update / download voice models")
                    voice_model_sel = gr.Dropdown(
                        choices=get_voice_models_choices(),
                        label="Select model to update",
                        allow_custom_value=True,
                        interactive=True
                    )
                    with gr.Row():
                        update_one_model_btn = gr.Button("⬇️ Update selected", variant="primary")
                        update_all_models_btn = gr.Button("⬇️⬇️ Update ALL models", variant="secondary")
                    with gr.Row():
                        check_models_btn = gr.Button("🔍 Check for updates", variant="secondary")
                        stop_model_btn = gr.Button("🛑 Abort", variant="stop")
                    with gr.Row():
                        update_del_model = gr.Dropdown(choices=get_installed_models(), label="Delete model", scale=2)
                        update_del_confirm_cb = gr.Checkbox(label="I understand this deletes files from disk", value=False, scale=2)
                        update_del_btn = gr.Button("🗑 Delete", variant="stop", scale=1)
                    update_del_status = gr.Textbox(label="Result", interactive=False, lines=1)
                with gr.Column(scale=3):
                    voice_model_status = gr.Textbox(
                        label="Model update status",
                        interactive=False, lines=10,
                        placeholder="Select a model and click 'Update'..."
                    )

        with gr.Tab("⚙️ Settings"):
            settings_tab(tts_state)

        audio_tools_tab()

    # ==============================================================================
    # БЛОК ОБРАБОТЧИКОВ СОБЫТИЙ 
    # ==============================================================================
    def set_fast_russian(val):
        router.USE_EDGE_FOR_RUSSIAN = val
        AppConfig.save_user_settings({'use_edge_russian': val})
    def set_fast_english(val):
        router.USE_EDGE_FOR_ENGLISH = val
        AppConfig.save_user_settings({'use_edge_english': val})
    def set_fast_hebrew(val):
        try: router.USE_EDGE_FOR_HEBREW = val
        except: pass
        AppConfig.save_user_settings({'use_edge_hebrew': val})
    def set_dict_mode(val):
        router.DICTIONARY_MODE = val
        AppConfig.save_user_settings({'dict_mode': val})
    def set_join_overlap(val):
        ms = max(0, int(round(float(val) * 1000)))
        router.PAUSE_LANGUAGE_MS = ms
        AppConfig.save_user_settings({'pause_language_ms': ms})

    def set_trim_pad(val):
        ms = max(0, int(round(float(val) * 1000)))
        router.EDGE_TRIM_MS = ms
        AppConfig.save_user_settings({'edge_trim_ms': ms})

    def set_trim_fade(val):
        ms = max(0, int(round(float(val) * 1000)))
        router.MICRO_FADE_MS = ms
        AppConfig.save_user_settings({'micro_fade_ms': ms})

    def set_pause_internal(val):
        ms = max(0, int(round(float(val) * 1000)))
        router.PAUSE_INTERNAL_MS = ms
        AppConfig.save_user_settings({'pause_internal_ms': ms})

    def set_generation_preset(evt=None):
        # Radio.select passes gr.SelectData; tolerate a plain value / API call.
        name = evt if isinstance(evt, str) else getattr(evt, "value", None)
        if not name:
            return
        settings = router.apply_generation_settings(preset=name)
        AppConfig.save_user_settings(settings)
        gr.Info(f"Pause profile: {name}")
    
    def eco_preset():
        """Apply ECO mode: reduce workers, add cooldown, lower temp limit."""
        import config as cfg
        import gr_tabs.tts_tab as ttab
        cfg.TTS_COOLDOWN_SEC = 15
        cfg.TTS_GPU_TEMP_LIMIT_C = 78
        cfg.TTS_GPU_TEMP_RESUME_C = 70
        # Recreate semaphore with 2 permits
        try:
            new_sema = threading.Semaphore(2)
            ttab._tts_sema = new_sema
        except Exception:
            pass
        return "♻ ECO mode: 2 workers, cooldown 15 s, temp limit 78°C"
    
    def read_gpu_temp_display():
        """Return a formatted HTML string showing GPU temperature with colour-coding.
        Fully crash-proof: never raises, always returns valid HTML."""
        try:
            from config import TTS_GPU_TEMP_LIMIT_C
            t = get_gpu_temp()
        except Exception:
            t = None
        try:
            limit = TTS_GPU_TEMP_LIMIT_C
        except NameError:
            limit = 80
        if t is None:
            return "<div style='padding:8px 12px; border-radius:8px; background:#1e293b; border:1px solid #334155; text-align:center;'><span style='color:#94a3b8; font-size:13px;'>GPU: N/A</span></div>"
        if t >= limit:
            color = "#f43f5e"; label = "HOT"
        elif t >= 75:
            color = "#f97316"; label = "Warm"
        elif t >= 55:
            color = "#eab308"; label = "Load"
        else:
            color = "#10b981"; label = "Cool"
        return f"<div style='padding:8px 12px; border-radius:8px; background:#1e293b; border:1px solid #334155; text-align:center;'><span style='color:{color}; font-size:14px; font-weight:700;'>GPU {label}: {t}C</span></div>"
    
    def preview_voice_handler(tts_model_val, spk):
        """Handler for preview voice button."""
        if not tts_model_val:
            return "⚠️ Select a TTS model first", gr.update(visible=False)
        return preview_voice(tts_model_val, spk)
        
    device_radio.change(fn=set_tts_device, inputs=device_radio, outputs=tts_status)
    fast_ru_cb.change(set_fast_russian, inputs=fast_ru_cb, outputs=[])
    fast_eng_cb.change(set_fast_english, inputs=fast_eng_cb, outputs=[])
    fast_heb_cb.change(set_fast_hebrew, inputs=fast_heb_cb, outputs=[])
    dict_mode_cb.change(set_dict_mode, inputs=dict_mode_cb, outputs=[])
    overlap_slider.release(set_join_overlap, inputs=overlap_slider, outputs=[])
    pad_slider.release(set_trim_pad, inputs=pad_slider, outputs=[])
    fade_slider.release(set_trim_fade, inputs=fade_slider, outputs=[])
    internal_slider.release(set_pause_internal, inputs=internal_slider, outputs=[])
    # .select fires only on a real user click and passes gr.SelectData.value;
    # .change/.input can fire on initial load with an empty payload (Gradio 6.3).
    gen_preset_sel.select(set_generation_preset, outputs=[])

    eco_btn.click(fn=eco_preset, outputs=tts_status)
    gpu_temp_timer.tick(fn=read_gpu_temp_display, outputs=gpu_temp_display)

    preview_voice_btn.click(
        fn=preview_voice_handler,
        inputs=[tts_sel, spk_sel],
        outputs=[preview_status, preview_audio]
    )

    tts_sel.select(tts_model_load, inputs=tts_sel, outputs=[tts_state, tts_status])
    acc_sel.select(acc_model_load, inputs=acc_sel, outputs=[acc_state, acc_status])
    restart_btn.click(fn=restart_app, js=js_restart)
    quit_btn.click(fn=stop_app, js=js_exit)

    # ── Очередь файлов: добавить (клипборд / drag&drop), убрать выбранное, очистить ──
    paste_file_btn.click(fn=queue_add_clipboard, inputs=[file_queue_state], outputs=[queue_counter, queue_table, file_queue_state, selected_queue_row])
    # Drag&drop добавляет файлы В КОНЕЦ очереди и очищает зону для следующей партии
    upload_text_file.upload(fn=queue_add_dropped, inputs=[file_queue_state, upload_text_file], outputs=[queue_counter, queue_table, file_queue_state, upload_text_file])
    queue_table.select(fn=queue_select_row, inputs=None, outputs=selected_queue_row)
    queue_remove_btn.click(fn=queue_remove_selected, inputs=[file_queue_state, selected_queue_row], outputs=[queue_counter, queue_table, file_queue_state, selected_queue_row])
    clear_queue_btn.click(fn=queue_clear_all, inputs=None, outputs=[queue_counter, queue_table, file_queue_state, selected_queue_row, upload_text_file])
    paste_url_btn.click(fn=read_clipboard_text, outputs=url_input)

    process_file_btn.click(
        fn=process_file_wrapper, 
        inputs=[file_queue_state, upload_text_file, remove_ru_cb, bg_mode_cb, auto_open_upload_cb, sound_done_upload_cb], 
        outputs=[ab_path, load_project_dropdown, upload_progress_html, upload_status_text, file_queue_state, queue_table, queue_counter, upload_text_file]
    ).then(select_uploaded_next, inputs=[ab_path, upload_status_text], outputs=[inner_tabs, ab_state], queue=False
    ).then(open_analyze_tab, outputs=[inner_tabs], queue=False
    ).then(get_xml_files, inputs=ab_path, outputs=parse_df_output)
    sound_done_upload_cb.change(lambda v: AppConfig.save_user_settings({"sound_done": bool(v)}), inputs=sound_done_upload_cb, outputs=[])
    
    url_btn.click(
        fn=process_url_wrapper, 
        inputs=[url_input, remove_ru_cb], 
        outputs=[ab_path, load_project_dropdown]
    ).then(toggle_tab_parse, inputs=ab_path, outputs=[inner_tabs, ab_state]
    ).then(open_analyze_tab, outputs=[inner_tabs], queue=False)
    
    rm_dataset.click(remove_dataset, inputs=ab_path, outputs=[ab_path, inner_tabs])
    rm_all_dataset.click(remove_all_datasets, outputs=[ab_path, inner_tabs])
    ab_path.change(show_project_tabs, inputs=ab_path, outputs=[inner_tabs, ab_state], queue=False)
    ab_path.input(toggle_tab, inputs=ab_path, outputs=[inner_tabs, ab_state], queue=False)
    
    show_rename_btn.click(lambda: gr.update(visible=True), outputs=rename_proj_panel)
    confirm_rename_btn.click(
        rename_project_folder,
        inputs=[ab_path, new_proj_name],
        outputs=[ab_path, load_project_dropdown, rename_proj_panel]
    )

    load_project_dropdown.change(
        fn=lambda name: (*load_existing_fb2(name), f"📂 Loaded: {name}" if name else ""),
        inputs=[load_project_dropdown],
        outputs=[fb2_title_input, fb2_text_input, editor_status]
    )
    clean_srt_btn.click(
        fn=lambda t: (clean_srt_timings(t), "✂️ SRT timecodes removed"),
        inputs=fb2_text_input,
        outputs=[fb2_text_input, editor_status]
    )
    fb2_generate_btn.click(
        fn=lambda r, b: (*create_fb2_file(r, b), gr.update(choices=sorted(get_data_list())), f"✨ Project '{b}' created and saved!"),
        inputs=[fb2_text_input, fb2_title_input],
        outputs=[fb2_file_output, ab_path, load_project_dropdown, editor_status]
    )
    fb2_update_btn.click(
        fn=lambda r, b: (*update_existing_fb2(r, b), f"🔄 Project '{b}' overwritten!"),
        inputs=[fb2_text_input, fb2_title_input],
        outputs=[fb2_file_output, ab_path, load_project_dropdown, editor_status]
    )
    fb2_delete_btn.click(
        fn=lambda b: (*delete_created_file(b), f"🗑 Project deleted" if b else "⚠️ Nothing to delete"),
        inputs=[fb2_title_input],
        outputs=[fb2_file_output, ab_path, editor_status]
    )

    accent_button.click(put_accents, inputs=text_input, outputs=text_input)
    tts_button.click(text_to_audio, inputs=[text_input, spk_sel, speech_rate, noise_lvl, pitch_sel, ref_audio, ref_text], outputs=audio_output)
    tts_state.change(change_tts_model, inputs=tts_state, outputs=[spk_sel, fb2tts_tab, tts_button, f5_gr])
    acc_state.change(change_acc_model, inputs=acc_state, outputs=accent_button)

    clean_tmp_btn.click(fn=clean_tmp_folder, outputs=tmp_status)
    
    # Delete model handlers — reuse the same function with confirmation
    del_model_btn.click(
        fn=delete_selected_model,
        inputs=[model_to_del, confirm_del_cb, tts_state, acc_state],
        outputs=[model_to_del, model_del_status, disk_space_display, voice_model_sel, update_del_model]
    )
    
    # Duplicate delete button inside the Update section (reuses same handler)
    update_del_btn.click(
        fn=delete_selected_model,
        inputs=[update_del_model, update_del_confirm_cb, tts_state, acc_state],
        outputs=[update_del_model, update_del_status, disk_space_display, voice_model_sel, model_to_del]
    )
    update_one_model_btn.click(fn=lambda mid: update_voice_model(mid)[0], inputs=voice_model_sel, outputs=voice_model_status)
    update_all_models_btn.click(fn=update_all_voice_models, outputs=voice_model_status)
    check_models_btn.click(fn=check_all_voice_models, outputs=voice_model_status)
    stop_model_btn.click(fn=stop_model_update, outputs=voice_model_status, queue=False)
    # Refresh disk info and model lists when opening the System tab
    def _refresh_system_tab():
        models = get_installed_models()
        voices = get_voice_models_choices()
        return (quick_check_models_local(), get_models_disk_info()[0], models, models, voices)
    system_tab.select(
        fn=_refresh_system_tab,
        outputs=[voice_model_status, disk_space_display, model_to_del, update_del_model, voice_model_sel]
    )

def _check_port_lecta(port: int) -> bool:
    """Return True if *port* is free; otherwise log the owner and decide."""
    if os.name != "nt":
        return True
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-NetTCPConnection -LocalPort {port} -ErrorAction SilentlyContinue).OwningProcess"],
            capture_output=True, text=True, timeout=5,
            creationflags=0x08000000,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return True
        for line in result.stdout.strip().splitlines():
            pid_str = line.strip()
            if pid_str and pid_str.isdigit():
                pid = int(pid_str)
                try:
                    info = subprocess.run(
                        ["powershell", "-NoProfile", "-Command",
                         f"(Get-Process -Id {pid} -ErrorAction SilentlyContinue | Select-Object ProcessName -ExpandProperty ProcessName)"],
                        capture_output=True, text=True, timeout=5,
                        creationflags=0x08000000,
                    )
                    image = info.stdout.strip() or "unknown"
                except Exception:
                    image = "unknown"
                logger.info("[PORT] %d busy, owner PID %d (%s)", port, pid, image)
                # If it's an old LECTA instance, kill it
                if image.lower() in ("python.exe", "pythonw.exe"):
                    try:
                        cmdline_result = subprocess.run(
                            ["powershell", "-NoProfile", "-Command",
                             f"(Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\").CommandLine"],
                            capture_output=True, text=True, timeout=5,
                            creationflags=0x08000000,
                        )
                        cmdline = cmdline_result.stdout.strip()
                        if "app.py" in cmdline or "fb2tts" in cmdline:
                            logger.info("[PORT] Killing old LECTA instance (PID %d)", pid)
                            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                           capture_output=True, timeout=10,
                                           creationflags=0x08000000)
                    except Exception:
                        pass
                else:
                    logger.error("[PORT] %d held by foreign process %s (PID %d). Stop it or use LECTA_PORT env var.",
                                  port, image, pid)
                    return False
    except Exception as e:
        logger.debug("[PORT] check skipped: %s", e)
    return True

if __name__ == "__main__":
    sound_dir = CURRENT_DIR / "sound"
    if not data_path.exists(): data_path.mkdir(parents=True, exist_ok=True)
    port = app_config.port if app_config.port else 7860

    if not _check_port_lecta(port):
        print(f"[PORT] {port} is held by another application. Set LECTA_PORT env var to use a different port.")
        sys.exit(1)

    threading.Timer(1.5, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()

    launch_kwargs = {
        "server_name": "127.0.0.1",
        "server_port": port,
        "share": app_config.share,
        "debug": app_config.debug,
        "inbrowser": False,
        "show_api": False,
        "allowed_paths": [str(sound_dir), str(data_path), str(CURRENT_DIR / "libs")],
        "css": custom_css,
        "head": custom_head,
        "theme": gr.themes.Soft(
            primary_hue="amber",
            neutral_hue="zinc",
            radius_size=gr.themes.sizes.radius_lg,
            spacing_size=gr.themes.sizes.spacing_md,
            font=[gr.themes.GoogleFont("Inter"), "ui-sans-serif", "system-ui", "sans-serif"],
        ),
    }

    favicon = CURRENT_DIR / "libs" / "favicon" / "lecta.ico"
    if favicon.is_file():
        launch_kwargs["favicon_path"] = str(favicon)

    # Gradio 6 removed/moved several launch() parameters (show_api, favicon_path,
    # analytics_enabled...). Keep only what the installed version really accepts
    # instead of guessing from the docs.
    allowed = set(inspect.signature(App.launch).parameters)
    dropped = sorted(k for k in launch_kwargs if k not in allowed)
    if dropped:
        logger.info("[LAUNCH] Gradio %s ignores: %s", gr.__version__, ", ".join(dropped))
    launch_kwargs = {k: v for k, v in launch_kwargs.items() if k in allowed}

    logger.info("[LAUNCH] Starting on http://127.0.0.1:%d", port)
    try:
        App.queue().launch(**launch_kwargs)
    except OSError as e:
        logger.error("[PORT] Could not bind %d: %s", port, e)
        print(f"[PORT] {port} is not available. Free it, or set LECTA_PORT env var to use a different port.")
        sys.exit(1)
