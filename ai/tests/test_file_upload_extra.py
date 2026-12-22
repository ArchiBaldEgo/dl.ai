"""Дополнительные тесты ai/services/file_upload.py: ветки валидации,
извлечения, хелперов и токенов картинок."""

import random
import sys
import types
import zipfile
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings

from ai.core.constants import AI_CACHE_KEY_PREFIX
from ai.services import file_upload
from ai.services.file_upload import (
    FileValidationError,
    _clamp_text,
    _decode_text,
    _open_zip,
    _read_limited,
    _reject_active_content,
    _validate_image,
    _validate_pdf,
    attachment_owner,
    attachment_payload,
    build_file_block,
    file_supports_vision,
    max_size_mb,
    sanitize_filename,
    sanitize_text,
    store_image_token,
    take_image_token,
    validate_file_upload,
)

from .helpers import _PNG_BYTES, _WEBP_BYTES, _docx_zip, _xlsx_bytes


def _upload(name, data):
    return SimpleUploadedFile(name, data, content_type="application/octet-stream")


def _random_text(length):
    """Плохо сжимаемый текст: не должен попадать под zip-ratio гейт."""
    rng = random.Random(12345)
    return "".join(rng.choices("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", k=length))


class _FakePage:
    def __init__(self, text=None, extract_exc=None, annots=None, get_exc=None):
        self._text = text
        self._extract_exc = extract_exc
        self._annots = annots
        self._get_exc = get_exc

    def get(self, key):
        if key == "/Annots":
            if self._get_exc is not None:
                raise self._get_exc
            return self._annots
        return None

    def extract_text(self):
        if self._extract_exc is not None:
            raise self._extract_exc
        return self._text


class _FakeReader:
    def __init__(
        self,
        pages=None,
        root=None,
        encrypted=False,
        pages_total=None,
        num_pages_exc=None,
        trailer=None,
    ):
        self.pages = list(pages or [])
        self.trailer = trailer if trailer is not None else {"/Root": root}
        self.is_encrypted = encrypted
        self._pages_total = pages_total
        self._num_pages_exc = num_pages_exc

    def get_num_pages(self):
        if self._num_pages_exc is not None:
            raise self._num_pages_exc
        if self._pages_total is not None:
            return self._pages_total
        return len(self.pages)


