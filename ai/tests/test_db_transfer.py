"""Тесты страницы «Перенос БД» (ai/admin/db_transfer.py)."""

import gzip
import os
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime as real_datetime
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase

from ai.admin import db_transfer
from ai.admin.db_transfer import (
    _MAX_ERROR,
    _IDENT_RE,
    _CUSTOM_FORMAT_ERROR,
    _check_size,
    _connect,
    _db_params,
    _detect_format,
    _engine_is_postgres,
    _env_bool,
    _folder_hint,
    _has_sql,
    _human_size,
    _list_files,
    _open_dump,
    _resolve_path,
    _restore_file,
    _restore_steps,
    _run_sql,
    _scalar,
    admin_db_transfer_view,
    can_access_db_transfer,
    db_transfer_enabled,
    import_dir,
)
from .helpers import _AdminViewRequestMixin

_UNSET = object()


@contextmanager
def env_var(name, value=_UNSET):
    """Временно выставить/убрать переменную окружения (с полным откатом)."""
    with patch.dict(os.environ):
        if value is _UNSET:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
        yield


class _FakeCursor:
    """Курсор psycopg2: поддерживает with, execute, fetchone, copy_expert."""

    def __init__(
        self,
        execute_error=None,
        fetchone_result=None,
        fetchone_error=None,
        copy_error=None,
    ):
        self.execute_error = execute_error
        self.fetchone_result = fetchone_result
        self.fetchone_error = fetchone_error
        self.copy_error = copy_error
        self.executed = []
        self.fetchone_calls = 0
        self.copy_calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql):
        self.executed.append(sql)
        if self.execute_error is not None:
            raise self.execute_error

    def fetchone(self):
        self.fetchone_calls += 1
        if self.fetchone_error is not None:
            raise self.fetchone_error
        return self.fetchone_result

    def copy_expert(self, sql, file_obj):
        self.copy_calls.append((sql, file_obj.getvalue()))
        if self.copy_error is not None:
            raise self.copy_error


class _FakeConn:
    """Соединение psycopg2 для моков _connect."""

    def __init__(self, cursor=None):
        self._cursor = cursor if cursor is not None else _FakeCursor()
        self.autocommit = False
        self.closed = False
        self.close_calls = 0
        self.cursor_calls = 0

    def cursor(self):
        self.cursor_calls += 1
        if isinstance(self._cursor, Exception):
            raise self._cursor
        return self._cursor

    def close(self):
        self.closed = True
        self.close_calls += 1


class _TempDirMixin:
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name)

    def _write(self, name, content="x"):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path


class EnvBoolTests(SimpleTestCase):
    def test_default_returned_when_unset(self):
        with env_var("DB_TRANSFER_ENABLED", _UNSET):
            self.assertFalse(_env_bool("DB_TRANSFER_ENABLED"))
            self.assertTrue(_env_bool("DB_TRANSFER_ENABLED", default=True))

    def test_truthy_values(self):
        for raw in ("1", "true", "TRUE", " yes ", "Yes", "on", "ON"):
            with self.subTest(raw=raw), env_var("DB_TRANSFER_ENABLED", raw):
                self.assertTrue(_env_bool("DB_TRANSFER_ENABLED"))

    def test_falsy_values(self):
        for raw in ("0", "false", "no", "off", "", "   ", "2", "enabled"):
            with self.subTest(raw=raw), env_var("DB_TRANSFER_ENABLED", raw):
                self.assertFalse(_env_bool("DB_TRANSFER_ENABLED", default=True))


class DbTransferEnabledTests(SimpleTestCase):
    def test_debug_default_true(self):
        with env_var("DB_TRANSFER_ENABLED", _UNSET), self.settings(DEBUG=True):
            self.assertTrue(db_transfer_enabled())

    def test_debug_default_false(self):
        with env_var("DB_TRANSFER_ENABLED", _UNSET), self.settings(DEBUG=False):
            self.assertFalse(db_transfer_enabled())

    def test_env_override_disables_even_with_debug(self):
        with env_var("DB_TRANSFER_ENABLED", "0"), self.settings(DEBUG=True):
            self.assertFalse(db_transfer_enabled())

    def test_env_override_enables_even_without_debug(self):
        with env_var("DB_TRANSFER_ENABLED", "1"), self.settings(DEBUG=False):
            self.assertTrue(db_transfer_enabled())

    def test_missing_debug_attribute_defaults_false(self):
        with env_var("DB_TRANSFER_ENABLED", _UNSET), patch.object(
            db_transfer, "settings", SimpleNamespace()
        ):
            self.assertFalse(db_transfer_enabled())


class ImportDirTests(SimpleTestCase):
    def test_env_var_overrides(self):
        with env_var("DB_IMPORT_DIR", "/tmp/custom-import"):
            self.assertEqual(import_dir(), Path("/tmp/custom-import"))

    def test_empty_env_falls_back_to_base_dir(self):
        with env_var("DB_IMPORT_DIR", ""), self.settings(BASE_DIR=Path("/srv/app")):
            self.assertEqual(import_dir(), Path("/srv/app") / "db_import")

    def test_unset_env_falls_back_to_base_dir(self):
        with env_var("DB_IMPORT_DIR", _UNSET), self.settings(BASE_DIR=Path("/base")):
            self.assertEqual(import_dir(), Path("/base") / "db_import")


class EngineAndParamsTests(SimpleTestCase):
    def test_engine_is_postgres(self):
        with patch.object(
            settings, "DATABASES",
            {"default": {"ENGINE": "django.db.backends.postgresql"}},
        ):
            self.assertTrue(_engine_is_postgres())

    def test_engine_with_postgresql_psycopg2(self):
        with patch.object(
            settings, "DATABASES",
            {"default": {"ENGINE": "django.db.backends.postgresql_psycopg2"}},
        ):
            self.assertTrue(_engine_is_postgres())

    def test_engine_sqlite_is_not_postgres(self):
        with patch.object(
            settings, "DATABASES",
            {"default": {"ENGINE": "django.db.backends.sqlite3"}},
        ):
            self.assertFalse(_engine_is_postgres())

    def test_engine_missing_default_and_empty(self):
        with patch.object(settings, "DATABASES", {}):
            self.assertFalse(_engine_is_postgres())
        with patch.object(settings, "DATABASES", {"default": None}):
            self.assertFalse(_engine_is_postgres())

    def test_db_params_full(self):
        with patch.object(settings, "DATABASES", {
            "default": {
                "HOST": "db.local",
                "PORT": 5432,
                "USER": "vlad",
                "PASSWORD": "secret",
                "NAME": "dl_ai",
            },
        }):
            self.assertEqual(_db_params(), {
                "host": "db.local",
                "port": "5432",
                "user": "vlad",
                "password": "secret",
                "name": "dl_ai",
            })

    def test_db_params_empty_defaults(self):
        with patch.object(settings, "DATABASES", {"default": {}}):
            self.assertEqual(_db_params(), {
                "host": "", "port": "", "user": "", "password": "", "name": "",
            })
        with patch.object(settings, "DATABASES", {}):
            self.assertEqual(_db_params()["name"], "")
        with patch.object(settings, "DATABASES", {"default": None}):
            self.assertEqual(_db_params()["host"], "")

    def test_db_params_none_values_become_empty_strings(self):
        with patch.object(settings, "DATABASES", {
            "default": {
                "HOST": None, "PORT": None, "USER": None,
                "PASSWORD": None, "NAME": None,
            },
        }):
            self.assertEqual(_db_params(), {
                "host": "", "port": "", "user": "", "password": "", "name": "",
            })


