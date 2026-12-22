import builtins
import io
import sys
import tempfile
import types
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, call, patch
from zipfile import ZipFile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase

from ai.services import check_ai_archive as archive

_UNSET = object()


def _upload(data, name="test.zip"):
    return SimpleUploadedFile(name, data)


def _zip_bytes(files):
    buf = io.BytesIO()
    with ZipFile(buf, "w") as zf:
        for name, content in files:
            zf.writestr(name, content)
    return buf.getvalue()


def _limits(**overrides):
    values = dict(
        max_files=100,
        max_total_bytes=1024 * 1024,
        max_file_bytes=1024 * 1024,
        is_program=archive.is_program,
    )
    values.update(overrides)
    return values


class _FakeZipInfo:
    def __init__(self, filename, file_size=0, *, is_dir=False, flag_bits=0, external_attr=0):
        self.filename = filename
        self.file_size = file_size
        self._is_dir = is_dir
        self.flag_bits = flag_bits
        self.external_attr = external_attr

    def is_dir(self):
        return self._is_dir


class _FakeZipArchive:
    def __init__(self, infos, contents=None, open_error=None):
        self.infos = list(infos)
        self.contents = contents or {}
        self.open_error = open_error
        self.open_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def infolist(self):
        return list(self.infos)

    def open(self, info):
        self.open_calls.append(info)
        if self.open_error is not None:
            raise self.open_error
        return io.BytesIO(self.contents.get(info.filename, b""))


def _patched_zip(fake):
    return patch("ai.services.check_ai_archive.zipfile.ZipFile", return_value=fake)


class _FakeEntry:
    def __init__(self, pathname, content=b"", *, size=_UNSET, isdir=False, isreg=True,
                 islnk=False, blocks=None, blocks_error=None):
        self.pathname = pathname
        self.content = content
        if size is _UNSET:
            if blocks is not None:
                size = sum(len(block) for block in blocks)
            else:
                size = len(content)
        self.size = size
        self.isdir = isdir
        self.isreg = isreg
        self.islnk = islnk
        self.blocks = blocks
        self.blocks_error = blocks_error

    def get_blocks(self):
        if self.blocks_error is not None:
            raise self.blocks_error
        if self.blocks is not None:
            yield from self.blocks
        elif self.content:
            yield self.content


class _FakeStreamArchive:
    def __init__(self, entries):
        self.entries = entries

    def __enter__(self):
        return iter(self.entries() if callable(self.entries) else self.entries)

    def __exit__(self, *exc):
        return False


def _libarchive_modules(entries, calls=None, error_cls=None):
    if error_cls is None:
        error_cls = type("ArchiveError", (Exception,), {})

    def stream_reader(fileobj, **kwargs):
        if calls is not None:
            calls.append((fileobj, kwargs, fileobj.tell()))
        return _FakeStreamArchive(entries)

    lib = types.ModuleType("libarchive")
    lib.__path__ = []
    exc = types.ModuleType("libarchive.exception")
    exc.ArchiveError = error_cls
    lib.exception = exc
    lib.stream_reader = stream_reader
    return {"libarchive": lib, "libarchive.exception": exc}, error_cls


class IsProgramTests(SimpleTestCase):
    def test_valid_paths(self):
        for path in ("main.py", "src/app/Main.CPP", "dir/venv.py", "a/b/c.rs", "x.mjs", "x.tsx"):
            with self.subTest(path=path):
                self.assertTrue(archive.is_program(path))

    def test_length_boundary(self):
        self.assertTrue(archive.is_program("a" * 1021 + ".py"))
        self.assertFalse(archive.is_program("a" * 1022 + ".py"))

    def test_depth_boundary(self):
        self.assertTrue(archive.is_program("/".join(["d"] * 31 + ["main.py"])))
        self.assertFalse(archive.is_program("/".join(["d"] * 32 + ["main.py"])))

    def test_backslash_and_control_chars_rejected(self):
        for path in ("dir\\main.py", "a\tb.py", "a\nb.py", "a\x00b.py", "a\x1fb.py"):
            with self.subTest(path=path):
                self.assertFalse(archive.is_program(path))

    def test_hidden_parts_rejected(self):
        for path in (".main.py", ".git/main.py", "src/.hidden/main.py"):
            with self.subTest(path=path):
                self.assertFalse(archive.is_program(path))

    def test_empty_parts_rejected(self):
        for path in ("dir//main.py", "/main.py", "main.py/"):
            with self.subTest(path=path):
                self.assertFalse(archive.is_program(path))

    def test_ignored_folders(self):
        for path in ("__pycache__/cached.py", "src/node_modules/a.js",
                     "NODE_MODULES/a.js", "venv/bin/x.py", "src/venv/x.py"):
            with self.subTest(path=path):
                self.assertFalse(archive.is_program(path))
        self.assertTrue(archive.is_program("src/venv.py"))
        self.assertTrue(archive.is_program("venv_extra/x.py"))

    def test_extensions_case_and_unknown(self):
        self.assertTrue(archive.is_program("Main.JAVA"))
        self.assertTrue(archive.is_program("prog.G131X64"))
        self.assertFalse(archive.is_program("readme.md"))
        self.assertFalse(archive.is_program("Makefile"))
        self.assertFalse(archive.is_program("script.py.bak"))