class FileUploadHelperTests(SimpleTestCase):
    def test_max_size_mb_invalid_settings_fall_back(self):
        with override_settings(AI_FILE_MAX_SIZE_MB="lots", AI_PDF_MAX_SIZE_MB="bad"):
            self.assertEqual(max_size_mb(), 10)
        with override_settings(AI_FILE_MAX_SIZE_MB=None, AI_PDF_MAX_SIZE_MB="bad"):
            self.assertEqual(max_size_mb(), 10)
        with override_settings(AI_FILE_MAX_SIZE_MB="3", AI_PDF_MAX_SIZE_MB=0):
            self.assertEqual(max_size_mb(), 3)
        with override_settings(AI_FILE_MAX_SIZE_MB="2.5", AI_PDF_MAX_SIZE_MB="4"):
            self.assertEqual(max_size_mb(), 4)

    def test_sanitize_filename_edge_cases(self):
        self.assertEqual(sanitize_filename(None), "file")
        self.assertEqual(sanitize_filename(""), "file")
        self.assertEqual(sanitize_filename("   "), "file")
        self.assertEqual(sanitize_filename("", default="other"), "other")
        self.assertEqual(sanitize_filename(r"C:\dir\sub\file.txt"), "file.txt")
        self.assertEqual(sanitize_filename("a\x01b\x7fc.txt"), "abc.txt")
        long_name = "x" * 200
        self.assertEqual(len(sanitize_filename(long_name)), 120)

    def test_sanitize_text_none_and_carriage_returns(self):
        self.assertEqual(sanitize_text(None), "")
        self.assertEqual(sanitize_text("A\rB\r\nC"), "A\nB\nC")
        self.assertEqual(sanitize_text("A\x01\x0b\t \nB"), "A\nB")
        self.assertEqual(sanitize_text("A\n\n\n\nB"), "A\n\nB")

    def test_clamp_text_uses_rstrip(self):
        clipped, truncated = _clamp_text("a" * 59999 + " " * 100)
        self.assertTrue(truncated)
        self.assertEqual(len(clipped), 59999)
        self.assertFalse(clipped.endswith(" "))
        same, not_truncated = _clamp_text("short")
        self.assertEqual(same, "short")
        self.assertFalse(not_truncated)

    def test_read_limited_none_and_missing_name(self):
        with self.assertRaises(FileValidationError) as ctx:
            _read_limited(None)
        self.assertEqual(ctx.exception.code, "file_unsupported_type")

        upload = SimpleNamespace(size=2, read=lambda limit: b"hi")
        self.assertEqual(_read_limited(upload), ("file", b"hi"))

    def test_read_limited_invalid_size_and_lying_size(self):
        for bad_size in ("oops", object(), None):
            with self.subTest(size=bad_size):
                upload = SimpleNamespace(
                    name="a.txt", size=bad_size, read=lambda limit: b"ok",
                )
                self.assertEqual(_read_limited(upload), ("a.txt", b"ok"))

        oversized = SimpleNamespace(
            name="a.txt", size=20 * 1024 * 1024, read=lambda limit: b"ok",
        )
        with self.assertRaises(FileValidationError) as ctx:
            _read_limited(oversized)
        self.assertEqual(ctx.exception.code, "file_too_large")

        read_args = []

        def _read(limit):
            read_args.append(limit)
            return b"a" * (1024 * 1024 + 1)

        lying = SimpleNamespace(name="a.txt", size=0, read=_read)
        with override_settings(AI_FILE_MAX_SIZE_MB=1):
            with self.assertRaises(FileValidationError) as ctx:
                _read_limited(lying)
        self.assertEqual(ctx.exception.code, "file_too_large")
        self.assertEqual(read_args, [1024 * 1024 + 1])

    def test_read_limited_empty_and_none_data(self):
        for data in (b"", None):
            with self.subTest(data=data):
                upload = SimpleNamespace(name="a.txt", size=0, read=lambda limit, d=data: d)
                with self.assertRaises(FileValidationError) as ctx:
                    _read_limited(upload)
                self.assertEqual(ctx.exception.code, "file_bad")

    def test_decode_text_undecodable_and_control_ratio(self):
        # 0x98 не определён в cp1251 — ни одна из кодировок не срабатывает.
        with self.assertRaises(FileValidationError) as ctx:
            _decode_text(b"\x98\x98")
        self.assertEqual(ctx.exception.code, "file_binary")

        # Управляющих символов >2% — бинарный файл.
        with self.assertRaises(FileValidationError) as ctx:
            _decode_text(b"\x01" * 10 + b"a" * 100)
        self.assertEqual(ctx.exception.code, "file_binary")

        # Малая доля управляющих (<2%) допустима и чистится sanitize_text.
        self.assertEqual(_decode_text(b"\x01" + b"a" * 1000)[0], "\x01")
        self.assertEqual(
            validate_file_upload(_upload("ok.txt", b"\x01" + b"a" * 1000))["text"],
            "a" * 1000,
        )

    def test_validate_file_upload_none_uppercase_and_no_extension(self):
        with self.assertRaises(FileValidationError) as ctx:
            validate_file_upload(None)
        self.assertEqual(ctx.exception.code, "file_unsupported_type")

        no_ext = SimpleNamespace(name="README", size=2, read=lambda limit: b"hi")
        with self.assertRaises(FileValidationError) as ctx:
            validate_file_upload(no_ext)
        self.assertEqual(ctx.exception.code, "file_unsupported_type")

        info = validate_file_upload(_upload("NOTE.TXT", b"hello"))
        self.assertEqual(info["kind"], "text")
        self.assertEqual(info["text"], "hello")