class ConnectTests(SimpleTestCase):
    def _call_connect(self, params):
        fake_psycopg2 = MagicMock()
        sentinel = object()
        fake_psycopg2.connect.return_value = sentinel
        with patch.dict(sys.modules, {"psycopg2": fake_psycopg2}):
            result = _connect(params, "workdb")
        return result, sentinel, fake_psycopg2

    def test_connect_passes_all_params(self):
        result, sentinel, fake = self._call_connect({
            "host": "db.local", "port": "5432",
            "user": "vlad", "password": "secret", "name": "ignored",
        })
        self.assertIs(result, sentinel)
        fake.connect.assert_called_once_with(
            dbname="workdb",
            user="vlad",
            password="secret",
            host="db.local",
            port="5432",
            connect_timeout=10,
        )

    def test_connect_empty_params_become_none(self):
        result, sentinel, fake = self._call_connect({
            "host": "", "port": "", "user": "", "password": "", "name": "",
        })
        self.assertIs(result, sentinel)
        fake.connect.assert_called_once_with(
            dbname="workdb",
            user=None,
            password=None,
            host=None,
            port=None,
            connect_timeout=10,
        )


class RunSqlTests(SimpleTestCase):
    def test_success(self):
        cur = _FakeCursor()
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn) as mock_connect:
            ok, out = _run_sql({"user": "u"}, "workdb", "SELECT 1;")
        self.assertEqual((ok, out), (True, ""))
        mock_connect.assert_called_once_with({"user": "u"}, "workdb")
        self.assertTrue(conn.autocommit)
        self.assertEqual(cur.executed, ["SELECT 1;"])
        self.assertTrue(conn.closed)
        self.assertEqual(conn.close_calls, 1)

    def test_connect_failure(self):
        with patch.object(db_transfer, "_connect", side_effect=RuntimeError("boom")):
            ok, out = _run_sql({}, "workdb", "SELECT 1;")
        self.assertFalse(ok)
        self.assertEqual(out, "Нет подключения к базе workdb: boom")

    def test_execute_failure_closes_connection(self):
        cur = _FakeCursor(execute_error=RuntimeError("  syntax error  "))
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, out = _run_sql({}, "workdb", "BAD SQL")
        self.assertFalse(ok)
        self.assertEqual(out, "syntax error")
        self.assertTrue(conn.closed)
        self.assertEqual(cur.executed, ["BAD SQL"])

    def test_execute_error_truncated(self):
        cur = _FakeCursor(execute_error=RuntimeError("e" * (_MAX_ERROR + 500)))
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, out = _run_sql({}, "workdb", "BAD SQL")
        self.assertFalse(ok)
        self.assertEqual(len(out), _MAX_ERROR)

    def test_cursor_failure_still_closes_connection(self):
        conn = _FakeConn(RuntimeError("no cursor"))
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, out = _run_sql({}, "workdb", "SELECT 1;")
        self.assertFalse(ok)
        self.assertEqual(out, "no cursor")
        self.assertTrue(conn.closed)


class ScalarTests(SimpleTestCase):
    def test_success_returns_first_value(self):
        cur = _FakeCursor(fetchone_result=(7, 8))
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, value = _scalar({}, "workdb", "SELECT count(*)")
        self.assertEqual((ok, value), (True, 7))
        self.assertTrue(conn.autocommit)
        self.assertTrue(conn.closed)
        self.assertEqual(conn.close_calls, 1)

    def test_no_row_returns_none(self):
        cur = _FakeCursor(fetchone_result=None)
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, value = _scalar({}, "workdb", "SELECT x")
        self.assertEqual((ok, value), (True, None))
        self.assertTrue(conn.closed)

    def test_connect_failure(self):
        with patch.object(db_transfer, "_connect", side_effect=OSError("down")):
            ok, out = _scalar({}, "workdb", "SELECT 1")
        self.assertFalse(ok)
        self.assertEqual(out, "Нет подключения к базе workdb: down")

    def test_execute_failure(self):
        cur = _FakeCursor(execute_error=RuntimeError("  bad query  "))
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, out = _scalar({}, "workdb", "SELECT 1")
        self.assertFalse(ok)
        self.assertEqual(out, "bad query")
        self.assertTrue(conn.closed)

    def test_fetchone_failure_truncated_and_closed(self):
        cur = _FakeCursor(fetchone_error=RuntimeError("f" * (_MAX_ERROR + 1)))
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, out = _scalar({}, "workdb", "SELECT 1")
        self.assertFalse(ok)
        self.assertEqual(len(out), _MAX_ERROR)
        self.assertTrue(conn.closed)


class DetectFormatTests(_TempDirMixin, SimpleTestCase):
    def test_plain(self):
        path = self._write("dump.sql", b"SET statement_timeout = 0;\n")
        self.assertEqual(_detect_format(path), "plain")

    def test_gzip(self):
        path = self._write("dump.sql.gz", gzip.compress(b"SELECT 1;\n"))
        self.assertEqual(_detect_format(path), "gzip")

    def test_custom_raw(self):
        path = self._write("dump.dump", b"PGDMP\x01\x02")
        self.assertEqual(_detect_format(path), "custom")

    def test_custom_inside_gzip(self):
        path = self._write("dump.bin", gzip.compress(b"PGDMP\x01\x02stuff"))
        self.assertEqual(_detect_format(path), "custom")

    def test_short_custom_prefix(self):
        path = self._write("dump.bin", b"PGDMP")
        self.assertEqual(_detect_format(path), "custom")

    def test_empty_file_is_plain(self):
        path = self._write("empty.sql", b"")
        self.assertEqual(_detect_format(path), "plain")

    def test_missing_file_returns_error(self):
        result = _detect_format(self.folder / "nope.sql")
        self.assertTrue(result.startswith("error:"))
        self.assertIn("nope.sql", result)

    def test_directory_returns_error(self):
        result = _detect_format(self.folder)
        self.assertTrue(result.startswith("error:"))

    def test_invalid_gzip_returns_error(self):
        path = self._write("broken.sql.gz", b"\x1f\x8bnot-a-gzip-stream")
        result = _detect_format(path)
        self.assertTrue(result.startswith("error:"))


