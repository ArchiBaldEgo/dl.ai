"""Чтение исходников из RAR без распаковки архива на диск."""

RAR_SIGNATURES = {b"Rar!\x1a\x07\x00": "rar", b"Rar!\x1a\x07\x01\x00": "rar5"}


class InvalidCheckArchive(ValueError):
    pass


class ArchiveReaderUnavailable(RuntimeError):
    pass


def read_rar(upload, *, max_files, max_total_bytes, max_file_bytes, is_program):
    header = upload.read(8)
    upload.seek(0)
    archive_format = next((name for signature, name in RAR_SIGNATURES.items() if header.startswith(signature)), None)
    if not archive_format:
        raise InvalidCheckArchive("Передайте архив RAR.")
    try:
        from libarchive import stream_reader
        from libarchive.exception import ArchiveError
    except (ImportError, OSError) as exc:
        raise ArchiveReaderUnavailable("На сервере недоступно чтение RAR.") from exc

    paths = set()
    total_size = 0
    try:
        with stream_reader(upload.file, format_name=archive_format, filter_name="none") as archive:
            for entry_count, entry in enumerate(archive, 1):
                if entry_count > max_files * 32:
                    raise InvalidCheckArchive("В архиве слишком много записей.")
                if entry.isdir:
                    continue
                if not entry.isreg or entry.islnk:
                    raise InvalidCheckArchive("Архив должен содержать только обычные файлы и папки.")
                path = _entry_path(entry.pathname)
                if path in paths:
                    raise InvalidCheckArchive("В архиве есть файлы с одинаковым путём.")
                paths.add(path)
                if len(paths) > max_files:
                    raise InvalidCheckArchive(f"В архиве может быть до {max_files} файлов.")
                size = entry.size
                if size is None or size < 0:
                    raise InvalidCheckArchive("Не удалось определить размер записи в RAR.")
                total_size += size
                if total_size > max_total_bytes:
                    raise InvalidCheckArchive("Общий размер распакованных файлов превышает лимит.")
                content = None
                if size <= max_file_bytes and is_program(path):
                    content = bytearray()
                    for block in entry.get_blocks():
                        if len(content) + len(block) > size:
                            raise InvalidCheckArchive("Размер файла не совпадает с заголовком RAR.")
                        content.extend(block)
                    if len(content) != size:
                        raise InvalidCheckArchive("Размер файла не совпадает с заголовком RAR.")
                yield path, content
    except (ArchiveError, UnicodeError) as exc:
        raise InvalidCheckArchive("Не удалось прочитать RAR. Проверьте, что архив целый и без пароля.") from exc


def _entry_path(path):
    if not isinstance(path, str):
        raise InvalidCheckArchive("Не удалось прочитать имя файла в RAR.")
    path.encode("utf-8")
    path = path.replace("\\", "/")
    parts = path.split("/")
    if (
        len(path) > 1024 or len(parts) > 32 or ":" in path
        or any(ord(char) < 32 for char in path)
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise InvalidCheckArchive("В архиве есть недопустимый путь к файлу.")
    return path