class FileUploadPdfTests(SimpleTestCase):
    _MIN_PDF = b"%PDF-1.4\n%%EOF"

    def _call_pdf(self, data, reader=None, reader_exc=None):
        fake_module = types.ModuleType("pypdf")
        if reader_exc is not None:
            fake_module.PdfReader = MagicMock(side_effect=reader_exc)
        else:
            fake_module.PdfReader = MagicMock(return_value=reader)
        with patch.dict(sys.modules, {"pypdf": fake_module}):
            return _validate_pdf("doc.pdf", data)

    def _assert_pdf_error(self, data, code, reader=None, reader_exc=None):
        with self.assertRaises(FileValidationError) as ctx:
            self._call_pdf(data, reader=reader, reader_exc=reader_exc)
        self.assertEqual(ctx.exception.code, code)

    def test_pdf_requires_magic_and_eof(self):
        self._assert_pdf_error(b"<html>not pdf</html>", "file_bad")
        self._assert_pdf_error(b"%PDF-1.4\nno end marker", "file_bad")
        # %%EOF должен быть в последнем килобайте.
        self._assert_pdf_error(b"%PDF-1.4\n%%EOF" + b" " * 3000, "file_bad")

    def test_pdf_reader_errors(self):
        self._assert_pdf_error(self._MIN_PDF, "file_bad", reader_exc=RuntimeError("broken"))
        self._assert_pdf_error(
            self._MIN_PDF, "file_bad",
            reader=_FakeReader(num_pages_exc=ValueError("bad pages")),
        )
        self._assert_pdf_error(
            self._MIN_PDF, "file_bad",
            reader=_FakeReader(pages=[], pages_total=0),
        )
        self._assert_pdf_error(
            self._MIN_PDF, "file_encrypted",
            reader=_FakeReader(pages=[], encrypted=True),
        )

    def test_pdf_no_text_and_extraction_error(self):
        self._assert_pdf_error(
            self._MIN_PDF, "file_no_text",
            reader=_FakeReader(pages=[_FakePage(text=None), _FakePage(text="")]),
        )
        self._assert_pdf_error(
            self._MIN_PDF, "file_bad",
            reader=_FakeReader(pages=[
                _FakePage(text="ok"),
                _FakePage(extract_exc=RuntimeError("cannot extract")),
            ]),
        )

    def test_pdf_extraction_success_and_page_cap(self):
        pages = [_FakePage(text=f"Page {index}") for index in range(55)]
        info = self._call_pdf(self._MIN_PDF, reader=_FakeReader(pages=pages, pages_total=55))
        self.assertEqual(info["pages"], 55)
        self.assertFalse(info["truncated"])
        self.assertIn("Page 0", info["text"])
        self.assertIn("Page 49", info["text"])
        # Страницы после 50-й в модель не идут.
        self.assertNotIn("Page 50", info["text"])

    def test_pdf_text_is_clamped(self):
        info = self._call_pdf(
            self._MIN_PDF,
            reader=_FakeReader(pages=[_FakePage(text="a" * 60001)], pages_total=1),
        )
        self.assertTrue(info["truncated"])
        self.assertEqual(len(info["text"]), 60000)

    def test_reject_active_content_trailer_error(self):
        class _BadTrailer:
            def get(self, key):
                raise RuntimeError("corrupt trailer")

        reader = _FakeReader(pages=[], trailer=_BadTrailer())
        with self.assertRaises(FileValidationError) as ctx:
            _reject_active_content(reader)
        self.assertEqual(ctx.exception.code, "file_bad")

    def test_reject_active_content_root_keys(self):
        bad_roots = (
            {"/JS": "evil"},
            {"/Names": {"/EmbeddedFiles": {}}},
            {"/Names": {"/JavaScript": {}}},
            {"/AcroForm": {"/XFA": {}}},
        )
        for root in bad_roots:
            with self.subTest(root=root):
                with self.assertRaises(FileValidationError) as ctx:
                    _reject_active_content(_FakeReader(pages=[], root=root))
                self.assertEqual(ctx.exception.code, "file_active_content")

        # Безопасный root и пустой список страниц допустимы.
        _reject_active_content(_FakeReader(pages=[], root={"/Names": {}}))

    def test_reject_active_content_annotations(self):
        # Пустые аннотации пропускаем.
        _reject_active_content(_FakeReader(pages=[_FakePage(annots=[])], root=None))

        # Ссылка, ведущая не в dict, пропускается.
        non_dict_ref = SimpleNamespace(get_object=lambda: "not-a-dict")
        _reject_active_content(
            _FakeReader(pages=[_FakePage(annots=[non_dict_ref])], root=None),
        )

        # Безопасное действие /URI допустимо.
        _reject_active_content(_FakeReader(
            pages=[_FakePage(annots=[{"/A": {"/S": "/URI"}}])],
            root=None,
        ))

        for annot in (
            {"/AA": {}},
            {"/A": {"/S": "/JavaScript"}},
            {"/A": {"/S": "/Launch"}},
        ):
            with self.subTest(annot=annot):
                with self.assertRaises(FileValidationError) as ctx:
                    _reject_active_content(
                        _FakeReader(pages=[_FakePage(annots=[annot])], root=None),
                    )
                self.assertEqual(ctx.exception.code, "file_active_content")

        # Ссылка с get_object(), возвращающим опасную аннотацию.
        dangerous_ref = SimpleNamespace(get_object=lambda: {"/AA": {}})
        with self.assertRaises(FileValidationError) as ctx:
            _reject_active_content(
                _FakeReader(pages=[_FakePage(annots=[dangerous_ref])], root=None),
            )
        self.assertEqual(ctx.exception.code, "file_active_content")

    def test_reject_active_content_page_open_action_and_aa(self):
        class _PageWithKey:
            def __init__(self, key):
                self._key = key

            def get(self, name):
                if name == "/Annots":
                    return []
                return {} if name == self._key else None

            def __contains__(self, key):
                return key == self._key

        for key in ("/AA", "/OpenAction"):
            with self.subTest(key=key):
                with self.assertRaises(FileValidationError) as ctx:
                    _reject_active_content(
                        _FakeReader(pages=[_PageWithKey(key)], root=None),
                    )
                self.assertEqual(ctx.exception.code, "file_active_content")

    def test_reject_active_content_annotation_parse_error(self):
        reader = _FakeReader(
            pages=[_FakePage(get_exc=RuntimeError("bad annots"))],
            root=None,
        )
        with self.assertRaises(FileValidationError) as ctx:
            _reject_active_content(reader)
        self.assertEqual(ctx.exception.code, "file_bad")