class HasSqlTests(SimpleTestCase):
    def test_has_sql(self):
        self.assertTrue(_has_sql("SELECT 1;"))
        self.assertTrue(_has_sql("-- comment\nSELECT 1;"))
        self.assertTrue(_has_sql("SELECT 1; -- trailing comment"))
        self.assertTrue(_has_sql("  CREATE TABLE t (a int);  "))

    def test_no_sql(self):
        self.assertFalse(_has_sql(""))
        self.assertFalse(_has_sql("   \n\t\n"))
        self.assertFalse(_has_sql("-- just a comment"))
        self.assertFalse(_has_sql("-- line 1\n   -- line 2\n"))


class OpenDumpTests(_TempDirMixin, SimpleTestCase):
    def test_plain_opened_as_text(self):
        path = self._write("dump.sql", "SELECT 'привет';\n")
        with _open_dump(path, "plain") as fh:
            self.assertEqual(fh.read(), "SELECT 'привет';\n")

    def test_plain_replaces_invalid_utf8(self):
        path = self._write("bad.sql", b"a\xffb")
        with _open_dump(path, "plain") as fh:
            self.assertEqual(fh.read(), "a\ufffdb")

    def test_gzip_opened_as_text(self):
        path = self.folder / "dump.sql.gz"
        with gzip.open(path, "wt", encoding="utf-8") as gz:
            gz.write("SELECT 'сжатый';\n")
        with _open_dump(path, "gzip") as fh:
            self.assertEqual(fh.read(), "SELECT 'сжатый';\n")


class RestoreFileTests(_TempDirMixin, SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.params = {"host": "h", "port": "5432", "user": "u", "password": "p", "name": "db"}

    def test_custom_format_rejected_without_connect(self):
        source = self._write("dump.dump", b"PGDMP\x01")
        with patch.object(db_transfer, "_connect") as mock_connect:
            ok, out = _restore_file(self.params, "restore_db", source)
        self.assertFalse(ok)
        self.assertEqual(out, _CUSTOM_FORMAT_ERROR)
        mock_connect.assert_not_called()

    def test_missing_file_returns_error_before_connect(self):
        source = self.folder / "missing.sql"
        with patch.object(db_transfer, "_connect") as mock_connect:
            ok, out = _restore_file(self.params, "restore_db", source)
        self.assertFalse(ok)
        self.assertIn("missing.sql", out)
        self.assertFalse(out.startswith("error:"))
        mock_connect.assert_not_called()

    def test_connect_failure(self):
        source = self._write("dump.sql", "SELECT 1;\n")
        with patch.object(db_transfer, "_connect", side_effect=RuntimeError("no server")):
            ok, out = _restore_file(self.params, "restore_db", source)
        self.assertFalse(ok)
        self.assertEqual(out, "Нет подключения к базе restore_db: no server")

    def test_copy_blocks_and_regular_sql(self):
        source = self._write(
            "dump.sql",
            "-- head\n"
            "CREATE TABLE t (a int);\n"
            "COPY public.t (a) FROM stdin;\n"
            "1\n"
            "2\n"
            "\\.\n"
            "-- mid comment only\n"
            "COPY public.t (a) FROM stdin;\n"
            "3\n"
            "\\.\n"
            "SELECT count(*) FROM public.t;\n",
        )
        cur = _FakeCursor()
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, out = _restore_file(self.params, "restore_db", source)
        self.assertEqual((ok, out), (True, "Загружено COPY-блоков: 2"))
        self.assertTrue(conn.autocommit)
        self.assertTrue(conn.closed)
        self.assertEqual(cur.executed, [
            "-- head\nCREATE TABLE t (a int);",
            "SELECT count(*) FROM public.t;",
        ])
        self.assertEqual(cur.copy_calls, [
            ("COPY public.t (a) FROM stdin;", "1\n2\n"),
            ("COPY public.t (a) FROM stdin;", "3\n"),
        ])

    def test_chunk_flush_by_limit(self):
        source = self._write("dump.sql", "SELECT 1;\nSELECT 2;\nSELECT 3;\n")
        cur = _FakeCursor()
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn), patch.object(
            db_transfer, "_CHUNK_LIMIT", 10
        ):
            ok, out = _restore_file(self.params, "restore_db", source)
        self.assertEqual((ok, out), (True, "Загружено COPY-блоков: 0"))
        self.assertEqual(cur.executed, ["SELECT 1;", "SELECT 2;", "SELECT 3;"])
        self.assertTrue(conn.closed)

    def test_chunk_split_single_statement_across_lines(self):
        source = self._write("dump.sql", "CREATE TABLE t (\n  a int\n);\n")
        cur = _FakeCursor()
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn), patch.object(
            db_transfer, "_CHUNK_LIMIT", 30
        ):
            ok, out = _restore_file(self.params, "restore_db", source)
        self.assertTrue(ok)
        self.assertEqual(cur.executed, ["CREATE TABLE t (\n  a int\n);"])
        self.assertTrue(conn.closed)

    def test_psql_meta_commands_skipped(self):
        source = self._write(
            "dump.sql",
            "\\restrict abc\n"
            "\\connect otherdb\n"
            "  \\set x 1\n"
            "SELECT 1;\n",
        )
        cur = _FakeCursor()
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, out = _restore_file(self.params, "restore_db", source)
        self.assertEqual((ok, out), (True, "Загружено COPY-блоков: 0"))
        self.assertEqual(cur.executed, ["SELECT 1;"])

    def test_comment_only_chunk_skipped(self):
        source = self._write("dump.sql", "-- only comment\n-- second line\n")
        cur = _FakeCursor()
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, out = _restore_file(self.params, "restore_db", source)
        self.assertEqual((ok, out), (True, "Загружено COPY-блоков: 0"))
        self.assertEqual(cur.executed, [])
        self.assertEqual(cur.copy_calls, [])
        self.assertTrue(conn.closed)

    def test_truncated_copy_block_returns_error(self):
        source = self._write(
            "dump.sql",
            "COPY public.t (a) FROM stdin;\n1\n2\n",
        )
        cur = _FakeCursor()
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, out = _restore_file(self.params, "restore_db", source)
        self.assertFalse(ok)
        self.assertEqual(out, "Дамп обрывается на COPY-блоке: файл неполный.")
        self.assertEqual(cur.copy_calls, [])
        self.assertTrue(conn.closed)

    def test_execute_exception_returns_error_and_closes(self):
        source = self._write("dump.sql", "SELECT 1;\n")
        cur = _FakeCursor(execute_error=RuntimeError("  bad statement  "))
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, out = _restore_file(self.params, "restore_db", source)
        self.assertFalse(ok)
        self.assertEqual(out, "bad statement")
        self.assertTrue(conn.closed)

    def test_copy_expert_exception_returns_error_and_closes(self):
        source = self._write(
            "dump.sql",
            "COPY public.t (a) FROM stdin;\n1\n\\.\n",
        )
        cur = _FakeCursor(copy_error=RuntimeError("  copy failed  "))
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, out = _restore_file(self.params, "restore_db", source)
        self.assertFalse(ok)
        self.assertEqual(out, "copy failed")
        self.assertTrue(conn.closed)

    def test_gzip_dump_restored(self):
        source = self.folder / "dump.sql.gz"
        with gzip.open(source, "wt", encoding="utf-8") as gz:
            gz.write("SELECT 42;\n")
        cur = _FakeCursor()
        conn = _FakeConn(cur)
        with patch.object(db_transfer, "_connect", return_value=conn):
            ok, out = _restore_file(self.params, "restore_db", source)
        self.assertEqual((ok, out), (True, "Загружено COPY-блоков: 0"))
        self.assertEqual(cur.executed, ["SELECT 42;"])
        self.assertTrue(conn.closed)


