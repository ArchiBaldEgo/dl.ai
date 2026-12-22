"""Чтение исходников из архивов RAR, ZIP и 7z.

Архив приходит либо из пакетного API DL (RAR-выгрузка протокола), либо прямо из
протокола преподавателя: студент мог сдать решение одним архивом. Все читатели
возвращают пары «путь в архиве — текст или None»: None означает «файл есть, но
проверять его не нужно» (не программа, слишком большой, двоичный).
"""

import shutil
import subprocess
import zipfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

RAR_SIGNATURES = {b"Rar!\x1a\x07\x00": "rar", b"Rar!\x1a\x07\x01\x00": "rar5"}
ZIP_SIGNATURES = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
SEVEN_ZIP_SIGNATURE = b"7z\xbc\xaf\x27\x1c"

# Общие лимиты распаковки: одинаковы и для одиночной проверки, и для пакета.
ARCHIVE_MAX_FILES = 1000
ARCHIVE_MAX_UNPACKED_BYTES = 200 * 1024 * 1024
ARCHIVE_MAX_UPLOAD_BYTES = 20 * 1024 * 1024

PROGRAM_EXTENSIONS = frozenset("""
    .asm .bas .c .cc .clj .cljc .cljs .cob .coffee .cpp .cs .cxx .d .dart .dpr .el .erl .ex
    .exs .f .f90 .fs .fsx .go .h .hh .hpp .hs .hxx .java .jl .js .jsx .kts .kt
    .lisp .lpr .lua .m .mjs .ml .mli .nim .ocaml .p .pas .php .pl .pp .pro .py .pyw .r .rb
    .rs .scala .scm .sh .sql .swift .tcl .ts .tsx .vb .vbs .zig
    .g131 .g131x64 .g142 .ppw26 .g131x64 .abc .abc390 .g131d .py37 
    .py311 .bc5 .c34 .c48 .cs4 .cs7 .cs11 .g34 .gc4 .g48 .g49 .g53 .g53d
    .g54 .g73 .gnu .java4–java7 .mvc .mvc9 .ppw .ppw02 .ppw24 .ppw30 .ppw32 .py2 .pypy .rs19 .i86 .mpc .v
""".split())
IGNORED_FOLDERS = frozenset({"__pycache__", "node_modules", "venv"})


class InvalidCheckArchive(ValueError):
    pass


class ArchiveReaderUnavailable(RuntimeError):
    pass


def is_program(path):
    """Будет ли файл из архива проверяться как исходник программы."""
    parts = path.split("/")
    return (
        len(path) <= 1024
        and len(parts) <= 32
        and "\\" not in path
        and not any(ord(char) < 32 for char in path)
        and all(part and not part.startswith(".") for part in parts)
        and not any(part.lower() in IGNORED_FOLDERS for part in parts[:-1])
        and PurePosixPath(path).suffix.lower() in PROGRAM_EXTENSIONS
    )


def sniff_archive_format(header):
    """Определяет формат по первым байтам: rar, zip, 7z или None."""
    for signature, name in RAR_SIGNATURES.items():
        if header.startswith(signature):
            return name
    if any(header.startswith(signature) for signature in ZIP_SIGNATURES):
        return "zip"
    if header.startswith(SEVEN_ZIP_SIGNATURE):
        return "7z"
    return None


def is_archive(upload):
    """Архив ли это — по содержимому, а не по расширению файла."""
    upload.seek(0)
    header = upload.read(12)
    upload.seek(0)
    return sniff_archive_format(header) is not None


def read_archive(upload, *, max_files, max_total_bytes, max_file_bytes, is_program):
    """Читает RAR, ZIP или 7z и отдаёт (путь, текст или None) для каждой записи."""
    upload.seek(0)
    archive_format = sniff_archive_format(upload.read(12))
    upload.seek(0)
    if archive_format in ("rar", "rar5"):
        yield from read_rar(upload, max_files=max_files, max_total_bytes=max_total_bytes,
                            max_file_bytes=max_file_bytes, is_program=is_program)
    elif archive_format == "zip":
        yield from read_zip(upload, max_files=max_files, max_total_bytes=max_total_bytes,
                            max_file_bytes=max_file_bytes, is_program=is_program)
    elif archive_format == "7z":
        yield from read_7z(upload, max_files=max_files, max_total_bytes=max_total_bytes,
                           max_file_bytes=max_file_bytes, is_program=is_program)
    else:
        raise InvalidCheckArchive("Передайте архив RAR, ZIP или 7z.")