class FileUploadZipAndOfficeTests(SimpleTestCase):
    def _assert_code(self, name, data, code):
        with self.assertRaises(FileValidationError) as ctx:
            validate_file_upload(_upload(name, data))
        self.assertEqual(ctx.exception.code, code)

    def test_open_zip_entry_count_limit(self):
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for index in range(201):
                archive.writestr(f"file{index}.txt", b"")
        with self.assertRaises(FileValidationError) as ctx:
            _open_zip(buffer.getvalue())
        self.assertEqual(ctx.exception.code, "file_bad")

    def test_open_zip_total_size_and_ratio_limits(self):
        fake_archive = MagicMock()
        fake_archive.infolist.return_value = [
            SimpleNamespace(file_size=11 * 1024 * 1024, compress_size=11 * 1024 * 1024),
            SimpleNamespace(file_size=11 * 1024 * 1024, compress_size=11 * 1024 * 1024),
        ]
        with patch.object(file_upload.zipfile, "ZipFile", return_value=fake_archive):
            with self.assertRaises(FileValidationError) as ctx:
                _open_zip(b"anything")
        self.assertEqual(ctx.exception.code, "file_bad")

        fake_archive.infolist.return_value = [
            SimpleNamespace(file_size=1010, compress_size=10),
        ]
        with patch.object(file_upload.zipfile, "ZipFile", return_value=fake_archive):
            with self.assertRaises(FileValidationError) as ctx:
                _open_zip(b"anything")
        self.assertEqual(ctx.exception.code, "file_bad")

        # Нулевой compress_size не делит на ноль и не валит проверку сам по себе.
        fake_archive.infolist.return_value = [
            SimpleNamespace(file_size=10, compress_size=0),
        ]
        with patch.object(file_upload.zipfile, "ZipFile", return_value=fake_archive) as mocked:
            self.assertIs(_open_zip(b"anything"), fake_archive)
            mocked.assert_called_once()

    def test_docx_missing_document_and_case_mismatch(self):
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("other.xml", b"<x/>")
        self._assert_code("missing.docx", buffer.getvalue(), "file_bad")

        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("Word/Document.xml", b"<w:document/>")
        self._assert_code("case.docx", buffer.getvalue(), "file_bad")

    def test_docx_entity_empty_and_truncated(self):
        self._assert_code(
            "entity.docx",
            _docx_zip(document_xml=b"<!ENTITY x><w/>"),
            "file_active_content",
        )
        self._assert_code(
            "macro_upper.docx",
            _docx_zip(extra={"word/VBAPROJECT.BIN": b"x"}),
            "file_active_content",
        )
        self._assert_code("empty.docx", _docx_zip(paragraphs=()), "file_no_text")

        info = validate_file_upload(
            _upload("long.docx", _docx_zip(paragraphs=(_random_text(60001),))),
        )
        self.assertTrue(info["truncated"])
        self.assertEqual(len(info["text"]), 60000)

    def test_xlsx_invalid_workbook_and_empty_cells(self):
        # Валидный zip, но не xlsx: openpyxl падает при открытии.
        self._assert_code("fake.xlsx", _docx_zip(), "file_bad")

        info = validate_file_upload(_upload(
            "cells.xlsx",
            _xlsx_bytes(rows=((None, None), (None, "x", None))),
        ))
        self.assertEqual(info["text"], "x")

    def test_xlsx_rejects_macros_and_open_zip_closes_on_limit_error(self):
        self._assert_code(
            "macro.xlsx",
            _docx_zip(extra={"xl/VBAPROJECT.BIN": b"x"}),
            "file_active_content",
        )
        fake_archive = MagicMock()
        fake_archive.infolist.return_value = [
            SimpleNamespace(file_size=0, compress_size=0)
            for _ in range(file_upload._MAX_ZIP_ENTRIES + 1)
        ]
        with patch.object(file_upload.zipfile, "ZipFile", return_value=fake_archive):
            with self.assertRaises(FileValidationError):
                _open_zip(b"anything")
        fake_archive.close.assert_called_once()

    def test_xlsx_truncation_and_empty_sheet(self):
        info = validate_file_upload(_upload(
            "long.xlsx",
            _xlsx_bytes(rows=(
                (_random_text(20000),),
                (_random_text(20000),),
                (_random_text(20000),),
            )),
        ))
        self.assertTrue(info["truncated"])
        self.assertEqual(len(info["text"]), 60000)

        from openpyxl import Workbook

        workbook = Workbook()
        workbook.active.title = "Empty"
        sheet = workbook.create_sheet("Data")
        sheet.append(["value"])
        buffer = BytesIO()
        workbook.save(buffer)
        workbook.close()
        info = validate_file_upload(_upload("multi.xlsx", buffer.getvalue()))
        self.assertEqual(info["text"], "value")

    def test_load_workbook_failure_returns_bad(self):
        from openpyxl import Workbook

        workbook = Workbook()
        workbook.active.append(["x"])
        buffer = BytesIO()
        workbook.save(buffer)
        workbook.close()
        data = buffer.getvalue()

        with patch("openpyxl.load_workbook", side_effect=RuntimeError("corrupt")):
            with self.assertRaises(FileValidationError) as ctx:
                validate_file_upload(_upload("broken.xlsx", data))
        self.assertEqual(ctx.exception.code, "file_bad")


