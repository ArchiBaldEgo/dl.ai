"""Форма проверки решения на признаки использования ИИ."""

import codecs
import re
from time import monotonic

from django import forms
from django.db import transaction
from django.http import HttpResponseForbidden, JsonResponse
from django.template.response import TemplateResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from ..constants import CHECK_AI_TITLE
from ..models import AICheckBatch, AICheckBatchFile
from ..services.check_ai_archive import (
    ARCHIVE_MAX_FILES, ARCHIVE_MAX_UNPACKED_BYTES, ARCHIVE_MAX_UPLOAD_BYTES,
    ArchiveReaderUnavailable, InvalidCheckArchive, is_archive, is_program, read_archive,
    sniff_archive_format,
)
from ..services.pangram_client import PangramError, check_text
from .permissions import can_access_check_ai
from .site import ai_admin_site

MAX_INPUT_MIB = 1
SHORT_INPUT_WORDS = 50
ARCHIVE_MAX_UPLOAD_LABEL = f"{ARCHIVE_MAX_UPLOAD_BYTES // (1024 * 1024)} МиБ"


def _decode_uploaded_text(content: bytes) -> str:
    if content.startswith(codecs.BOM_UTF8):
        return content.decode("utf-8-sig")
    # Метка UTF-32 LE начинается с тех же байтов, что и метка UTF-16 LE.
    if content.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return content.decode("utf-32")
    if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return content.decode("utf-16")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode("cp1251")


def check_name_field():
    return forms.CharField(
        label="Название проверки",
        required=False,
        max_length=AICheckBatch.NAME_MAX_LENGTH,
        widget=forms.TextInput(attrs={"placeholder": "Необязательно"}),
        error_messages={
            "max_length": f"Название проверки должно быть не длиннее {AICheckBatch.NAME_MAX_LENGTH} символов.",
            "null_characters_not_allowed": "Название содержит недопустимый нулевой символ.",
        },
    )


def _archive_source_text(content: bytes):
    """Текст исходника из архива; None — файл двоичный и проверять его нельзя."""
    try:
        text = _decode_uploaded_text(content)
    except UnicodeDecodeError:
        return None
    if "\x00" in text or re.search(r"[\x01-\x08\x0e-\x1f\x7f-\x9f]", text):
        return None
    return text


