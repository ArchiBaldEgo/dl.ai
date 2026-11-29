"""Чтение исходников из RAR; плотный RAR4 извлекается во временный каталог."""

import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

RAR_SIGNATURES = {b"Rar!\x1a\x07\x00": "rar", b"Rar!\x1a\x07\x01\x00": "rar5"}


class InvalidCheckArchive(ValueError):
    pass


class ArchiveReaderUnavailable(RuntimeError):
    pass


def read_rar(upload, *, max_files, max_total_bytes, max_file_bytes, is_program):
    header = upload.read(12)
    upload.seek(0)
    archive_format = next((name for signature, name in RAR_SIGNATURES.items() if header.startswith(signature)), None)
    if not archive_format:
        raise InvalidCheckArchive("Передайте архив RAR.")
    # libarchive не умеет читать плотные RAR4. Флаг SOLID находится в заголовке архива.
    if archive_format == "rar" and header[9:10] == b"\x73" and int.from_bytes(header[10:12], "little") & 8:
        yield from _read_solid_rar(upload, max_files=max_files, max_total_bytes=max_total_bytes,
                                   max_file_bytes=max_file_bytes, is_program=is_program)
        return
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


def _read_solid_rar(upload, *, max_files, max_total_bytes, max_file_bytes, is_program):
    """Проверяет заголовки и один раз извлекает только подходящие исходники."""
    try:
        import rarfile
    except ImportError as exc:
        raise ArchiveReaderUnavailable("На сервере недоступно чтение плотного RAR.") from exc

    try:
        with TemporaryDirectory(prefix="check-ai-rar-") as directory:
            root = Path(directory)
            source = root / "input.rar"
            output = root / "files"
            output.mkdir()
            upload.seek(0)
            with source.open("wb") as saved:
                shutil.copyfileobj(upload.file, saved)

            with rarfile.RarFile(source, errors="strict") as archive:
                if archive.needs_password():
                    raise InvalidCheckArchive("RAR с паролем не поддерживается.")
                entries = []
                paths = set()
                selected = []
                total_size = 0
                for index, entry in enumerate(archive.infolist()):
                    if index >= max_files * 32:
                        raise InvalidCheckArchive("В архиве слишком много записей.")
                    path = _entry_path(entry.filename.rstrip("/") if entry.is_dir() else entry.filename)
                    if entry.is_dir():
                        continue
                    if not entry.is_file():
                        raise InvalidCheckArchive("Архив должен содержать только обычные файлы и папки.")
                    if path in paths:
                        raise InvalidCheckArchive("В архиве есть файлы с одинаковым путём.")
                    if len(entries) >= max_files:
                        raise InvalidCheckArchive(f"В архиве может быть до {max_files} файлов.")
                    size = entry.file_size
                    if size is None or size < 0:
                        raise InvalidCheckArchive("Не удалось определить размер записи в RAR.")
                    total_size += size
                    if total_size > max_total_bytes:
                        raise InvalidCheckArchive("Общий размер распакованных файлов превышает лимит.")
                    paths.add(path)
                    entries.append((index, path, size))
                    if size <= max_file_bytes and is_program(path):
                        selected.append(str(index))

            if selected:
                try:
                    process = subprocess.run(
                        ["unar", "-q", "-D", "-nr", "-k", "skip", "-o", str(output),
                         "-i", str(source), *selected],
                        capture_output=True, timeout=120, check=False,
                    )
                except FileNotFoundError as exc:
                    raise ArchiveReaderUnavailable("На сервере недоступно чтение плотного RAR.") from exc
                except subprocess.TimeoutExpired as exc:
                    raise InvalidCheckArchive("Превышено время распаковки RAR.") from exc
                if process.returncode:
                    raise InvalidCheckArchive("Не удалось распаковать RAR. Проверьте, что архив целый и без пароля.")

            selected = set(selected)
            for index, path, size in entries:
                content = None
                if str(index) in selected:
                    extracted = output.joinpath(*path.split("/"))
                    if (extracted.is_symlink() or not extracted.is_file()
                            or not extracted.resolve().is_relative_to(output.resolve())
                            or extracted.stat().st_size != size):
                        raise InvalidCheckArchive("Содержимое RAR не совпадает с его заголовком.")
                    content = extracted.read_bytes()
                yield path, content
    except (rarfile.Error, UnicodeError, OSError) as exc:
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