class CheckSizeTests(_TempDirMixin, SimpleTestCase):
    def test_missing_file(self):
        path = self.folder / "missing.sql"
        result, err = _check_size(path)
        self.assertIsNone(result)
        self.assertTrue(err.startswith("Не удалось прочитать файл:"))
        self.assertIn("missing.sql", err)

    def test_empty_file(self):
        path = self._write("empty.sql", b"")
        result, err = _check_size(path)
        self.assertIsNone(result)
        self.assertIn("Файл empty.sql пустой (0 байт)", err)
        self.assertIn("Что делать:", err)

    def test_non_empty_file(self):
        path = self._write("dump.sql", "SELECT 1;\n")
        result, err = _check_size(path)
        self.assertEqual((result, err), (path, ""))


class ResolvePathTests(_TempDirMixin, SimpleTestCase):
    def test_empty_input(self):
        for raw in (None, "", "   ", '""', "''"):
            with self.subTest(raw=raw):
                path, err = _resolve_path(self.folder, raw)
                self.assertIsNone(path)
                self.assertTrue(err.startswith(
                    "Укажите имя файла дампа, например backup.sql. "
                ))
                self.assertIn("В папке пока нет файлов", err)

    def test_empty_input_hint_lists_existing_files(self):
        self._write("backup.sql", "SELECT 1;")
        path, err = _resolve_path(self.folder, "")
        self.assertIsNone(path)
        self.assertIn("Сейчас в папке: backup.sql.", err)

    def test_folder_path_given_directly(self):
        self._write("backup.sql", "SELECT 1;")
        path, err = _resolve_path(self.folder, str(self.folder))
        self.assertIsNone(path)
        self.assertIn("Это папка, а не файл.", err)
        self.assertIn("backup.sql", err)

    def test_dot_path_is_folder(self):
        path, err = _resolve_path(self.folder, ".")
        self.assertIsNone(path)
        self.assertIn("Это папка, а не файл.", err)

    def test_subdirectory_is_folder(self):
        (self.folder / "subdir").mkdir()
        path, err = _resolve_path(self.folder, "subdir")
        self.assertIsNone(path)
        self.assertIn("Это папка, а не файл.", err)

    def test_name_equal_to_folder_name_is_folder(self):
        path, err = _resolve_path(self.folder, self.folder.name)
        self.assertIsNone(path)
        self.assertIn("Это папка, а не файл.", err)

    def test_non_sql_extension(self):
        self._write("data.txt", "hello")
        path, err = _resolve_path(self.folder, "data.txt")
        self.assertIsNone(path)
        self.assertEqual(err, "Нужен файл дампа .sql или .sql.gz")

    def test_no_extension_rejected(self):
        self._write("dump", "hello")
        path, err = _resolve_path(self.folder, "dump")
        self.assertIsNone(path)
        self.assertEqual(err, "Нужен файл дампа .sql или .sql.gz")

    def test_uppercase_extension_rejected(self):
        self._write("DUMP.SQL", "hello")
        path, err = _resolve_path(self.folder, "DUMP.SQL")
        self.assertIsNone(path)
        self.assertEqual(err, "Нужен файл дампа .sql или .sql.gz")

    def test_file_inside_folder(self):
        source = self._write("backup.sql", "SELECT 1;")
        path, err = _resolve_path(self.folder, "backup.sql")
        self.assertEqual(err, "")
        self.assertEqual(path, source.resolve())

    def test_sql_gz_inside_folder(self):
        source = self._write("backup.sql.gz", gzip.compress(b"SELECT 1;"))
        path, err = _resolve_path(self.folder, "backup.sql.gz")
        self.assertEqual(err, "")
        self.assertEqual(path, source.resolve())

    def test_quoted_path(self):
        source = self._write("backup.sql", "SELECT 1;")
        path, err = _resolve_path(self.folder, '  "backup.sql"  ')
        self.assertEqual(err, "")
        self.assertEqual(path, source.resolve())

    def test_empty_file_inside_folder(self):
        self._write("empty.sql", b"")
        path, err = _resolve_path(self.folder, "empty.sql")
        self.assertIsNone(path)
        self.assertIn("пустой (0 байт)", err)

    def test_windows_path_falls_back_to_folder_file(self):
        source = self._write("backup.sql", "SELECT 1;")
        path, err = _resolve_path(
            self.folder, r"C:\Users\me\dl_ai\db_import\backup.sql"
        )
        self.assertEqual(err, "")
        self.assertEqual(path, source.resolve())

    def test_windows_relative_path_falls_back(self):
        source = self._write("backup.sql.gz", gzip.compress(b"SELECT 1;"))
        path, err = _resolve_path(self.folder, r"db_import\backup.sql.gz")
        self.assertEqual(err, "")
        self.assertEqual(path, source.resolve())

    def test_file_outside_folder_rejected(self):
        with tempfile.TemporaryDirectory() as other:
            outside = Path(other) / "outside.sql"
            outside.write_text("SELECT 1;", encoding="utf-8")
            path, err = _resolve_path(self.folder, str(outside))
        self.assertIsNone(path)
        self.assertIn(f"Файл должен лежать в общей папке {self.folder.resolve()}.", err)
        self.assertIn("Что делать:", err)

    def test_missing_file(self):
        path, err = _resolve_path(self.folder, "missing.sql")
        self.assertIsNone(path)
        self.assertIn(f"Файл не найден: missing.sql в {self.folder.resolve()}.", err)
        self.assertIn("Что делать:", err)

    def test_windows_missing_file_reports_name(self):
        path, err = _resolve_path(self.folder, r"C:\tmp\db_import\missing.sql")
        self.assertIsNone(path)
        self.assertIn("Файл не найден: missing.sql", err)

    def test_folder_resolve_error(self):
        with patch.object(Path, "resolve", side_effect=OSError("boom")):
            path, err = _resolve_path(self.folder, "backup.sql")
        self.assertIsNone(path)
        self.assertEqual(err, "Не удалось разобрать путь к папке импорта: boom")

    def test_candidate_resolve_error(self):
        root = self.folder.resolve()
        with patch.object(Path, "resolve", side_effect=[root, OSError("bad path")]):
            path, err = _resolve_path(self.folder, "backup.sql")
        self.assertIsNone(path)
        self.assertEqual(err, "Не удалось разобрать путь: bad path")