class SniffArchiveFormatTests(SimpleTestCase):
    def test_rar_signatures(self):
        self.assertEqual(archive.sniff_archive_format(b"Rar!\x1a\x07\x00rest"), "rar")
        self.assertEqual(archive.sniff_archive_format(b"Rar!\x1a\x07\x01\x00rest"), "rar5")
        self.assertEqual(archive.sniff_archive_format(b"Rar!\x1a\x07\x00"), "rar")
        self.assertEqual(archive.sniff_archive_format(b"Rar!\x1a\x07\x01\x00"), "rar5")

    def test_zip_signatures(self):
        for sig in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
            with self.subTest(sig=sig):
                self.assertEqual(archive.sniff_archive_format(sig + b"tail"), "zip")

    def test_seven_zip_signature(self):
        self.assertEqual(archive.sniff_archive_format(b"7z\xbc\xaf\x27\x1c"), "7z")
        self.assertEqual(archive.sniff_archive_format(b"7z\xbc\xaf\x27\x1ctail"), "7z")

    def test_none_for_unknown_or_truncated(self):
        for header in (b"", b"hello", b"PK\x03", b"Rar!\x1a\x07", b"7z\xbc\xaf\x27"):
            with self.subTest(header=header):
                self.assertIsNone(archive.sniff_archive_format(header))


class IsArchiveTests(SimpleTestCase):
    def test_detects_formats_from_content_and_resets_position(self):
        cases = [
            (b"Rar!\x1a\x07\x00payload", True),
            (b"Rar!\x1a\x07\x01\x00payload", True),
            (b"PK\x03\x04payload", True),
            (b"PK\x05\x06payload", True),
            (b"PK\x07\x08payload", True),
            (b"7z\xbc\xaf\x27\x1cpayload", True),
            (b"plain text payload", False),
            (b"", False),
        ]
        for data, expected in cases:
            with self.subTest(data=data):
                upload = io.BytesIO(data)
                upload.seek(min(3, len(data)))
                self.assertIs(archive.is_archive(upload), expected)
                self.assertEqual(upload.tell(), 0)

    def test_reads_only_twelve_bytes_with_seek_semantics(self):
        upload = Mock()
        upload.read.return_value = b"PK\x03\x04tail"
        self.assertTrue(archive.is_archive(upload))
        self.assertEqual(upload.read.call_args_list, [call(12)])
        self.assertEqual(upload.seek.call_args_list, [call(0), call(0)])

    def test_header_read_is_sufficient_for_rar5(self):
        upload = Mock()
        upload.read.return_value = b"Rar!\x1a\x07\x01\x00"
        self.assertTrue(archive.is_archive(upload))


class ReadArchiveDispatchTests(SimpleTestCase):
    def test_dispatches_by_format_and_passes_limits(self):
        cases = [
            ("rar4", b"Rar!\x1a\x07\x00", "read_rar"),
            ("rar5", b"Rar!\x1a\x07\x01\x00", "read_rar"),
            ("zip", b"PK\x03\x04", "read_zip"),
            ("7z", b"7z\xbc\xaf\x27\x1c", "read_7z"),
        ]
        for label, signature, reader_attr in cases:
            with self.subTest(label):
                upload = _upload(signature + b"payload", "input.bin")
                limits = _limits(max_files=7, max_total_bytes=1234, max_file_bytes=99)
                seen = []

                def fake(fileobj, **kwargs):
                    seen.append((fileobj, kwargs, fileobj.tell()))
                    yield ("main.py", b"x")

                with patch.object(archive, reader_attr, side_effect=fake) as mocked:
                    result = list(archive.read_archive(upload, **limits))
                self.assertEqual(result, [("main.py", b"x")])
                mocked.assert_called_once()
                self.assertIs(seen[0][0], upload)
                self.assertEqual(seen[0][1], limits)
                self.assertEqual(seen[0][2], 0)

    def test_invalid_archive_raises(self):
        upload = _upload(b"not an archive at all")
        with self.assertRaises(archive.InvalidCheckArchive) as cm:
            list(archive.read_archive(upload, **_limits()))
        self.assertIn("RAR, ZIP или 7z", str(cm.exception))
        self.assertEqual(upload.tell(), 0)


