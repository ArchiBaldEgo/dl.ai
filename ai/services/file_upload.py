"""Загрузка файлов в чат: строгая валидация + извлечение текста.

Единственный владелец правила «что можно приложить к сообщению». В модель
уходит либо извлечённый сервером текст (текстовые файлы, PDF, DOCX, XLSX),
либо — для картинок — сами байты через multimodal-проход провайдера
(``ModelCaller.call(..., images=...)``). Сам файл не сохраняется и не
отдаётся обратно.

Картинки доступны только моделям со зрением (реестр ``capabilities``; у
личных моделей — ``UserModel.supports_vision``). Байты картинки не ходят
через WebSocket и не попадают в логи: HTTP-загрузка кладёт их в
Django-кэш под одноразовый токен, WS присылает только токен, consumer
забирает байты из кэша.

Почему так: вредоносный документ может нести JavaScript/OpenAction/встроенные
файлы/XFA, а DOCX/XLSX — макросы и zip-бомбы. Всё это отвергается ДО
извлечения текста; в модель уходит только очищенная текстовая выжимка.
"""

import os
import re
import secrets
import zipfile
from io import BytesIO
from xml.etree import ElementTree

from django.conf import settings
from django.core.cache import cache

from ai.core.constants import AI_CACHE_KEY_PREFIX
from ..model_clients import registry
from .user_models import find_user_model

_MAX_CHARS = 60000
_MAX_NAME = 120
_MAX_ZIP_ENTRIES = 200
_MAX_ZIP_TOTAL = 20 * 1024 * 1024
_MAX_ZIP_RATIO = 100
_IMAGE_TOKEN_TTL = 600

_TEXT_EXTENSIONS = {
    ".txt", ".md", ".rst", ".log", ".csv", ".tsv", ".json", ".jsonl", ".xml",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env", ".py", ".js",
    ".mjs", ".ts", ".tsx", ".jsx", ".java", ".c", ".h", ".cpp", ".hpp", ".cs",
    ".go", ".rs", ".rb", ".php", ".html", ".css", ".sql", ".sh", ".bash",
    ".ps1", ".asm", ".s", ".i86", ".mpc", ".pas", ".kt", ".swift", ".lua",
    ".r", ".m", ".tex",
}
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
# (magic, MIME, расширения) — magic решает тип, расширение лишь уточняет.
_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png", (".png",)),
    (b"\xff\xd8\xff", "image/jpeg", (".jpg", ".jpeg")),
    (b"GIF87a", "image/gif", (".gif",)),
    (b"GIF89a", "image/gif", (".gif",)),
    (b"RIFF", "image/webp", (".webp",)),
)

# Активное содержимое PDF: исполняемые действия и вложения. Даже если
# просмотрщик их не исполнит, такой файл в чате не нужен.
_DANGEROUS_ROOT_KEYS = (
    "/OpenAction",
    "/AA",
    "/JavaScript",
    "/JS",
    "/XFA",
    "/Launch",
    "/SubmitForm",
    "/ImportData",
    "/RichMedia",
)
_DANGEROUS_ACTION_TYPES = {
    "/JavaScript",
    "/Launch",
    "/SubmitForm",
    "/ImportData",
    "/RichMedia",
}

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SPACES_RE = re.compile(r"[ \t]+\n")
_BLANKLINES_RE = re.compile(r"\n{3,}")

_VALID_KINDS = {"text", "pdf", "docx", "xlsx", "image"}