class FileUploadImageTests(SimpleTestCase):
    def _assert_code(self, name, data, code):
        with self.assertRaises(FileValidationError) as ctx:
            validate_file_upload(_upload(name, data))
        self.assertEqual(ctx.exception.code, code)

    def test_gif_and_jpeg_variants(self):
        for magic in (b"GIF87a", b"GIF89a"):
            with self.subTest(magic=magic):
                info = _validate_image("pic.gif", magic + b"\x00" * 8)
                self.assertEqual(info["mime"], "image/gif")
        for ext in (".jpg", ".jpeg"):
            with self.subTest(ext=ext):
                info = _validate_image(f"pic{ext}", b"\xff\xd8\xff\xe0" + b"\x00" * 8)
                self.assertEqual(info["mime"], "image/jpeg")

    def test_webp_guards_and_extension_case(self):
        self._assert_code("short.webp", b"RIFF" + b"\x00" * 3, "file_bad")
        self._assert_code(
            "wave.webp",
            b"RIFF" + b"\x00" * 4 + b"WAVE" + b"\x00" * 8,
            "file_bad",
        )
        self._assert_code(
            "renamed.png",
            b"RIFF" + b"\x00" * 4 + b"WEBP" + b"\x00" * 8,
            "file_bad",
        )
        info = validate_file_upload(_upload("PIC.PNG", _PNG_BYTES))
        self.assertEqual(info["kind"], "image")
        self.assertEqual(info["mime"], "image/png")
        self.assertEqual(info["name"], "PIC.PNG")