class ReadZipTests(SimpleTestCase):
    def test_valid_zip_returns_program_content_and_none_for_others(self):
        upload = _upload(_zip_bytes([
            ("src/main.py", b"print('hi')"),
            ("docs/readme.md", b"# readme"),
            ("big.py", b"x" * 1001),
            ("empty/", b""),
            ("__pycache__/cached.py", b"junk"),
            ("dir\\win.py", b"win"),
            ("data.bin", b"\x00\xff"),
        ]))
        result = list(archive.read_zip(upload, **_limits(max_file_bytes=1000)))
        data = {path: (None if content is None else bytes(content)) for path, content in result}
        self.assertEqual(data, {
            "src/main.py": b"print('hi')",
            "docs/readme.md": None,
            "big.py": None,
            "__pycache__/cached.py": None,
            "dir/win.py": b"win",
            "data.bin": None,
        })
        self.assertNotIn("empty/", data)

    def test_bad_zip_raises_invalid_archive(self):
        with self.assertRaises(archive.InvalidCheckArchive) as cm:
            list(archive.read_zip(io.BytesIO(b"PK\x03\x04not-a-zip"), **_limits()))
        self.assertIn("Не удалось прочитать ZIP", str(cm.exception))

    def test_os_error_opening_zip_is_wrapped(self):
        with patch("ai.services.check_ai_archive.zipfile.ZipFile", side_effect=OSError("bad")):
            with self.assertRaises(archive.InvalidCheckArchive) as cm:
                list(archive.read_zip(io.BytesIO(b"PK\x03\x04"), **_limits()))
        self.assertIn("Не удалось прочитать ZIP", str(cm.exception))

    def test_too_many_entries_rejected(self):
        infos = [_FakeZipInfo(f"d{i}/", is_dir=True) for i in range(33)]
        with _patched_zip(_FakeZipArchive(infos)):
            with self.assertRaises(archive.InvalidCheckArchive) as cm:
                list(archive.read_zip(io.BytesIO(b"PK"), **_limits(max_files=1)))
        self.assertIn("слишком много записей", str(cm.exception))

    def test_entry_count_boundary_and_dirs_only(self):
        infos = [_FakeZipInfo(f"d{i}/", is_dir=True) for i in range(32)]
        with _patched_zip(_FakeZipArchive(infos)):
            self.assertEqual(list(archive.read_zip(io.BytesIO(b"PK"), **_limits(max_files=1))), [])

    def test_encrypted_entry_rejected_but_encrypted_dir_skipped(self):
        enc = _FakeZipInfo("secret.py", file_size=1, flag_bits=0x1)
        enc_dir = _FakeZipInfo("dir/", is_dir=True, flag_bits=0x1)
        with _patched_zip(_FakeZipArchive([enc_dir, enc])):
            with self.assertRaises(archive.InvalidCheckArchive) as cm:
                list(archive.read_zip(io.BytesIO(b"PK"), **_limits()))
        self.assertIn("паролем", str(cm.exception))

    def test_symlink_entry_rejected(self):
        link = _FakeZipInfo("link.py", file_size=4, external_attr=0o120777 << 16)
        with _patched_zip(_FakeZipArchive([link], contents={"link.py": b"data"})):
            with self.assertRaises(archive.InvalidCheckArchive) as cm:
                list(archive.read_zip(io.BytesIO(b"PK"), **_limits()))
        self.assertIn("только обычные файлы и папки", str(cm.exception))

    def test_duplicate_normalized_paths_rejected(self):
        infos = [
            _FakeZipInfo("dir\\main.py", file_size=1),
            _FakeZipInfo("dir/main.py", file_size=1),
        ]
        with _patched_zip(_FakeZipArchive(infos, contents={
                "dir\\main.py": b"a", "dir/main.py": b"b"})):
            with self.assertRaises(archive.InvalidCheckArchive) as cm:
                list(archive.read_zip(io.BytesIO(b"PK"), **_limits()))
        self.assertIn("одинаковым путём", str(cm.exception))

    def test_max_files_exceeded(self):
        infos = [_FakeZipInfo(f"f{i}.py", file_size=1) for i in range(3)]
        with _patched_zip(_FakeZipArchive(infos, contents={
                info.filename: b"x" for info in infos})):
            with self.assertRaises(archive.InvalidCheckArchive) as cm:
                list(archive.read_zip(io.BytesIO(b"PK"), **_limits(max_files=2)))
        self.assertIn("до 2 файлов", str(cm.exception))

    def test_negative_and_none_sizes_rejected(self):
        for size in (-1, None):
            with self.subTest(size=size):
                info = _FakeZipInfo("main.py", file_size=size)
                with _patched_zip(_FakeZipArchive([info])):
                    with self.assertRaises(archive.InvalidCheckArchive) as cm:
                        list(archive.read_zip(io.BytesIO(b"PK"), **_limits()))
                self.assertIn("Не удалось определить размер записи в ZIP", str(cm.exception))

    def test_total_size_limit_and_inclusive_boundary(self):
        infos = [_FakeZipInfo("a.py", 6), _FakeZipInfo("b.py", 5)]
        with _patched_zip(_FakeZipArchive(infos, contents={"a.py": b"123456", "b.py": b"12345"})):
            with self.assertRaises(archive.InvalidCheckArchive) as cm:
                list(archive.read_zip(io.BytesIO(b"PK"), **_limits(max_total_bytes=10)))
        self.assertIn("Общий размер", str(cm.exception))

        infos = [_FakeZipInfo("a.py", 6), _FakeZipInfo("b.py", 4)]
        with _patched_zip(_FakeZipArchive(infos, contents={"a.py": b"123456", "b.py": b"1234"})):
            result = list(archive.read_zip(io.BytesIO(b"PK"), **_limits(max_total_bytes=10)))
        self.assertEqual([(p, bytes(c)) for p, c in result], [("a.py", b"123456"), ("b.py", b"1234")])

    def test_max_file_bytes_yields_none_without_opening(self):
        info = _FakeZipInfo("big.py", file_size=11)
        fake = _FakeZipArchive([info], contents={"big.py": b"x" * 11})
        with _patched_zip(fake):
            result = list(archive.read_zip(io.BytesIO(b"PK"), **_limits(max_file_bytes=10)))
        self.assertEqual(result, [("big.py", None)])
        self.assertEqual(fake.open_calls, [])

    def test_truncated_or_oversized_content_mismatch(self):
        for actual in (b"short", b"x" * 20):
            with self.subTest(actual_len=len(actual)):
                info = _FakeZipInfo("main.py", file_size=10)
                with _patched_zip(_FakeZipArchive([info], contents={"main.py": actual})):
                    with self.assertRaises(archive.InvalidCheckArchive) as cm:
                        list(archive.read_zip(io.BytesIO(b"PK"), **_limits()))
                self.assertIn("Размер файла не совпадает", str(cm.exception))

    def test_errors_when_reading_entry_are_wrapped(self):
        for exc in (archive.zipfile.BadZipFile("bad"), OSError("io"), RuntimeError("encrypted")):
            with self.subTest(exc=type(exc).__name__):
                info = _FakeZipInfo("main.py", file_size=1)
                with _patched_zip(_FakeZipArchive([info], open_error=exc)):
                    with self.assertRaises(archive.InvalidCheckArchive) as cm:
                        list(archive.read_zip(io.BytesIO(b"PK"), **_limits()))
                self.assertIn("Не удалось прочитать ZIP", str(cm.exception))


