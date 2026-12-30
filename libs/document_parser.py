import re
import shutil
import logging
import zipfile
import tempfile
from pathlib import Path
from libs.utils import data_path

logger = logging.getLogger(__name__)

#: Расширения, которые парсер умеет превращать в FB2-проект.
#: Используется и для файлов, лежащих внутри ZIP-архива.
SUPPORTED_TEXT_EXTS = {
    ".fb2", ".txt", ".md", ".html", ".htm", ".csv", ".json",
    ".rtf", ".docx", ".doc", ".pdf", ".epub",
}

#: Максимальная глубина вложенных архивов (1 = архив внутри архива).
_MAX_ZIP_DEPTH = 2


def _natural_key(name: str):
    """Человеческая сортировка: '2' раньше '10'."""
    return [int(t) if t.isdigit() else t.lower()
            for t in re.split(r"(\d+)", name)]


def _sanitize_project_name(raw: str) -> str:
    """Оставляет в имени только буквы/цифры/_/- (кириллица и латиница)."""
    return re.sub(r"[^a-zA-Z0-9_\-а-яА-Я]", "", raw or "") or "MyBook"


def _ensure_project(ab_name: str, source_path: Path) -> tuple[Path, Path]:
    """Создаёт каталог проекта, cover.jpg и _source_path.txt.
    Возвращает (ab_path, destination_fb2_path)."""
    ab_path = data_path / ab_name
    ab_path.mkdir(parents=True, exist_ok=True)

    # Исходный файл нужен фоновому воркеру, чтобы положить пакет из 3 файлов
    # рядом с исходником. Для книг из ZIP пишем путь к самому архиву.
    try:
        (ab_path / "_source_path.txt").write_text(
            str(Path(source_path).resolve()), encoding="utf-8")
    except Exception:
        pass

    cover_path = ab_path / "cover.jpg"
    if not cover_path.exists():
        try:
            from PIL import Image
            Image.new("RGB", (300, 300), color=(50, 50, 50)).save(
                cover_path, format="JPEG")
        except Exception as e:
            logger.warning(f"Cover creation failed for {ab_name}: {e}")

    return ab_path, ab_path / f"{ab_name}.fb2"