def read_zip(upload, *, max_files, max_total_bytes, max_file_bytes, is_program):
    """ZIP читается стандартной библиотекой: видны размеры, CRC и признак симлинка."""
    upload.seek(0)
    try:
        archive = zipfile.ZipFile(upload)
    except (zipfile.BadZipFile, OSError) as exc:
        raise InvalidCheckArchive("Не удалось прочитать ZIP. Проверьте, что архив целый.") from exc
    with archive:
        infos = archive.infolist()
        if len(infos) > max_files * 32:
            raise InvalidCheckArchive("В архиве слишком много записей.")
        paths = set()
        total_size = 0
        selected = set()
        for info in infos:
            if info.is_dir():
                continue
            if info.flag_bits & 0x1:
                raise InvalidCheckArchive("Архив с паролем не поддерживается.")
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise InvalidCheckArchive("Архив должен содержать только обычные файлы и папки.")
            path = _entry_path(info.filename)
            if path in paths:
                raise InvalidCheckArchive("В архиве есть файлы с одинаковым путём.")
            paths.add(path)
            if len(paths) > max_files:
                raise InvalidCheckArchive(f"В архиве может быть до {max_files} файлов.")
            size = info.file_size
            if size is None or size < 0:
                raise InvalidCheckArchive("Не удалось определить размер записи в ZIP.")
            total_size += size
            if total_size > max_total_bytes:
                raise InvalidCheckArchive("Общий размер распакованных файлов превышает лимит.")
            if size <= max_file_bytes and is_program(path):
                selected.add(path)
        for info in infos:
            if info.is_dir():
                continue
            path = _entry_path(info.filename)
            if path not in selected:
                yield path, None
                continue
            try:
                with archive.open(info) as source:
                    content = source.read(info.file_size + 1)
            except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
                raise InvalidCheckArchive("Не удалось прочитать ZIP. Проверьте, что архив целый.") from exc
            if len(content) != info.file_size:
                raise InvalidCheckArchive("Размер файла не совпадает с заголовком ZIP.")
            yield path, content


def read_7z(upload, *, max_files, max_total_bytes, max_file_bytes, is_program):
    """7z читается через libarchive; зашифрованные записи дают понятную ошибку."""
    try:
        from libarchive import stream_reader
        from libarchive.exception import ArchiveError
    except (ImportError, OSError) as exc:
        raise ArchiveReaderUnavailable("На сервере недоступно чтение 7z.") from exc

    upload.seek(0)
    paths = set()
    total_size = 0
    try:
        with stream_reader(upload.file, format_name="7zip", filter_name="none") as archive:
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
                    raise InvalidCheckArchive("Не удалось определить размер записи в 7z.")
                total_size += size
                if total_size > max_total_bytes:
                    raise InvalidCheckArchive("Общий размер распакованных файлов превышает лимит.")
                content = None
                if size <= max_file_bytes and is_program(path):
                    content = bytearray()
                    for block in entry.get_blocks():
                        if len(content) + len(block) > size:
                            raise InvalidCheckArchive("Размер файла не совпадает с заголовком 7z.")
                        content.extend(block)
                    if len(content) != size:
                        raise InvalidCheckArchive("Размер файла не совпадает с заголовком 7z.")
                yield path, content
    except (ArchiveError, UnicodeError, OSError) as exc:
        raise InvalidCheckArchive("Не удалось прочитать 7z. Проверьте, что архив целый и без пароля.") from exc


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
    except (ArchiveError, UnicodeError, OSError) as exc:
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
        raise InvalidCheckArchive("Не удалось прочитать имя файла в архиве.")
    # Суррогаты в имени (битые кодировки архива) должны долететь как
    # UnicodeError до read_7z/read_rar: там он маппится в форматное
    # сообщение «Не удалось прочитать RAR/7z…».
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