class EntryPathTests(SimpleTestCase):
    def test_normalizes_backslashes(self):
        self.assertEqual(archive._entry_path("src\\dir\\main.py"), "src/dir/main.py")
        self.assertEqual(archive._entry_path("src/main.py"), "src/main.py")
        self.assertEqual(archive._entry_path("программа.py"), "программа.py")

    def test_rejects_non_string(self):
        for value in (None, 123, b"main.py"):
            with self.subTest(value=value):
                with self.assertRaises(archive.InvalidCheckArchive):
                    archive._entry_path(value)

    def test_rejects_length_and_depth(self):
        with self.assertRaises(archive.InvalidCheckArchive):
            archive._entry_path("a" * 1025)
        self.assertEqual(archive._entry_path("a" * 1024), "a" * 1024)
        with self.assertRaises(archive.InvalidCheckArchive):
            archive._entry_path("/".join(["d"] * 33))

    def test_rejects_colon_control_and_bad_parts(self):
        for path in ("C:/main.py", "a:b.py", "a\x01.py", "", "/a", "a/", "a//b",
                     ".", "..", "a/./b", "a/../b"):
            with self.subTest(path=path):
                with self.assertRaises(archive.InvalidCheckArchive):
                    archive._entry_path(path)

    def test_surrogate_raises_unicode_encode_error(self):
        with self.assertRaises(UnicodeEncodeError):
            archive._entry_path("\ud800.py")


RAR4_HEADER = b"Rar!\x1a\x07\x00" + b"\x00" * 5
RAR5_HEADER = b"Rar!\x1a\x07\x01\x00" + b"\x00" * 4
SEVEN_ZIP_HEADER = b"7z\xbc\xaf\x27\x1c" + b"\x00" * 6


class _LibArchiveReaderTestsMixin:
    READER = None
    UPLOAD_HEADER = b""
    FORMAT_NAME = None
    SIZE_ERROR = None
    MISMATCH_ERROR = None
    ARCHIVE_ERROR_MESSAGE = None

    def make_upload(self, data=None):
        return _upload(self.UPLOAD_HEADER if data is None else data, "archive.bin")

    def read(self, upload, entries, *, calls=None, error_cls=None, **overrides):
        mods, _ = _libarchive_modules(entries, calls=calls, error_cls=error_cls)
        with patch.dict(sys.modules, mods):
            return list(self.READER(upload, **_limits(**overrides)))

    def test_missing_dependency_raises_unavailable(self):
        with patch.dict(sys.modules, {"libarchive": None, "libarchive.exception": None}):
            with self.assertRaises(archive.ArchiveReaderUnavailable):
                list(self.READER(self.make_upload(), **_limits()))

    def test_reads_entries_and_applies_limits(self):
        calls = []
        entries = [
            _FakeEntry("folder/", isdir=True, isreg=False, size=0),
            _FakeEntry("src/main.py", b"print(1)"),
            _FakeEntry("readme.txt", b"x", blocks_error=AssertionError("must not read")),
            _FakeEntry("big.py", b"x" * 11, size=11, blocks_error=AssertionError("must not read")),
            _FakeEntry("multi.py", blocks=[b"ab", b"cd"], size=4),
            _FakeEntry("empty.py", b""),
        ]
        result = self.read(self.make_upload(), entries, calls=calls,
                           max_file_bytes=10, max_total_bytes=1000)
        self.assertEqual(len(result), 5)
        data = {path: (None if content is None else bytes(content)) for path, content in result}
        self.assertEqual(data, {
            "src/main.py": b"print(1)",
            "readme.txt": None,
            "big.py": None,
            "multi.py": b"abcd",
            "empty.py": b"",
        })
        self.assertEqual(len(calls), 1)
        fileobj, kwargs, position = calls[0]
        self.assertIsInstance(fileobj, io.BytesIO)
        self.assertEqual(kwargs, {"format_name": self.FORMAT_NAME, "filter_name": "none"})
        self.assertEqual(position, 0)

    def test_directories_only_yield_nothing(self):
        upload = self.make_upload()
        result = self.read(upload, [_FakeEntry("a/", isdir=True, isreg=False, size=0)])
        self.assertEqual(result, [])

    def test_too_many_entries_rejected(self):
        entries = [_FakeEntry(f"d{i}/", isdir=True, isreg=False, size=0) for i in range(33)]
        with self.assertRaises(archive.InvalidCheckArchive) as cm:
            self.read(self.make_upload(), entries, max_files=1)
        self.assertIn("слишком много записей", str(cm.exception))

    def test_non_regular_and_symlink_rejected(self):
        for kwargs in ({"isreg": False}, {"islnk": True}):
            with self.subTest(kwargs=kwargs):
                entry = _FakeEntry("main.py", b"x", size=1, **kwargs)
                with self.assertRaises(archive.InvalidCheckArchive) as cm:
                    self.read(self.make_upload(), [entry])
                self.assertIn("только обычные файлы и папки", str(cm.exception))

    def test_duplicate_normalized_paths_rejected(self):
        entries = [
            _FakeEntry("dir\\main.py", b"a", size=1),
            _FakeEntry("dir/main.py", b"b", size=1),
        ]
        with self.assertRaises(archive.InvalidCheckArchive) as cm:
            self.read(self.make_upload(), entries)
        self.assertIn("одинаковым путём", str(cm.exception))

    def test_max_files_exceeded(self):
        entries = [_FakeEntry(f"f{i}.py", b"x", size=1) for i in range(3)]
        with self.assertRaises(archive.InvalidCheckArchive) as cm:
            self.read(self.make_upload(), entries, max_files=2)
        self.assertIn("до 2 файлов", str(cm.exception))

    def test_none_and_negative_sizes_rejected(self):
        for size in (None, -1):
            with self.subTest(size=size):
                with self.assertRaises(archive.InvalidCheckArchive) as cm:
                    self.read(self.make_upload(), [_FakeEntry("main.py", b"x", size=size)])
                self.assertEqual(str(cm.exception), self.SIZE_ERROR)

    def test_total_size_limit_and_inclusive_boundary(self):
        entries = [
            _FakeEntry("a.py", b"123456", size=6),
            _FakeEntry("b.py", b"12345", size=5),
        ]
        with self.assertRaises(archive.InvalidCheckArchive) as cm:
            self.read(self.make_upload(), entries, max_total_bytes=10)
        self.assertIn("Общий размер", str(cm.exception))

        entries = [
            _FakeEntry("a.py", b"123456", size=6),
            _FakeEntry("b.py", b"1234", size=4),
        ]
        result = self.read(self.make_upload(), entries, max_total_bytes=10)
        self.assertEqual([(p, bytes(c)) for p, c in result],
                         [("a.py", b"123456"), ("b.py", b"1234")])

    def test_content_size_mismatch_rejected(self):
        cases = [
            {"size": 4, "blocks": [b"abcde"]},
            {"size": 4, "blocks": [b"ab"]},
            {"size": 4, "blocks": [b"ab", b"cde"]},
        ]
        for case in cases:
            with self.subTest(blocks=case["blocks"]):
                entry = _FakeEntry("main.py", size=case["size"], blocks=case["blocks"])
                with self.assertRaises(archive.InvalidCheckArchive) as cm:
                    self.read(self.make_upload(), [entry])
                self.assertEqual(str(cm.exception), self.MISMATCH_ERROR)

    def test_archive_error_during_iteration_is_mapped(self):
        _, error_cls = _libarchive_modules(None)

        def entries():
            yield _FakeEntry("main.py", b"x")
            raise error_cls("Encrypted")

        with self.assertRaises(archive.InvalidCheckArchive) as cm:
            self.read(self.make_upload(), entries, error_cls=error_cls)
        self.assertEqual(str(cm.exception), self.ARCHIVE_ERROR_MESSAGE)

    def test_archive_error_in_blocks_is_mapped(self):
        _, error_cls = _libarchive_modules(None)
        entry = _FakeEntry("main.py", b"x", size=1, blocks_error=error_cls("corrupt"))
        with self.assertRaises(archive.InvalidCheckArchive) as cm:
            self.read(self.make_upload(), [entry], error_cls=error_cls)
        self.assertEqual(str(cm.exception), self.ARCHIVE_ERROR_MESSAGE)

    def test_unicode_path_error_is_mapped(self):
        with self.assertRaises(archive.InvalidCheckArchive) as cm:
            self.read(self.make_upload(), [_FakeEntry("\ud800.py", b"x", size=1)])
        self.assertEqual(str(cm.exception), self.ARCHIVE_ERROR_MESSAGE)