def _extract_zip(zip_path: Path, tmp_dir: Path | None = None,
                 _depth: int = 0) -> tuple[list[Path], Path]:
    """Распаковывает ZIP во временный каталог (рекурсивно, до _MAX_ZIP_DEPTH).

    Возвращает (list[Path], temp_dir). Вызывающий обязан удалить temp_dir,
    когда извлечённые файлы больше не нужны.
    Пропускает служебные записи (__MACOSX, скрытые, зашифрованные) и
    защищается от zip-slip (берётся только имя файла).
    """
    owned = tmp_dir is None
    if owned:
        tmp_dir = Path(tempfile.mkdtemp(prefix="fb2tts_zip_"))
    extracted: list[Path] = []
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                member = info.filename
                if info.is_dir() or member.endswith("/"):
                    continue
                parts = Path(member).parts
                # macOS-мусор, скрытые и служебные записи
                if any(p.startswith(".") or p == "__MACOSX" for p in parts):
                    continue
                # Зашифрованный член распаковать без пароля нельзя
                if getattr(info, "flag_bits", 0) & 0x1:
                    logger.warning(f"ZIP: skipping encrypted entry {member}")
                    continue
                safe_name = Path(member).name
                if not safe_name:
                    continue
                dest = tmp_dir / safe_name
                counter = 1
                while dest.exists():
                    dest = tmp_dir / f"{dest.stem}_{counter}{dest.suffix}"
                    counter += 1
                try:
                    with zf.open(info) as src, open(dest, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted.append(dest)
                except Exception as e:
                    logger.warning(f"ZIP extract error for {member}: {e}")
        # Вложенные архивы (до _MAX_ZIP_DEPTH уровней) — в тот же tmp_dir
        if _depth < _MAX_ZIP_DEPTH:
            nested = [p for p in extracted if p.suffix.lower() == ".zip"]
            for nz in nested:
                extracted.remove(nz)
                try:
                    sub_files, _ = _extract_zip(
                        nz, tmp_dir=tmp_dir, _depth=_depth + 1)
                    extracted.extend(sub_files)
                except Exception as e:
                    logger.warning(f"Nested ZIP extract error: {e}")
                finally:
                    try:
                        nz.unlink(missing_ok=True)
                    except OSError:
                        pass
    except Exception as e:
        logger.error(f"ZIP archive error: {e}")
        if owned:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return extracted, tmp_dir


def _parse_zip_document(zip_path: Path, remove_ru: bool,
                        collect: list[str] | None) -> tuple[str | None, str | None]:
    """Разбирает ВСЕ поддерживаемые файлы внутри ZIP-архива.

    Каждый внутренний текст становится отдельным проектом
    (data/<имя>/<имя>.fb2). Все имена складываются в *collect*,
    возвращается первое из них. Временный каталог удаляется всегда.
    """
    names: list[str] = []
    errors: list[str] = []
    tmp_dir: Path | None = None
    try:
        try:
            extracted, tmp_dir = _extract_zip(zip_path)
        except Exception as e:
            return None, f"ZIP read error: {e}"

        supported = [p for p in extracted if p.suffix.lower() in SUPPORTED_TEXT_EXTS]
        for p in extracted:
            if p.suffix.lower() not in SUPPORTED_TEXT_EXTS:
                logger.info(f"ZIP: unsupported extension {p.suffix.lower()} for {p.name}")
        if not supported:
            return None, "ZIP archive is empty or contains no supported files"

        supported.sort(key=lambda p: _natural_key(p.name))
        used_names: set[str] = set()
        for ef in supported:
            name = _sanitize_project_name(ef.stem)
            # Уникальное имя внутри архива (одинаковые стемы с разными
            # расширениями, напр. book.txt и book.fb2)
            if name in used_names:
                idx = 2
                while f"{name}_{idx}" in used_names:
                    idx += 1
                name = f"{name}_{idx}"
            used_names.add(name)

            sub_name, sub_err = parse_and_save_document(
                str(ef), remove_ru, collect=collect, source_path=zip_path,
                name_override=name)
            if sub_err:
                errors.append(f"{ef.name}: {sub_err}")
                logger.warning(f"ZIP: skipping {ef.name}: {sub_err}")
            elif sub_name:
                names.append(sub_name)
                logger.info(f"ZIP: extracted & processed {ef.name} → {sub_name}")

        if not names:
            detail = f" ({errors[0]})" if errors else ""
            return None, f"ZIP: no parsable files found inside{detail}"
        logger.info(
            f"ZIP: {len(names)} project(s) created from {zip_path.name}: "
            + ", ".join(names))
        return names[0], None
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def parse_and_save_document(file_path_str, remove_ru, collect=None,
                            source_path=None, name_override=None):
    """Превращает локальный файл в проект FB2: data/<имя>/<имя>.fb2.

    Возвращает (ab_name, error_msg). Для ZIP-архива создаётся по проекту на
    каждый поддерживаемый внутренний файл: все имена добавляются в *collect*
    (если передан), возвращается первое из них. Если ни один файл внутри
    архива не распарсился — (None, "ZIP: ...").

    *source_path* — реальный путь исходника (для ZIP это сам архив), его
    записываем в _source_path.txt, чтобы фоновый воркер положил пакет рядом.
    *name_override* — имя проекта, отличное от имени файла (для ZIP).
    """
    dropbox_path = Path(file_path_str)
    ext = dropbox_path.suffix.lower()

    if ext == ".zip":
        return _parse_zip_document(dropbox_path, remove_ru, collect=collect)

    ab_name = _sanitize_project_name(name_override or dropbox_path.stem)
    src_for_package = source_path or file_path_str

    logger.info(f"📥 Started processing local file: {dropbox_path.name}")

    if ext == ".fb2":
        ab_path, destination_path = _ensure_project(ab_name, src_for_package)
        shutil.copy(file_path_str, destination_path)
        logger.info(f"✅ Local file '.fb2' copied successfully: {ab_name}")
        if collect is not None:
            collect.append(ab_name)
        return ab_name, None

    raw_text = ""
    if ext in [".html", ".htm"]:
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(
                dropbox_path.read_text(encoding="utf-8", errors="ignore"),
                "html.parser")
            raw_text = soup.get_text(separator="\n")
        except ImportError:
            return None, "Install the library: pip install beautifulsoup4"
    elif ext == ".rtf":
        try:
            from striprtf.striprtf import rtf_to_text
            raw_text = rtf_to_text(dropbox_path.read_text(errors="ignore"))
        except ImportError:
            return None, "Install the library: pip install striprtf"
    elif ext in [".txt", ".md"]:
        for enc in ["utf-8", "utf-16", "cp1251", "latin-1"]:
            try:
                raw_text = dropbox_path.read_text(encoding=enc)
                break
            except UnicodeDecodeError:
                continue
    elif ext == ".json":
        import json
        try:
            data = json.loads(dropbox_path.read_text(encoding="utf-8"))

            def extract_strings(obj):
                strings = []
                if isinstance(obj, dict):
                    for v in obj.values():
                        strings.extend(extract_strings(v))
                elif isinstance(obj, list):
                    for item in obj:
                        strings.extend(extract_strings(item))
                elif isinstance(obj, str):
                    strings.append(obj)
                return strings

            raw_text = "\n".join(extract_strings(data))
        except Exception as e:
            logger.error(f"JSON read error: {e}")
            return None, f"JSON read error: {e}"
    elif ext == ".csv":
        import csv
        try:
            with open(file_path_str, "r", encoding="utf-8", newline="") as f:
                raw_text = "\n".join([" ".join(row) for row in csv.reader(f)])
        except UnicodeDecodeError:
            with open(file_path_str, "r", encoding="cp1251", newline="") as f:
                raw_text = "\n".join([" ".join(row) for row in csv.reader(f)])
    elif ext == ".pdf":
        try:
            import PyPDF2
            with open(file_path_str, "rb") as f:
                reader = PyPDF2.PdfReader(f)
                for page in reader.pages:
                    t = page.extract_text()
                    if t:
                        raw_text += t + "\n"
        except ImportError:
            return None, "Install the library: pip install PyPDF2"
    elif ext == ".epub":
        try:
            import ebooklib
            from ebooklib import epub
            from bs4 import BeautifulSoup
            book = epub.read_epub(file_path_str)
            for item in book.get_items():
                if item.get_type() == ebooklib.ITEM_DOCUMENT:
                    raw_text += BeautifulSoup(
                        item.get_content(), "html.parser"
                    ).get_text(separator="\n") + "\n"
        except ImportError:
            return None, "Install the libraries: pip install EbookLib beautifulsoup4"
    elif ext in [".docx", ".doc"]:
        if ext == ".docx":
            try:
                import docx
                raw_text = "\n".join(
                    [p.text for p in docx.Document(file_path_str).paragraphs])
            except ImportError:
                return None, "Install the library: pip install python-docx"
        else:
            matches = re.findall(
                r"[А-Яа-яЁё0-9\s.,!?\-a-zA-Z]{4,}",
                dropbox_path.read_bytes().decode("cp1251", errors="ignore"))
            raw_text = "\n".join(matches)
    else:
        return None, f"Unsupported file type: {ext}"

    if remove_ru:
        raw_text = re.sub(r"[А-Яа-яЁё]+", "", raw_text)
        raw_text = re.sub(r" +", " ", raw_text)
        raw_text = "\n".join([s.strip() for s in raw_text.splitlines() if s.strip()])

    clean_text = raw_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    paragraphs = clean_text.split("\n")
    CHUNK_SIZE = 9999
    sections_xml = ""
    current_paras = []
    for p in paragraphs:
        if p.strip():
            current_paras.append(f"<p>{p.strip()}</p>")
        if len(current_paras) >= CHUNK_SIZE:
            sections_xml += "<section>\n" + "\n".join(current_paras) + "\n</section>\n"
            current_paras = []
    if current_paras:
        sections_xml += "<section>\n" + "\n".join(current_paras) + "\n</section>\n"

    fb2_template = (
        f"<?xml version=\"1.0\" encoding=\"utf-8\"?>\n"
        f"<FictionBook xmlns=\"http://www.gribuser.ru/xml/fictionbook/2.0\">\n"
        f"  <description><title-info><book-title>{ab_name}</book-title></title-info></description>\n"
        f"  <body>{sections_xml}</body>\n</FictionBook>"
    )

    ab_path, destination_path = _ensure_project(ab_name, src_for_package)
    destination_path.write_text(fb2_template, encoding="utf-8")

    logger.info(f"✅ Local file '{ext}' successfully converted to FB2: {ab_name}")
    if collect is not None:
        collect.append(ab_name)
    return ab_name, None