class FileValidationError(Exception):
    """Пользовательская ошибка загрузки: code — ключ i18n (file_*)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def max_size_mb():
    """Лимит размера файла (МБ): новый ключ, затем легаси-ключ PDF."""
    for name in ("AI_FILE_MAX_SIZE_MB", "AI_PDF_MAX_SIZE_MB"):
        try:
            value = int(getattr(settings, name, 0) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    return 10


def sanitize_filename(name, default="file"):
    """Безопасная подпись файла: без путей и управляющих символов."""
    base = os.path.basename(str(name or "").replace("\\", "/"))
    base = _CONTROL_RE.sub("", base).strip()
    return base[:_MAX_NAME] or default


def sanitize_text(text):
    """Нормализация извлечённого текста (без исполняемой разметки)."""
    text = str(text or "").replace("\x00", "")
    text = _CONTROL_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _SPACES_RE.sub("\n", text)
    text = _BLANKLINES_RE.sub("\n\n", text)
    return text.strip()


def _clamp_text(text):
    """Обрезать текст до лимита; вернуть ``(text, truncated)``."""
    truncated = len(text) > _MAX_CHARS
    if truncated:
        text = text[:_MAX_CHARS].rstrip()
    return text, truncated


def _extension(name):
    return os.path.splitext(name.lower())[1]


def _read_limited(uploaded_file):
    """Прочитать файл с лимитом размера; вернуть ``(name, data)``."""
    if uploaded_file is None:
        raise FileValidationError("file_unsupported_type")
    name = sanitize_filename(getattr(uploaded_file, "name", ""))
    limit = max_size_mb() * 1024 * 1024
    try:
        size = int(getattr(uploaded_file, "size", 0) or 0)
    except (TypeError, ValueError):
        size = 0
    if size > limit:
        raise FileValidationError("file_too_large")
    data = uploaded_file.read(limit + 1)
    if not data:
        raise FileValidationError("file_bad")
    if len(data) > limit:
        raise FileValidationError("file_too_large")
    return name, data


def _decode_text(data):
    """Декодировать текст: utf-8-sig → utf-8 → cp1251."""
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        # Бинарные файлы: NUL в начале или высокая доля управляющих символов.
        if b"\x00" in data[:4096]:
            raise FileValidationError("file_binary")
        controls = len(_CONTROL_RE.findall(text))
        if controls and controls / max(len(text), 1) > 0.02:
            raise FileValidationError("file_binary")
        return text
    raise FileValidationError("file_binary")


def _validate_text(name, data):
    text = sanitize_text(_decode_text(data))
    if not text:
        raise FileValidationError("file_no_text")
    text, truncated = _clamp_text(text)
    return {"text": text, "truncated": truncated}


def _reject_active_content(reader):
    """Отвергнуть PDF с активным содержимым до извлечения текста."""
    try:
        root = reader.trailer.get("/Root")
    except Exception as exc:  # повреждённый trailer
        raise FileValidationError("file_bad") from exc
    if root is not None:
        for key in _DANGEROUS_ROOT_KEYS:
            if key in root:
                raise FileValidationError("file_active_content")
        names = root.get("/Names")
        if names is not None and ("/EmbeddedFiles" in names or "/JavaScript" in names):
            raise FileValidationError("file_active_content")
        acro = root.get("/AcroForm")
        if acro is not None and "/XFA" in acro:
            raise FileValidationError("file_active_content")
    try:
        # Только страницы, которые реально уйдут в модель: активное содержимое
        # дальше лимита страниц не попадает в извлечённый текст.
        for page in reader.pages[:50]:
            for page_key in ("/AA", "/OpenAction"):
                try:
                    present = page_key in page
                except TypeError:
                    present = page.get(page_key) is not None
                if present:
                    raise FileValidationError("file_active_content")
            annots = page.get("/Annots")
            if not annots:
                continue
            for annot_ref in annots:
                annot = annot_ref.get_object() if hasattr(annot_ref, "get_object") else annot_ref
                if not isinstance(annot, dict):
                    continue
                if "/AA" in annot:
                    raise FileValidationError("file_active_content")
                action = annot.get("/A")
                if action is not None and "/S" in action:
                    if str(action.get("/S")) in _DANGEROUS_ACTION_TYPES:
                        raise FileValidationError("file_active_content")
    except FileValidationError:
        raise
    except Exception:
        # Не смогли разобрать аннотации — не доверяем файлу.
        raise FileValidationError("file_bad")


def _validate_pdf(name, data):
    # Magic-байты: настоящий PDF начинается с "%PDF-" и заканчивается %%EOF
    # (в пределах последнего килобайта — там могут быть хвостовые пробелы).
    if not data.startswith(b"%PDF-"):
        raise FileValidationError("file_bad")
    if b"%%EOF" not in data[-2048:]:
        raise FileValidationError("file_bad")

    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - зависимость в requirements
        raise FileValidationError("file_bad") from exc

    try:
        reader = PdfReader(BytesIO(data), strict=False)
    except Exception as exc:
        raise FileValidationError("file_bad") from exc

    if getattr(reader, "is_encrypted", False):
        raise FileValidationError("file_encrypted")
    try:
        pages_total = int(reader.get_num_pages())
    except Exception as exc:
        raise FileValidationError("file_bad") from exc
    if pages_total <= 0:
        raise FileValidationError("file_bad")

    _reject_active_content(reader)

    chunks = []
    used_pages = min(pages_total, 50)
    try:
        for index in range(used_pages):
            page_text = reader.pages[index].extract_text() or ""
            if page_text:
                chunks.append(page_text)
    except Exception as exc:
        raise FileValidationError("file_bad") from exc

    text = sanitize_text("\n".join(chunks))
    if not text:
        raise FileValidationError("file_no_text")
    text, truncated = _clamp_text(text)
    return {"text": text, "truncated": truncated, "pages": pages_total}


def _open_zip(data):
    """Открыть zip с защитой от бомб (размер/записи/коэффициент)."""
    try:
        archive = zipfile.ZipFile(BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise FileValidationError("file_bad") from exc
    try:
        infos = archive.infolist()
        if len(infos) > _MAX_ZIP_ENTRIES:
            raise FileValidationError("file_bad")
        total = 0
        for info in infos:
            total += int(info.file_size or 0)
            if total > _MAX_ZIP_TOTAL:
                raise FileValidationError("file_bad")
            compressed = int(info.compress_size or 0)
            if compressed and int(info.file_size or 0) / compressed > _MAX_ZIP_RATIO:
                raise FileValidationError("file_bad")
    except Exception:
        archive.close()
        raise
    return archive


def _validate_docx(name, data):
    archive = _open_zip(data)
    try:
        names = archive.namelist()
        lowered = {entry.lower() for entry in names}
        if any(entry.endswith("vbaproject.bin") for entry in lowered):
            raise FileValidationError("file_active_content")
        if "word/document.xml" not in lowered:
            raise FileValidationError("file_bad")
        try:
            raw = archive.read("word/document.xml")
        except KeyError as exc:
            raise FileValidationError("file_bad") from exc
    finally:
        archive.close()
    # XML-бомбы/внешние сущности — до парсера.
    upper = raw.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise FileValidationError("file_active_content")
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        raise FileValidationError("file_bad") from exc

    paragraphs = []
    for paragraph in root.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p"):
        pieces = [
            node.text or ""
            for node in paragraph.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t")
        ]
        text = "".join(pieces).strip()
        if text:
            paragraphs.append(text)
    text = sanitize_text("\n".join(paragraphs))
    if not text:
        raise FileValidationError("file_no_text")
    text, truncated = _clamp_text(text)
    return {"text": text, "truncated": truncated}


def _validate_xlsx(name, data):
    archive = _open_zip(data)  # те же zip-бомб-гейты, что и у DOCX
    try:
        lowered = {entry.lower() for entry in archive.namelist()}
        if any(entry.endswith("vbaproject.bin") for entry in lowered):
            raise FileValidationError("file_active_content")
    finally:
        archive.close()
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - зависимость в requirements
        raise FileValidationError("file_bad") from exc
    try:
        workbook = load_workbook(
            BytesIO(data), read_only=True, data_only=True, keep_links=False,
        )
    except Exception as exc:
        raise FileValidationError("file_bad") from exc

    lines = []
    used = 0
    try:
        for sheet in workbook.worksheets:
            sheet_lines = []
            for row in sheet.iter_rows(values_only=True):
                cells = ["" if value is None else str(value) for value in row]
                line = "\t".join(cells).rstrip()
                if line:
                    sheet_lines.append(line)
                    used += len(line) + 1
                    if used > _MAX_CHARS:
                        break
            if sheet_lines:
                lines.append("\n".join(sheet_lines))
            if used > _MAX_CHARS:
                break
    finally:
        workbook.close()

    text = sanitize_text("\n\n".join(lines))
    if not text:
        raise FileValidationError("file_no_text")
    text, truncated = _clamp_text(text)
    return {"text": text, "truncated": truncated or used > _MAX_CHARS}


def _validate_image(name, data):
    lowered = name.lower()
    matched = None
    for magic, mime, extensions in _IMAGE_MAGIC:
        if data.startswith(magic):
            matched = (mime, extensions)
            break
    if matched is None:
        raise FileValidationError("file_bad")
    mime, extensions = matched
    if mime == "image/webp" and (len(data) < 12 or data[8:12] != b"WEBP"):
        raise FileValidationError("file_bad")
    if not lowered.endswith(extensions):
        raise FileValidationError("file_bad")
    return {"mime": mime, "data": data}


def validate_file_upload(uploaded_file):
    """Проверить загруженный файл и вернуть dict с метаданными.

    ``kind`` — ``text`` / ``pdf`` / ``docx`` / ``xlsx`` / ``image``.
    Для текстовых kind'ов — ``text``/``truncated`` (у PDF ещё ``pages``);
    для картинки — ``mime`` и ``data`` (байты; view вырезает их перед JSON).

    Бросает ``FileValidationError`` с кодом ``file_*``.
    """
    name, data = _read_limited(uploaded_file)
    extension = _extension(name)

    base = {"name": name, "size": len(data)}

    if extension == ".pdf":
        info = _validate_pdf(name, data)
        return {**base, "kind": "pdf", "mime": "application/pdf", **info}
    if extension == ".docx":
        info = _validate_docx(name, data)
        return {**base, "kind": "docx", "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", **info}
    if extension == ".xlsx":
        info = _validate_xlsx(name, data)
        return {**base, "kind": "xlsx", "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", **info}
    if extension in _IMAGE_EXTENSIONS:
        info = _validate_image(name, data)
        return {**base, "kind": "image", **info}
    if extension in _TEXT_EXTENSIONS:
        info = _validate_text(name, data)
        return {**base, "kind": "text", "mime": "text/plain", **info}
    raise FileValidationError("file_unsupported_type")


def file_supports_vision(model_key, user=None):
    """Умеет ли модель принимать изображения."""
    key = str(model_key or "").strip()
    if not key:
        return False
    if key.startswith("User_"):
        model = find_user_model(user, key) if user is not None else None
        return bool(model and model.supports_vision)
    return bool(registry.capabilities(key).get("vision"))


def attachment_owner(user, user_info=None):
    """Стабильный владелец токена картинки (совпадает на HTTP и WS).

    Для Django-пользователя — pk (одинаков в обеих точках). Для чистого
    внешнего пользователя (строка user id) — ``ext:<id>``.
    """
    pk = getattr(user, "pk", None)
    if pk:
        return f"user:{pk}"
    if isinstance(user, str) and user.strip():
        return f"ext:{user.strip()}"
    if isinstance(user_info, dict):
        external = str(user_info.get("userId") or "").strip()
        if external:
            return f"ext:{external}"
    return ""


def _token_cache_key(token):
    return f"{AI_CACHE_KEY_PREFIX}:file_token:{token}"


def store_image_token(owner, name, mime, data, ttl=_IMAGE_TOKEN_TTL):
    """Положить байты картинки в кэш под одноразовый токен."""
    token = secrets.token_urlsafe(32)
    try:
        cache.set(
            _token_cache_key(token),
            {"owner": owner, "name": name, "mime": mime, "data": data},
            ttl,
        )
    except Exception as exc:  # недоступный кэш — не инлайним байты в WS
        raise FileValidationError("file_store_unavailable") from exc
    return token


def take_image_token(token, owner):
    """Забрать картинку по токену (одноразово) или None."""
    token = str(token or "").strip()
    if not token:
        return None
    key = _token_cache_key(token)
    try:
        payload = cache.get(key)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("owner") != owner:
        return None
    # Одноразовость — best effort: cache.delete после успешного get.
    try:
        cache.delete(key)
    except Exception:
        pass
    return payload


def attachment_payload(data):
    """Достать вложение из WS-payload (новый ``file`` или легаси ``pdf``)."""
    if not isinstance(data, dict):
        return None
    attachment = data.get("file")
    if isinstance(attachment, dict):
        return attachment
    legacy = data.get("pdf")
    if isinstance(legacy, dict):
        return {**legacy, "kind": legacy.get("kind") or "pdf"}
    return None


def _file_labels(language):
    lang = str(language or "").strip()
    if lang in ("English", "Английский"):
        return {
            "text": "File content",
            "pdf": "PDF file content",
            "docx": "DOCX document content",
            "xlsx": "XLSX spreadsheet content",
            "image": "Image",
            "pages": "page(s)",
            "truncated": "truncated",
        }
    if lang in ("French", "Français", "Французский"):
        return {
            "text": "Contenu du fichier",
            "pdf": "Contenu du fichier PDF",
            "docx": "Contenu du document DOCX",
            "xlsx": "Contenu du tableur XLSX",
            "image": "Image",
            "pages": "page(s)",
            "truncated": "tronqué",
        }
    return {
        "text": "Содержимое файла",
        "pdf": "Содержимое PDF-файла",
        "docx": "Содержимое документа DOCX",
        "xlsx": "Содержимое таблицы XLSX",
        "image": "Изображение",
        "pages": "стр.",
        "truncated": "обрезано",
    }


def build_file_block(file_info, language=""):
    """Текстовый блок вложения для сообщения модели (или "").

    Повторно санитизирует клиентские данные: WS-payload приходит из браузера,
    доверять полю ``text`` нельзя. Для картинки — только маркер: байты идут
    отдельным multimodal-каналом, не текстом.
    """
    if not isinstance(file_info, dict):
        return ""
    kind = str(file_info.get("kind") or "").strip()
    if kind not in _VALID_KINDS:
        return ""
    labels = _file_labels(language)
    name = sanitize_filename(file_info.get("name") or "file")
    if kind == "image":
        return f"[{labels['image']}: {name}]"

    text = sanitize_text(file_info.get("text") or "")
    if not text:
        return ""
    text, _ = _clamp_text(text)
    meta = name
    if kind == "pdf":
        try:
            pages = int(file_info.get("pages") or 0)
        except (TypeError, ValueError):
            pages = 0
        if pages > 0:
            meta += f" ({pages} {labels['pages']})"
    if file_info.get("truncated"):
        meta += f" — {labels['truncated']}"
    return f"[{labels[kind]}: {meta}]\n{text}"