class Read7zTests(_LibArchiveReaderTestsMixin, SimpleTestCase):
    READER = staticmethod(archive.read_7z)
    UPLOAD_HEADER = SEVEN_ZIP_HEADER
    FORMAT_NAME = "7zip"
    SIZE_ERROR = "Не удалось определить размер записи в 7z."
    MISMATCH_ERROR = "Размер файла не совпадает с заголовком 7z."
    ARCHIVE_ERROR_MESSAGE = "Не удалось прочитать 7z. Проверьте, что архив целый и без пароля."

    def test_missing_dependency_os_error_raises_unavailable(self):
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "libarchive" or name.startswith("libarchive."):
                raise OSError("broken libarchive")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            with self.assertRaises(archive.ArchiveReaderUnavailable):
                list(archive.read_7z(self.make_upload(), **_limits()))

    def test_seeks_upload_before_stream_reader(self):
        upload = self.make_upload()
        upload.seek(4)
        calls = []
        self.read(upload, [_FakeEntry("main.py", b"x")], calls=calls)
        self.assertEqual(calls[0][2], 0)

    def test_os_error_during_iteration_is_mapped(self):
        def entries():
            yield _FakeEntry("main.py", b"x")
            raise OSError("io failure")

        with self.assertRaises(archive.InvalidCheckArchive) as cm:
            self.read(self.make_upload(), entries)
        self.assertEqual(str(cm.exception), self.ARCHIVE_ERROR_MESSAGE)


class _RarSharedTests(_LibArchiveReaderTestsMixin):
    SIZE_ERROR = "Не удалось определить размер записи в RAR."
    MISMATCH_ERROR = "Размер файла не совпадает с заголовком RAR."
    ARCHIVE_ERROR_MESSAGE = "Не удалось прочитать RAR. Проверьте, что архив целый и без пароля."

    def test_invalid_rar_header_rejected(self):
        for data in (b"", b"hello", _zip_bytes([("a.py", b"x")]), b"Rar!\x1a\x07"):
            with self.subTest(data=data[:8]):
                with self.assertRaises(archive.InvalidCheckArchive) as cm:
                    list(archive.read_rar(io.BytesIO(data), **_limits()))
                self.assertEqual(str(cm.exception), "Передайте архив RAR.")

    def test_missing_dependency_os_error_raises_unavailable(self):
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "libarchive" or name.startswith("libarchive."):
                raise OSError("broken libarchive")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            with self.assertRaises(archive.ArchiveReaderUnavailable):
                list(archive.read_rar(self.make_upload(), **_limits()))