class FolderHintTests(_TempDirMixin, SimpleTestCase):
    def test_empty_folder(self):
        self.assertEqual(
            _folder_hint(self.folder),
            "В папке пока нет файлов .sql или .sql.gz — положите туда дамп.",
        )

    def test_missing_folder(self):
        self.assertEqual(
            _folder_hint(self.folder / "nope"),
            "В папке пока нет файлов .sql или .sql.gz — положите туда дамп.",
        )

    def test_lists_only_three_newest_dump_files(self):
        for idx, name in enumerate(("a.sql", "b.sql", "c.sql.gz", "d.sql")):
            path = self._write(name, "x")
            os.utime(path, (1000 + idx, 1000 + idx))
        self._write("ignore.txt", "x")
        self.assertEqual(
            _folder_hint(self.folder),
            "Сейчас в папке: d.sql, c.sql.gz, b.sql.",
        )


class HumanSizeTests(SimpleTestCase):
    def test_sizes(self):
        cases = {
            0: "0 Б",
            1: "1 Б",
            1023: "1023 Б",
            1024: "1.0 КБ",
            1536: "1.5 КБ",
            1024 ** 2: "1.0 МБ",
            1024 ** 3: "1.0 ГБ",
            1024 ** 4: "1024.0 ГБ",
        }
        for size, expected in cases.items():
            with self.subTest(size=size):
                self.assertEqual(_human_size(size), expected)


class ListFilesTests(_TempDirMixin, SimpleTestCase):
    def test_sorts_ignores_non_sql_and_dirs(self):
        a = self._write("a.sql", "a")
        b = self._write("b.sql.gz", b"b" * 2048)
        c = self._write("c.gz", "c" * 10)
        d = self._write("d.txt", "ignored")
        (self.folder / "sub.sql").mkdir()
        os.utime(a, (100, 100))
        os.utime(b, (300, 300))
        os.utime(c, (200, 200))
        os.utime(d, (400, 400))
        self.assertEqual(_list_files(self.folder), [
            {"name": "b.sql.gz", "size": "2.0 КБ"},
            {"name": "c.gz", "size": "10 Б"},
            {"name": "a.sql", "size": "1 Б"},
        ])

    def test_limits_to_max_listed(self):
        base = 10_000
        for idx in range(25):
            path = self._write(f"f{idx:02d}.sql", "x")
            os.utime(path, (base + idx, base + idx))
        result = _list_files(self.folder)
        self.assertEqual(len(result), db_transfer._MAX_LISTED)
        self.assertEqual(
            [item["name"] for item in result],
            [f"f{idx:02d}.sql" for idx in range(24, 4, -1)],
        )

    def test_missing_folder_returns_empty(self):
        self.assertEqual(_list_files(self.folder / "missing"), [])

    def test_iterdir_oserror_returns_empty(self):
        with patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
            self.assertEqual(_list_files(self.folder), [])