class CheckAiForm(forms.Form):
    max_input_mib = MAX_INPUT_MIB

    name = check_name_field()
    text = forms.CharField(
        label="Текст решения",
        required=False,
        strip=False,
        widget=forms.Textarea(attrs={"rows": 6}),
        error_messages={
            "null_characters_not_allowed": "Текст содержит недопустимый нулевой символ.",
        },
    )
    file = forms.FileField(
        label="Файл решения",
        required=False,
        help_text=(
            f"Текстовый файл, исходный код или архив RAR, ZIP, 7z до {ARCHIVE_MAX_UPLOAD_LABEL}. "
            "Исходники программ из архива проверяются вместе. Поддерживаются UTF-8, "
            "Windows-1251, а также UTF-16 и UTF-32 с меткой кодировки."
        ),
        error_messages={
            "empty": "Загруженный файл пуст.",
            "invalid": "Не удалось принять файл. Выберите файл заново.",
            "missing": "Файл не удалось получить. Выберите его заново.",
            "contradiction": "Выберите один файл для проверки.",
            "max_length": "Имя файла слишком длинное.",
        },
    )

    def clean(self):
        data = super().clean()
        if self.errors:
            return data

        text = data["text"]
        upload = data["file"]
        if text.strip() and upload:
            raise forms.ValidationError("Выберите один способ: вставьте текст или загрузите файл.")
        max_bytes = self.max_input_mib * 1024 * 1024
        if upload and is_archive(upload):
            # Студент мог сдать решение одним архивом — распаковываем сами.
            if upload.size > ARCHIVE_MAX_UPLOAD_BYTES:
                raise forms.ValidationError(
                    f"Архив больше {ARCHIVE_MAX_UPLOAD_LABEL}.", code="input_too_large",
                )
            text, data["archive"] = self._read_archive(upload, max_bytes)
        elif upload:
            if upload.size > max_bytes:
                raise forms.ValidationError(
                    f"Максимальный размер файла — {self.max_input_mib} МиБ.", code="input_too_large",
                )
            try:
                text = _decode_uploaded_text(upload.read())
            except UnicodeDecodeError as exc:
                raise forms.ValidationError(
                    "Не удалось прочитать кодировку файла. Пересохраните его в UTF-8."
                ) from exc

        if not text.strip():
            raise forms.ValidationError("Введите текст или выберите непустой текстовый файл.")
        # Бинарный файл может декодироваться как Windows-1251, но содержит управляющие символы.
        has_control_characters = upload and re.search(r"[\x01-\x08\x0e-\x1f\x7f-\x9f]", text)
        if "\x00" in text or has_control_characters:
            raise forms.ValidationError("Для проверки нужен обычный текст или исходный код.")
        try:
            size = len(text.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise forms.ValidationError("Текст содержит недопустимые символы.") from exc
        if size > max_bytes:
            raise forms.ValidationError(
                f"Максимальный размер текста — {self.max_input_mib} МиБ.", code="input_too_large",
            )
        data["text"] = text
        return data

    def _read_archive(self, upload, max_bytes):
        """Распаковывает архив и склеивает исходники программ в один текст."""
        upload.seek(0)
        archive_format = sniff_archive_format(upload.read(12))
        upload.seek(0)
        parts = []
        skipped = []
        files = 0
        total = 0
        truncated = False
        try:
            for path, content in read_archive(
                upload,
                max_files=ARCHIVE_MAX_FILES,
                max_total_bytes=ARCHIVE_MAX_UNPACKED_BYTES,
                max_file_bytes=max_bytes,
                is_program=is_program,
            ):
                files += 1
                if content is None:
                    skipped.append(path)
                    continue
                source = _archive_source_text(content)
                if source is None:
                    skipped.append(path)
                    continue
                block = f"--- {path} ---\n{source.strip()}\n"
                encoded = block.encode("utf-8")
                if total + len(encoded) > max_bytes:
                    truncated = True
                    break
                parts.append(block)
                total += len(encoded)
        except InvalidCheckArchive as exc:
            raise forms.ValidationError(str(exc)) from exc
        except ArchiveReaderUnavailable as exc:
            raise forms.ValidationError(str(exc)) from exc
        if not parts:
            raise forms.ValidationError("В архиве нет исходников для проверки.")
        return "\n".join(parts), {
            "format": archive_format or "archive",
            "files": files,
            "checked": len(parts),
            "skipped": skipped[:50],
            "truncated": truncated,
        }


def _record_single_check(user, data, started_at, duration_seconds, result, error):
    status = AICheckBatchFile.Status.DONE if result is not None else AICheckBatchFile.Status.ERROR
    with transaction.atomic():
        check = AICheckBatch.objects.create(
            kind=AICheckBatch.Kind.SINGLE,
            created_by=user,
            created_at=started_at,
            checker_name=(user.get_full_name() or user.get_username()) if user is not None else "DL",
            name=data["name"],
        )
        # Исходник сохраняем у любой проверки (не только подозрительной):
        # из протокола по ссылке открывается любая проверенная программа.
        check.files.create(
            relative_path=data["file"].name if data["file"] else "Текст решения",
            status=status,
            result=result or {},
            source_text=data["text"],
            error=error or "",
            checked_at=timezone.now(),
            duration_seconds=duration_seconds,
        )
    return check


def run_single_check(user, data):
    text = data["text"]
    started_at = timezone.now()
    started = monotonic()
    result, error, status = None, None, 200
    try:
        result = check_text(text)
        result["short_input"] = len(text.split()) < SHORT_INPUT_WORDS
    except PangramError as exc:
        status, error = exc.status, str(exc)
    check = _record_single_check(user, data, started_at, monotonic() - started, result, error)
    return check, result, error, status


@require_http_methods(["GET", "POST"])
def admin_check_ai_view(request):
    if not can_access_check_ai(request):
        return HttpResponseForbidden("У вас нет доступа к проверке на ИИ.")

    form = CheckAiForm()
    status = 200
    result = None
    error = None
    if request.method == "POST":
        form = CheckAiForm(request.POST, request.FILES)
        if form.is_valid():
            _, result, error, status = run_single_check(request.user, form.cleaned_data)
        else:
            status = 400

        # Та же проверка доступна программе через POST с параметром format=json.
        if request.GET.get("format") == "json":
            if result is not None:
                return JsonResponse(result)
            if error:
                return JsonResponse({"error": error}, status=status)
            return JsonResponse({"errors": form.errors.get_json_data()}, status=status)

    return TemplateResponse(
        request,
        "admin/ai/check_ai.html",
        {
            **ai_admin_site.each_context(request),
            "title": CHECK_AI_TITLE,
            "form": form,
            "result": result,
            "error": error,
        },
        status=status,
    )