class ReadRar4Tests(_RarSharedTests, SimpleTestCase):
    READER = staticmethod(archive.read_rar)
    UPLOAD_HEADER = RAR4_HEADER
    FORMAT_NAME = "rar"

    def test_solid_flag_dispatches_to_solid_reader(self):
        upload = _upload(b"Rar!\x1a\x07\x00\x00\x00\x73\x08\x00", "solid.rar")
        seen = []

        def fake_solid(fileobj, **kwargs):
            seen.append((fileobj, kwargs))
            yield ("main.py", b"x")

        with patch.object(archive, "_read_solid_rar", side_effect=fake_solid):
            result = list(archive.read_rar(upload, **_limits()))
        self.assertEqual(result, [("main.py", b"x")])
        self.assertIs(seen[0][0], upload)
        self.assertEqual(seen[0][1], _limits())

    def test_non_solid_headers_use_libarchive(self):
        for header_type, flags in ((0x73, 0x0000), (0x73, 0x0004), (0x74, 0x0008)):
            with self.subTest(header_type=header_type, flags=flags):
                header = (b"Rar!\x1a\x07\x00" + b"\x00\x00" + bytes([header_type])
                          + flags.to_bytes(2, "little"))
                upload = _upload(header, "plain.rar")
                mods, _ = _libarchive_modules([])
                with patch.object(archive, "_read_solid_rar",
                                  side_effect=AssertionError("must not use solid reader")):
                    with patch.dict(sys.modules, mods):
                        self.assertEqual(list(archive.read_rar(upload, **_limits())), [])


class ReadRar5Tests(_RarSharedTests, SimpleTestCase):
    READER = staticmethod(archive.read_rar)
    UPLOAD_HEADER = RAR5_HEADER
    FORMAT_NAME = "rar5"

    def test_rar5_never_dispatches_to_solid_reader(self):
        upload = _upload(b"Rar!\x1a\x07\x01\x00" + b"\x00\x73\x08\x00", "solid5.rar")
        mods, _ = _libarchive_modules([])
        with patch.object(archive, "_read_solid_rar",
                          side_effect=AssertionError("must not use solid reader")):
            with patch.dict(sys.modules, mods):
                self.assertEqual(list(archive.read_rar(upload, **_limits())), [])


class _FakeRarInfo:
    def __init__(self, filename, content=b"", *, file_size=_UNSET, is_dir=False, is_file=True):
        self.filename = filename
        if file_size is _UNSET:
            file_size = len(content)
        self.file_size = file_size
        self._is_dir = is_dir
        self._is_file = is_file

    def is_dir(self):
        return self._is_dir

    def is_file(self):
        return self._is_file


@contextmanager
def _patched_rarfile(infos, *, needs_password=False, error_cls=None, init_error=None,
                     saved=None, calls=None):
    if error_cls is None:
        error_cls = type("RarError", (Exception,), {})

    class FakeRarFile:
        def __init__(self, source, errors=None):
            self.source = source
            self.errors = errors
            if calls is not None:
                calls.append((source, errors))
            if saved is not None:
                saved.append(Path(source).read_bytes())
            if init_error is not None:
                raise init_error

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def needs_password(self):
            return needs_password

        def infolist(self):
            return list(infos)

    module = types.ModuleType("rarfile")
    module.RarFile = FakeRarFile
    module.Error = error_cls
    with patch.dict(sys.modules, {"rarfile": module}):
        yield error_cls