class RestoreStepsTests(SimpleTestCase):
    def setUp(self):
        self.params = {
            "host": "h", "port": "5432", "user": "vlad",
            "password": "p", "name": "workdb",
        }
        self.source = Path("/tmp/dump.sql")
        self.stamp = "20260203_040506"
        self.temp = f"workdb_restore_{self.stamp}"
        self.old = f"workdb_old_{self.stamp}"
        patcher = patch.object(db_transfer, "datetime")
        self.mock_datetime = patcher.start()
        self.addCleanup(patcher.stop)
        self.mock_datetime.now.return_value = real_datetime(2026, 2, 3, 4, 5, 6)

    def _call(self, run_sql, restore_file, scalar, delete_old=False, params=None):
        with patch.object(db_transfer, "_run_sql", run_sql), patch.object(
            db_transfer, "_restore_file", restore_file
        ), patch.object(db_transfer, "_scalar", scalar):
            return _restore_steps(params or self.params, self.source, delete_old)

    def test_invalid_db_names(self):
        for bad in ("bad-name", "1work", "bad name", "", 'x"; DROP DATABASE y; --'):
            with self.subTest(name=bad):
                params = dict(self.params, name=bad)
                run_sql = MagicMock()
                restore = MagicMock()
                scalar = MagicMock()
                steps = self._call(run_sql, restore, scalar, params=params)
                self.assertEqual(steps, [{
                    "step": "Проверка имён баз",
                    "ok": False,
                    "output": f"Недопустимое имя базы: {bad!r}",
                }])
                run_sql.assert_not_called()
                restore.assert_not_called()
                scalar.assert_not_called()

    def test_ident_regex_allows_expected_names(self):
        self.assertTrue(_IDENT_RE.match("workdb_restore_20260203_040506"))
        self.assertFalse(_IDENT_RE.match("work-db"))

    def test_missing_user(self):
        params = dict(self.params, user="")
        run_sql = MagicMock()
        restore = MagicMock()
        scalar = MagicMock()
        steps = self._call(run_sql, restore, scalar, params=params)
        self.assertEqual(steps, [{
            "step": "Проверка пользователя базы",
            "ok": False,
            "output": "В настройках не задан DB_USER",
        }])
        run_sql.assert_not_called()
        restore.assert_not_called()
        scalar.assert_not_called()

    def test_create_database_failure(self):
        run_sql = MagicMock(return_value=(False, "permission denied"))
        restore = MagicMock()
        scalar = MagicMock()
        steps = self._call(run_sql, restore, scalar)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["step"], f"Создана временная база {self.temp}")
        self.assertFalse(steps[0]["ok"])
        self.assertEqual(steps[0]["output"], "permission denied")
        run_sql.assert_called_once_with(
            self.params, "postgres", f'CREATE DATABASE "{self.temp}";'
        )
        restore.assert_not_called()
        scalar.assert_not_called()

    def test_create_failure_output_truncated(self):
        run_sql = MagicMock(return_value=(False, "e" * (_MAX_ERROR + 10)))
        steps = self._call(run_sql, MagicMock(), MagicMock())
        self.assertEqual(len(steps[0]["output"]), _MAX_ERROR)

    def test_none_output_becomes_empty_string(self):
        run_sql = MagicMock(return_value=(False, None))
        steps = self._call(run_sql, MagicMock(), MagicMock())
        self.assertEqual(steps[0]["output"], "")

    def test_restore_file_failure(self):
        run_sql = MagicMock(return_value=(True, ""))
        restore = MagicMock(return_value=(False, "bad dump"))
        scalar = MagicMock()
        steps = self._call(run_sql, restore, scalar)
        self.assertEqual(len(steps), 3)
        self.assertEqual(steps[0], {
            "step": f"Создана временная база {self.temp}",
            "ok": True,
            "output": "",
        })
        self.assertEqual(steps[1], {
            "step": f"Дамп залит в {self.temp} (dump.sql)",
            "ok": False,
            "output": "bad dump",
        })
        self.assertEqual(steps[2], {
            "step": "База не переключена",
            "ok": False,
            "output": "Рабочая база workdb не изменилась.",
        })
        restore.assert_called_once_with(self.params, self.temp, self.source)
        scalar.assert_not_called()
        self.assertEqual(run_sql.call_count, 1)

    def test_zero_tables(self):
        run_sql = MagicMock(return_value=(True, ""))
        restore = MagicMock(return_value=(True, "ok"))
        scalar = MagicMock(return_value=(True, 0))
        steps = self._call(run_sql, restore, scalar)
        self.assertEqual(len(steps), 4)
        self.assertEqual(steps[2], {
            "step": "Проверка таблиц: 0",
            "ok": False,
            "output": "",
        })
        self.assertEqual(steps[3]["step"], "База не переключена")
        self.assertFalse(steps[3]["ok"])
        self.assertEqual(run_sql.call_count, 1)
        scalar.assert_called_once_with(
            self.params,
            self.temp,
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public';",
        )

    def test_scalar_failure_counts_as_zero_tables(self):
        run_sql = MagicMock(return_value=(True, ""))
        restore = MagicMock(return_value=(True, "ok"))
        scalar = MagicMock(return_value=(False, "relation missing"))
        steps = self._call(run_sql, restore, scalar)
        self.assertEqual(steps[2], {
            "step": "Проверка таблиц: 0",
            "ok": False,
            "output": "relation missing",
        })
        self.assertFalse(steps[3]["ok"])
        self.assertEqual(run_sql.call_count, 1)

    def test_non_int_table_count_counts_as_zero(self):
        run_sql = MagicMock(return_value=(True, ""))
        restore = MagicMock(return_value=(True, "ok"))
        scalar = MagicMock(return_value=(True, "5"))
        steps = self._call(run_sql, restore, scalar)
        self.assertEqual(steps[2], {
            "step": "Проверка таблиц: 0",
            "ok": False,
            "output": "",
        })
        self.assertFalse(steps[3]["ok"])

    def test_terminate_failure_is_recorded_but_continues(self):
        run_sql = MagicMock(side_effect=[
            (True, ""),
            (False, "terminate failed"),
            (True, ""),
            (True, ""),
        ])
        restore = MagicMock(return_value=(True, "ok"))
        scalar = MagicMock(return_value=(True, 4))
        steps = self._call(run_sql, restore, scalar)
        self.assertEqual(len(steps), 7)
        self.assertEqual(steps[3], {
            "step": "Отключены старые соединения",
            "ok": False,
            "output": "terminate failed",
        })
        self.assertEqual(steps[5]["step"], "База workdb заменена новой")
        self.assertTrue(steps[5]["ok"])
        self.assertEqual(steps[6]["step"], "Готово")
        self.assertTrue(steps[6]["ok"])

    def test_first_rename_failure(self):
        run_sql = MagicMock(side_effect=[
            (True, ""),
            (True, ""),
            (False, "cannot rename workdb"),
        ])
        restore = MagicMock(return_value=(True, "ok"))
        scalar = MagicMock(return_value=(True, 3))
        steps = self._call(run_sql, restore, scalar)
        self.assertEqual(len(steps), 5)
        self.assertEqual(steps[4], {
            "step": f"Текущая база сохранена как {self.old}",
            "ok": False,
            "output": "cannot rename workdb",
        })
        self.assertEqual(run_sql.call_count, 3)
        self.assertEqual(run_sql.call_args_list[2], call(
            self.params, "postgres",
            f'ALTER DATABASE "workdb" RENAME TO "{self.old}";',
        ))

    def test_final_rename_failure_adds_rollback_step(self):
        run_sql = MagicMock(side_effect=[
            (True, ""),
            (True, ""),
            (True, ""),
            (False, "cannot rename temp"),
        ])
        restore = MagicMock(return_value=(True, "ok"))
        scalar = MagicMock(return_value=(True, 3))
        steps = self._call(run_sql, restore, scalar)
        self.assertEqual(len(steps), 7)
        self.assertEqual(steps[5], {
            "step": "База workdb заменена новой",
            "ok": False,
            "output": "cannot rename temp",
        })
        self.assertEqual(steps[6], {
            "step": "Откат",
            "ok": False,
            "output": (
                f'Верните прежнюю базу: ALTER DATABASE "{self.old}" '
                'RENAME TO "workdb";'
            ),
        })
        self.assertEqual(run_sql.call_args_list[2], call(
            self.params, "postgres",
            f'ALTER DATABASE "workdb" RENAME TO "{self.old}";',
        ))
        self.assertEqual(run_sql.call_args_list[3], call(
            self.params, "postgres",
            f'ALTER DATABASE "{self.temp}" RENAME TO "workdb";',
        ))
        self.assertEqual(run_sql.call_count, 4)
        self.assertNotIn("Готово", [s["step"] for s in steps])

    def test_success_without_delete_old(self):
        run_sql = MagicMock(return_value=(True, ""))
        restore = MagicMock(return_value=(True, "Загружено COPY-блоков: 1"))
        scalar = MagicMock(return_value=(True, 7))
        steps = self._call(run_sql, restore, scalar)
        self.assertEqual(len(steps), 7)
        self.assertEqual([s["step"] for s in steps], [
            f"Создана временная база {self.temp}",
            f"Дамп залит в {self.temp} (dump.sql)",
            "Проверка таблиц: 7",
            "Отключены старые соединения",
            f"Текущая база сохранена как {self.old}",
            "База workdb заменена новой",
            "Готово",
        ])
        self.assertTrue(all(s["ok"] for s in steps))
        self.assertIn("workdb", steps[-1]["output"])
        self.assertIn("dump.sql", steps[-1]["output"])
        self.assertIn("manage.py migrate", steps[-1]["output"])
        self.assertEqual(run_sql.call_args_list, [
            call(self.params, "postgres", f'CREATE DATABASE "{self.temp}";'),
            call(
                self.params, "postgres",
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = 'workdb' AND pid <> pg_backend_pid();",
            ),
            call(
                self.params, "postgres",
                f'ALTER DATABASE "workdb" RENAME TO "{self.old}";',
            ),
            call(
                self.params, "postgres",
                f'ALTER DATABASE "{self.temp}" RENAME TO "workdb";',
            ),
        ])
        restore.assert_called_once_with(self.params, self.temp, self.source)
        scalar.assert_called_once_with(
            self.params,
            self.temp,
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public';",
        )

    def test_success_with_delete_old(self):
        run_sql = MagicMock(return_value=(True, ""))
        restore = MagicMock(return_value=(True, "ok"))
        scalar = MagicMock(return_value=(True, 2))
        steps = self._call(run_sql, restore, scalar, delete_old=True)
        self.assertEqual(len(steps), 8)
        self.assertEqual(steps[-1], {
            "step": f"Старая база {self.old} удалена",
            "ok": True,
            "output": "",
        })
        self.assertEqual(run_sql.call_args_list[-1], call(
            self.params, "postgres", f'DROP DATABASE "{self.old}";'
        ))

    def test_delete_old_failure_recorded(self):
        run_sql = MagicMock(side_effect=[
            (True, ""), (True, ""), (True, ""), (True, ""),
            (False, "database is being accessed"),
        ])
        restore = MagicMock(return_value=(True, "ok"))
        scalar = MagicMock(return_value=(True, 2))
        steps = self._call(run_sql, restore, scalar, delete_old=True)
        self.assertEqual(len(steps), 8)
        self.assertEqual(steps[-1], {
            "step": f"Старая база {self.old} удалена",
            "ok": False,
            "output": "database is being accessed",
        })


class CanAccessDbTransferTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.staff = self.user_model.objects.create_user(
            username="db-transfer-staff", password="x", is_staff=True,
        )
        self.plain = self.user_model.objects.create_user(
            username="db-transfer-plain", password="x",
        )

    def _request(self, user):
        request = self.factory.get("/ai/admin/db-transfer/")
        request.user = user
        return request

    def test_anonymous_denied(self):
        with env_var("DB_TRANSFER_ENABLED", "1"):
            self.assertFalse(can_access_db_transfer(self._request(AnonymousUser())))

    def test_request_without_user_denied(self):
        with env_var("DB_TRANSFER_ENABLED", "1"):
            self.assertFalse(can_access_db_transfer(SimpleNamespace()))

    def test_non_admin_denied(self):
        with env_var("DB_TRANSFER_ENABLED", "1"):
            self.assertFalse(can_access_db_transfer(self._request(self.plain)))

    def test_staff_allowed_when_enabled(self):
        with env_var("DB_TRANSFER_ENABLED", "1"):
            self.assertTrue(can_access_db_transfer(self._request(self.staff)))

    def test_staff_denied_when_disabled_by_env(self):
        with env_var("DB_TRANSFER_ENABLED", "0"):
            self.assertFalse(can_access_db_transfer(self._request(self.staff)))

    def test_staff_denied_when_debug_false_and_env_unset(self):
        with env_var("DB_TRANSFER_ENABLED", _UNSET), self.settings(DEBUG=False):
            self.assertFalse(can_access_db_transfer(self._request(self.staff)))

    def test_staff_allowed_when_debug_true_and_env_unset(self):
        with env_var("DB_TRANSFER_ENABLED", _UNSET), self.settings(DEBUG=True):
            self.assertTrue(can_access_db_transfer(self._request(self.staff)))


class AdminDbTransferViewTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.staff = self.user_model.objects.create_user(
            username="db-transfer-view-staff", password="x",
            is_staff=True, is_superuser=True,
        )
        self.plain = self.user_model.objects.create_user(
            username="db-transfer-view-plain", password="x",
        )
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name)
        self.params = {
            "host": "", "port": "5432", "user": "vlad",
            "password": "pw", "name": "workdb",
        }

    def _call_view(self, user, method="get", data=None):
        request = self._admin_request(
            user, method=method, path="/ai/admin/db-transfer/",
            data=data or {},
        )
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="12345"
        ):
            return admin_db_transfer_view(request)

    def test_get_renders_page(self):
        (self.folder / "dump.sql").write_text("SELECT 1;", encoding="utf-8")
        with env_var("DB_TRANSFER_ENABLED", "1"), patch.object(
            db_transfer, "import_dir", return_value=self.folder
        ), patch.object(db_transfer, "_db_params", return_value=self.params):
            response = self._call_view(self.staff)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Перенос БД")
        self.assertContains(response, "dump.sql")
        self.assertContains(response, "workdb")

    def test_get_context_values(self):
        older = self.folder / "a.sql"
        newer = self.folder / "b.sql.gz"
        older.write_text("x", encoding="utf-8")
        newer.write_text("12345", encoding="utf-8")
        os.utime(older, (100, 100))
        os.utime(newer, (200, 200))
        captured = {}
        params = dict(self.params, host="db.example")
        with env_var("DB_TRANSFER_ENABLED", "1"), patch.object(
            db_transfer, "import_dir", return_value=self.folder
        ), patch.object(db_transfer, "_db_params", return_value=params), patch.object(
            db_transfer,
            "render",
            side_effect=lambda request, template, context: (
                captured.update({"template": template, "context": context})
                or HttpResponse("ok")
            ),
        ):
            response = self._call_view(self.staff)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(captured["template"], "admin/ai/db_transfer.html")
        context = captured["context"]
        self.assertEqual(context["title"], "Перенос БД")
        self.assertIsNone(context["opts"])
        self.assertEqual(context["folder"], str(self.folder))
        self.assertEqual(context["files"], [
            {"name": "b.sql.gz", "size": "5 Б"},
            {"name": "a.sql", "size": "1 Б"},
        ])
        self.assertEqual(context["path_value"], "")
        self.assertFalse(context["delete_old"])
        self.assertIsNone(context["result"])
        self.assertEqual(context["db_name"], "workdb")
        self.assertEqual(context["db_host"], "db.example")

    def test_get_context_db_host_falls_back_to_localhost(self):
        captured = {}
        with env_var("DB_TRANSFER_ENABLED", "1"), patch.object(
            db_transfer, "import_dir", return_value=self.folder
        ), patch.object(db_transfer, "_db_params", return_value=self.params), patch.object(
            db_transfer,
            "render",
            side_effect=lambda request, template, context: (
                captured.update(context) or HttpResponse("ok")
            ),
        ):
            self._call_view(self.staff)
        self.assertEqual(captured["db_host"], "localhost")

    def test_forbidden_when_disabled(self):
        with env_var("DB_TRANSFER_ENABLED", "0"), patch.object(
            db_transfer, "import_dir", return_value=self.folder
        ):
            response = self._call_view(self.staff)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.content, b"Access denied")

    def test_non_admin_redirected_by_admin_site(self):
        with env_var("DB_TRANSFER_ENABLED", "1"), patch.object(
            db_transfer, "import_dir", return_value=self.folder
        ):
            response = self._call_view(self.plain)
        self.assertEqual(response.status_code, 302)

    def test_post_non_postgres(self):
        captured = {}
        with env_var("DB_TRANSFER_ENABLED", "1"), patch.object(
            db_transfer, "import_dir", return_value=self.folder
        ), patch.object(db_transfer, "_engine_is_postgres", return_value=False), patch.object(
            db_transfer, "_resolve_path"
        ) as mock_resolve, patch.object(db_transfer, "_restore_steps") as mock_steps, patch.object(
            db_transfer, "_db_params", return_value=self.params
        ), patch.object(
            db_transfer,
            "render",
            side_effect=lambda request, template, context: (
                captured.update(context) or HttpResponse("ok")
            ),
        ):
            response = self._call_view(self.staff, method="post", data={
                "path": "  dump.sql  ", "delete_old": "1",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(captured["path_value"], "dump.sql")
        self.assertTrue(captured["delete_old"])
        self.assertEqual(captured["result"], {
            "ok": False,
            "steps": [{
                "step": "Проверка базы",
                "ok": False,
                "output": "Перенос работает только с PostgreSQL.",
            }],
        })
        mock_resolve.assert_not_called()
        mock_steps.assert_not_called()

    def test_post_path_error(self):
        captured = {}
        with env_var("DB_TRANSFER_ENABLED", "1"), patch.object(
            db_transfer, "import_dir", return_value=self.folder
        ), patch.object(db_transfer, "_engine_is_postgres", return_value=True), patch.object(
            db_transfer, "_restore_steps"
        ) as mock_steps, patch.object(
            db_transfer, "_db_params", return_value=self.params
        ), patch.object(
            db_transfer,
            "render",
            side_effect=lambda request, template, context: (
                captured.update(context) or HttpResponse("ok")
            ),
        ):
            response = self._call_view(self.staff, method="post", data={
                "path": "  missing.sql  ",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(captured["path_value"], "missing.sql")
        self.assertFalse(captured["delete_old"])
        result = captured["result"]
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["steps"]), 1)
        self.assertEqual(result["steps"][0]["step"], "Проверка файла")
        self.assertFalse(result["steps"][0]["ok"])
        self.assertIn("Файл не найден: missing.sql", result["steps"][0]["output"])
        mock_steps.assert_not_called()

    def test_post_successful_restore(self):
        source = self.folder / "dump.sql"
        source.write_text("SELECT 1;", encoding="utf-8")
        steps = [
            {"step": "Создана временная база", "ok": True, "output": ""},
            {"step": "Готово", "ok": True, "output": "ok"},
        ]
        captured = {}
        restore_steps = MagicMock(return_value=steps)
        with env_var("DB_TRANSFER_ENABLED", "1"), patch.object(
            db_transfer, "import_dir", return_value=self.folder
        ), patch.object(db_transfer, "_engine_is_postgres", return_value=True), patch.object(
            db_transfer, "_restore_steps", restore_steps
        ), patch.object(db_transfer, "_db_params", return_value=self.params), patch.object(
            db_transfer,
            "render",
            side_effect=lambda request, template, context: (
                captured.update(context) or HttpResponse("ok")
            ),
        ):
            response = self._call_view(self.staff, method="post", data={
                "path": "dump.sql", "delete_old": "1",
            })
        self.assertEqual(response.status_code, 200)
        restore_steps.assert_called_once_with(
            self.params, source.resolve(), True
        )
        self.assertEqual(captured["result"], {"ok": True, "steps": steps})
        self.assertEqual(captured["path_value"], "dump.sql")
        self.assertTrue(captured["delete_old"])

    def test_post_restore_steps_failure_sets_result_not_ok(self):
        (self.folder / "dump.sql").write_text("SELECT 1;", encoding="utf-8")
        steps = [{"step": "Готово", "ok": False, "output": "failed"}]
        captured = {}
        with env_var("DB_TRANSFER_ENABLED", "1"), patch.object(
            db_transfer, "import_dir", return_value=self.folder
        ), patch.object(db_transfer, "_engine_is_postgres", return_value=True), patch.object(
            db_transfer, "_restore_steps", return_value=steps
        ), patch.object(db_transfer, "_db_params", return_value=self.params), patch.object(
            db_transfer,
            "render",
            side_effect=lambda request, template, context: (
                captured.update(context) or HttpResponse("ok")
            ),
        ):
            self._call_view(self.staff, method="post", data={"path": "dump.sql"})
        self.assertEqual(captured["result"], {"ok": False, "steps": steps})
        self.assertFalse(captured["delete_old"])

    def test_post_renders_error_output(self):
        with env_var("DB_TRANSFER_ENABLED", "1"), patch.object(
            db_transfer, "import_dir", return_value=self.folder
        ), patch.object(db_transfer, "_engine_is_postgres", return_value=False), patch.object(
            db_transfer, "_db_params", return_value=self.params
        ):
            response = self._call_view(self.staff, method="post", data={"path": "x.sql"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Перенос работает только с PostgreSQL.")
        self.assertContains(response, "База не установлена.")