class FileUploadTokenAndHelperTests(SimpleTestCase):
    def test_file_supports_vision_user_models(self):
        user = SimpleNamespace(pk=5)
        with patch(
            "ai.services.file_upload.find_user_model",
            return_value=SimpleNamespace(supports_vision=True),
        ) as mocked:
            self.assertTrue(file_supports_vision("  User_42  ", user))
            mocked.assert_called_once_with(user, "User_42")
        with patch(
            "ai.services.file_upload.find_user_model",
            return_value=SimpleNamespace(supports_vision=False),
        ):
            self.assertFalse(file_supports_vision("User_42", user))
        with patch("ai.services.file_upload.find_user_model", return_value=None):
            self.assertFalse(file_supports_vision("User_42", user))
        with patch("ai.services.file_upload.find_user_model") as mocked:
            self.assertFalse(file_supports_vision("User_42", None))
            mocked.assert_not_called()

    def test_attachment_owner_variants(self):
        self.assertEqual(attachment_owner(SimpleNamespace(pk=7)), "user:7")
        self.assertEqual(attachment_owner("  extuser  "), "ext:extuser")
        self.assertEqual(attachment_owner("   ", {"userId": " 42 "}), "ext:42")
        self.assertEqual(attachment_owner(None, {"userId": "99"}), "ext:99")
        self.assertEqual(attachment_owner(None, {"userId": "  "}), "")
        self.assertEqual(attachment_owner(None, None), "")
        self.assertEqual(attachment_owner(SimpleNamespace(pk=None), {}), "")

    def test_store_image_token_uses_prefixed_key_and_ttl(self):
        with patch(
            "ai.services.file_upload.secrets.token_urlsafe", return_value="TOK",
        ), patch.object(file_upload.cache, "set") as cache_set:
            token = store_image_token("user:1", "pic.png", "image/png", _PNG_BYTES, ttl=60)
        self.assertEqual(token, "TOK")
        cache_set.assert_called_once_with(
            f"{AI_CACHE_KEY_PREFIX}:file_token:TOK",
            {
                "owner": "user:1",
                "name": "pic.png",
                "mime": "image/png",
                "data": _PNG_BYTES,
            },
            60,
        )

        with patch(
            "ai.services.file_upload.secrets.token_urlsafe", return_value="TOK2",
        ), patch.object(file_upload.cache, "set") as cache_set:
            store_image_token("user:1", "pic.png", "image/png", _PNG_BYTES)
        self.assertEqual(cache_set.call_args.args[2], 600)

    def test_take_image_token_cache_errors_and_non_dict(self):
        self.assertIsNone(take_image_token("   ", "owner"))
        with patch.object(file_upload.cache, "get", side_effect=RuntimeError("down")):
            self.assertIsNone(take_image_token("tok", "owner"))
        with patch.object(file_upload.cache, "get", return_value="not-a-dict"):
            self.assertIsNone(take_image_token("tok", "owner"))
        payload = {"owner": "owner", "name": "a.png", "mime": "image/png", "data": b"x"}
        with patch.object(file_upload.cache, "get", return_value=payload), \
                patch.object(file_upload.cache, "delete", side_effect=RuntimeError("down")):
            self.assertEqual(take_image_token(" tok ", "owner"), payload)

    def test_attachment_payload_edge_cases(self):
        self.assertEqual(
            attachment_payload({"file": "not-a-dict", "pdf": {"text": "x"}}),
            {"text": "x", "kind": "pdf"},
        )
        self.assertEqual(
            attachment_payload({"pdf": {"kind": "text", "text": "x"}}),
            {"kind": "text", "text": "x"},
        )
        self.assertEqual(attachment_payload({"file": {}}), {})
        self.assertIsNone(attachment_payload({"file": "x", "pdf": "y"}))
        self.assertIsNone(attachment_payload({}))

    def test_build_file_block_edges_and_languages(self):
        self.assertEqual(build_file_block(None), "")
        self.assertEqual(build_file_block("text"), "")
        self.assertEqual(
            build_file_block({"kind": "image", "name": None}, "English"),
            "[Image: file]",
        )
        self.assertEqual(
            build_file_block({"kind": "text", "name": "../../a.txt", "text": "hi"}),
            "[Содержимое файла: a.txt]\nhi",
        )
        self.assertEqual(
            build_file_block({"kind": "text", "name": None, "text": "hi"}, "Английский"),
            "[File content: file]\nhi",
        )
        self.assertEqual(
            build_file_block({"kind": "text", "name": "a.txt", "text": "hi"}, "Français"),
            "[Contenu du fichier: a.txt]\nhi",
        )
        self.assertEqual(
            build_file_block({"kind": "text", "name": "a.txt", "text": "hi"}, "Французский"),
            "[Contenu du fichier: a.txt]\nhi",
        )

        # Некорректный/нулевой pages не добавляет суффикс страниц.
        for pages in ("abc", 0, None):
            with self.subTest(pages=pages):
                block = build_file_block(
                    {"kind": "pdf", "name": "a.pdf", "pages": pages, "text": "T", "truncated": True},
                    "English",
                )
                self.assertEqual(block, "[PDF file content: a.pdf — truncated]\nT")

        block = build_file_block(
            {"kind": "pdf", "name": "a.pdf", "pages": "2", "text": "T"},
            "French",
        )
        self.assertEqual(block, "[Contenu du fichier PDF: a.pdf (2 page(s))]\nT")

        self.assertEqual(
            build_file_block({"kind": "xlsx", "name": "t.xlsx", "text": "T"}, "English"),
            "[XLSX spreadsheet content: t.xlsx]\nT",
        )

        long_block = build_file_block(
            {"kind": "text", "name": "a.txt", "text": "z" * 70000},
            "English",
        )
        # Текст внутри блока всё равно обрезан до 60000 символов.
        self.assertLessEqual(len(long_block.split("\n", 1)[1]), 60000)