def _solid_unar(files_by_index, *, returncode=0, check=None):
    def run(cmd, **kwargs):
        if check is not None:
            check(cmd, kwargs)
        if returncode:
            return types.SimpleNamespace(returncode=returncode, stdout=b"", stderr=b"")
        output = Path(cmd[cmd.index("-o") + 1])
        start = cmd.index("-i") + 2
        for index in cmd[start:]:
            rel_path, content = files_by_index[index]
            target = output.joinpath(*rel_path.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        return types.SimpleNamespace(returncode=returncode, stdout=b"", stderr=b"")
    return run


class ReadSolidRarTests(SimpleTestCase):
    SOLID_HEADER = b"Rar!\x1a\x07\x00\x00\x00\x73\x08\x00"
    ERROR_MESSAGE = "Не удалось прочитать RAR. Проверьте, что архив целый и без пароля."

    def make_upload(self, position=0):
        upload = _upload(self.SOLID_HEADER + b"payload", "input.rar")
        if position:
            upload.seek(position)
        return upload

    def test_missing_rarfile_dependency_raises_unavailable(self):
        with patch.dict(sys.modules, {"rarfile": None}):
            with self.assertRaises(archive.ArchiveReaderUnavailable) as cm:
                list(archive._read_solid_rar(self.make_upload(), **_limits()))
        self.assertIn("плотного RAR", str(cm.exception))

    def test_success_extracts_only_selected_and_normalizes_paths(self):
        infos = [
            _FakeRarInfo("folder/", is_dir=True, is_file=False),
            _FakeRarInfo("main.py", b"print(1)"),
            _FakeRarInfo("readme.txt", b"hi"),
            _FakeRarInfo("big.py", b"x" * 11, file_size=11),
            _FakeRarInfo("dir\\win.py", b"win"),
        ]
        saved = []
        rar_calls = []
        upload = self.make_upload(position=4)
        expected_source = upload.read()

        checked = {}

        def check(cmd, kwargs):
            output = Path(cmd[cmd.index("-o") + 1])
            source = Path(cmd[cmd.index("-i") + 1])
            checked["source_bytes"] = source.read_bytes()
            checked["output"] = output
            checked["source"] = source

        unar = _solid_unar({"1": ("main.py", b"print(1)"), "4": ("dir/win.py", b"win")},
                           check=check)
        with _patched_rarfile(infos, saved=saved, calls=rar_calls):
            with patch.object(archive.subprocess, "run", side_effect=unar) as run_mock:
                result = list(archive._read_solid_rar(
                    upload, **_limits(max_file_bytes=10, max_total_bytes=1000)))
        self.assertEqual(result, [
            ("main.py", b"print(1)"),
            ("readme.txt", None),
            ("big.py", None),
            ("dir/win.py", b"win"),
        ])
        self.assertEqual(saved, [self.SOLID_HEADER + b"payload"])
        self.assertEqual(checked["source_bytes"], self.SOLID_HEADER + b"payload")
        self.assertEqual(rar_calls[0][1], "strict")
        run_mock.assert_called_once()
        cmd = run_mock.call_args.args[0]
        kwargs = run_mock.call_args.kwargs
        self.assertEqual(cmd[:7], ["unar", "-q", "-D", "-nr", "-k", "skip", "-o"])
        self.assertEqual(Path(cmd[7]), checked["output"])
        self.assertEqual(cmd[8], "-i")
        self.assertEqual(cmd[9], str(checked["source"]))
        self.assertEqual(cmd[10:], ["1", "4"])
        self.assertEqual(kwargs, {"capture_output": True, "timeout": 120, "check": False})

    def test_no_selected_entries_skips_unar(self):
        infos = [
            _FakeRarInfo("readme.txt", b"hi"),
            _FakeRarInfo("big.py", b"x" * 11, file_size=11),
        ]
        with _patched_rarfile(infos):
            with patch.object(archive.subprocess, "run",
                              side_effect=AssertionError("unar must not run")):
                result = list(archive._read_solid_rar(
                    self.make_upload(), **_limits(max_file_bytes=10)))
        self.assertEqual(result, [("readme.txt", None), ("big.py", None)])

    def test_needs_password_rejected(self):
        with _patched_rarfile([_FakeRarInfo("main.py", b"x")], needs_password=True):
            with patch.object(archive.subprocess, "run",
                              side_effect=AssertionError("unar must not run")):
                with self.assertRaises(archive.InvalidCheckArchive) as cm:
                    list(archive._read_solid_rar(self.make_upload(), **_limits()))
        self.assertEqual(str(cm.exception), "RAR с паролем не поддерживается.")

    def test_non_regular_entry_rejected(self):
        with _patched_rarfile([_FakeRarInfo("link.py", b"x", is_file=False)]):
            with self.assertRaises(archive.InvalidCheckArchive) as cm:
                list(archive._read_solid_rar(self.make_upload(), **_limits()))
        self.assertIn("только обычные файлы и папки", str(cm.exception))

    def test_duplicate_normalized_paths_rejected(self):
        infos = [_FakeRarInfo("dir\\main.py", b"a"), _FakeRarInfo("dir/main.py", b"b")]
        with _patched_rarfile(infos):
            with self.assertRaises(archive.InvalidCheckArchive) as cm:
                list(archive._read_solid_rar(self.make_upload(), **_limits()))
        self.assertIn("одинаковым путём", str(cm.exception))

    def test_too_many_entries_rejected(self):
        infos = [_FakeRarInfo(f"d{i}/", is_dir=True, is_file=False) for i in range(33)]
        with _patched_rarfile(infos):
            with self.assertRaises(archive.InvalidCheckArchive) as cm:
                list(archive._read_solid_rar(self.make_upload(), **_limits(max_files=1)))
        self.assertIn("слишком много записей", str(cm.exception))

    def test_max_files_exceeded(self):
        infos = [_FakeRarInfo("a.py", b"a"), _FakeRarInfo("b.py", b"b")]
        with _patched_rarfile(infos):
            with self.assertRaises(archive.InvalidCheckArchive) as cm:
                list(archive._read_solid_rar(self.make_upload(), **_limits(max_files=1)))
        self.assertIn("до 1 файлов", str(cm.exception))

    def test_none_and_negative_sizes_rejected(self):
        for size in (None, -1):
            with self.subTest(size=size):
                with _patched_rarfile([_FakeRarInfo("main.py", file_size=size)]):
                    with self.assertRaises(archive.InvalidCheckArchive) as cm:
                        list(archive._read_solid_rar(self.make_upload(), **_limits()))
                self.assertIn("Не удалось определить размер записи в RAR", str(cm.exception))

    def test_total_size_limit_and_inclusive_boundary(self):
        infos = [_FakeRarInfo("a.py", b"123456"), _FakeRarInfo("b.py", b"12345")]
        with _patched_rarfile(infos):
            with self.assertRaises(archive.InvalidCheckArchive) as cm:
                list(archive._read_solid_rar(
                    self.make_upload(), **_limits(max_total_bytes=10)))
        self.assertIn("Общий размер", str(cm.exception))

        infos = [_FakeRarInfo("a.py", b"123456"), _FakeRarInfo("b.py", b"1234")]
        with _patched_rarfile(infos):
            with patch.object(archive.subprocess, "run",
                              side_effect=AssertionError("unar must not run")):
                result = list(archive._read_solid_rar(
                    self.make_upload(),
                    **_limits(max_total_bytes=10, is_program=lambda path: False)))
        self.assertEqual(result, [("a.py", None), ("b.py", None)])

    def test_unar_missing_raises_unavailable(self):
        with _patched_rarfile([_FakeRarInfo("main.py", b"x")]):
            with patch.object(archive.subprocess, "run", side_effect=FileNotFoundError("unar")):
                with self.assertRaises(archive.ArchiveReaderUnavailable):
                    list(archive._read_solid_rar(self.make_upload(), **_limits()))

    def test_unar_timeout_rejected(self):
        with _patched_rarfile([_FakeRarInfo("main.py", b"x")]):
            with patch.object(archive.subprocess, "run",
                              side_effect=archive.subprocess.TimeoutExpired("unar", 120)):
                with self.assertRaises(archive.InvalidCheckArchive) as cm:
                    list(archive._read_solid_rar(self.make_upload(), **_limits()))
        self.assertEqual(str(cm.exception), "Превышено время распаковки RAR.")

    def test_unar_nonzero_returncode_rejected(self):
        with _patched_rarfile([_FakeRarInfo("main.py", b"x")]):
            with patch.object(archive.subprocess, "run",
                              side_effect=_solid_unar({}, returncode=1)):
                with self.assertRaises(archive.InvalidCheckArchive) as cm:
                    list(archive._read_solid_rar(self.make_upload(), **_limits()))
        self.assertIn("Не удалось распаковать RAR", str(cm.exception))

    def test_extracted_missing_file_rejected(self):
        with _patched_rarfile([_FakeRarInfo("main.py", b"abc")]):
            with patch.object(archive.subprocess, "run",
                              side_effect=lambda cmd, **kw: types.SimpleNamespace(returncode=0)):
                with self.assertRaises(archive.InvalidCheckArchive) as cm:
                    list(archive._read_solid_rar(self.make_upload(), **_limits()))
        self.assertEqual(str(cm.exception), "Содержимое RAR не совпадает с его заголовком.")

    def test_extracted_size_mismatch_rejected(self):
        for actual in (b"ab", b"abcd"):
            with self.subTest(actual_len=len(actual)):
                with _patched_rarfile([_FakeRarInfo("main.py", b"abc")]):
                    with patch.object(archive.subprocess, "run",
                                      side_effect=_solid_unar({"0": ("main.py", actual)})):
                        with self.assertRaises(archive.InvalidCheckArchive) as cm:
                            list(archive._read_solid_rar(self.make_upload(), **_limits()))
                self.assertEqual(str(cm.exception), "Содержимое RAR не совпадает с его заголовком.")

    def test_extracted_symlink_rejected(self):
        def run(cmd, **kwargs):
            output = Path(cmd[cmd.index("-o") + 1])
            target = output.parent / "target.py"
            target.write_bytes(b"abc")
            (output / "main.py").symlink_to(target)
            return types.SimpleNamespace(returncode=0)

        with _patched_rarfile([_FakeRarInfo("main.py", b"abc")]):
            with patch.object(archive.subprocess, "run", side_effect=run):
                with self.assertRaises(archive.InvalidCheckArchive) as cm:
                    list(archive._read_solid_rar(self.make_upload(), **_limits()))
        self.assertEqual(str(cm.exception), "Содержимое RAR не совпадает с его заголовком.")

    def test_extracted_path_outside_output_rejected(self):
        def run(cmd, **kwargs):
            output = Path(cmd[cmd.index("-o") + 1])
            outside = output.parent / "outside"
            outside.mkdir()
            (outside / "main.py").write_bytes(b"abc")
            (output / "sub").symlink_to(outside, target_is_directory=True)
            return types.SimpleNamespace(returncode=0)

        with _patched_rarfile([_FakeRarInfo("sub/main.py", b"abc")]):
            with patch.object(archive.subprocess, "run", side_effect=run):
                with self.assertRaises(archive.InvalidCheckArchive) as cm:
                    list(archive._read_solid_rar(self.make_upload(), **_limits()))
        self.assertEqual(str(cm.exception), "Содержимое RAR не совпадает с его заголовком.")

    def test_rarfile_errors_wrapped(self):
        error_cls = type("RarError", (Exception,), {})
        for exc in (error_cls("corrupt"), OSError("io")):
            with self.subTest(exc=type(exc).__name__):
                with _patched_rarfile([_FakeRarInfo("main.py", b"x")],
                                      error_cls=error_cls, init_error=exc):
                    with self.assertRaises(archive.InvalidCheckArchive) as cm:
                        list(archive._read_solid_rar(self.make_upload(), **_limits()))
                self.assertEqual(str(cm.exception), self.ERROR_MESSAGE)

    def test_unicode_path_error_wrapped(self):
        with _patched_rarfile([_FakeRarInfo("\ud800.py", b"x")]):
            with self.assertRaises(archive.InvalidCheckArchive) as cm:
                list(archive._read_solid_rar(self.make_upload(), **_limits()))
        self.assertEqual(str(cm.exception), self.ERROR_MESSAGE)

    def test_tempdir_cleaned_up_on_success_and_error(self):
        created = []
        real_td = tempfile.TemporaryDirectory

        def tracking(*args, **kwargs):
            td = real_td(*args, **kwargs)
            created.append((td.name, kwargs))
            return td

        with patch.object(archive, "TemporaryDirectory", side_effect=tracking):
            with _patched_rarfile([_FakeRarInfo("readme.txt", b"x")]):
                with patch.object(archive.subprocess, "run") as run_mock:
                    result = list(archive._read_solid_rar(self.make_upload(), **_limits()))
            self.assertEqual(result, [("readme.txt", None)])
            run_mock.assert_not_called()
            self.assertFalse(Path(created[-1][0]).exists())
            self.assertEqual(created[-1][1], {"prefix": "check-ai-rar-"})

            with _patched_rarfile([_FakeRarInfo("main.py", b"x")], needs_password=True):
                with self.assertRaises(archive.InvalidCheckArchive):
                    list(archive._read_solid_rar(self.make_upload(), **_limits()))
            self.assertFalse(Path(created[-1][0]).exists())
