"""Дополнительные тесты парсера и дисковых логов тестовой консоли."""

import io
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from ai.runners import console_runner as runner


class ConsoleParserTests(SimpleTestCase):
    def test_normalize_status(self):
        self.assertEqual(runner._normalize_status("ok"), "ok")
        self.assertEqual(runner._normalize_status("FAIL"), "fail")
        self.assertEqual(runner._normalize_status("ERROR"), "error")
        self.assertEqual(runner._normalize_status("skipped"), "skipped")
        self.assertEqual(runner._normalize_status("expected failure"), "expected_failure")
        self.assertEqual(runner._normalize_status("unexpected success"), "unexpected_success")
        self.assertEqual(runner._normalize_status("other"), "other")

    def test_parse_status_rest(self):
        self.assertEqual(runner._parse_status_rest(""), None)
        self.assertEqual(runner._parse_status_rest("   "), None)
        self.assertEqual(runner._parse_status_rest("ok"), ("ok", ""))
        self.assertEqual(runner._parse_status_rest("FAIL"), ("FAIL", ""))
        self.assertEqual(
            runner._parse_status_rest("skipped 'can't run'"),
            ("skipped", "can't run"),
        )
        self.assertEqual(
            runner._parse_status_rest("expected failure"),
            ("expected failure", ""),
        )
        self.assertIsNone(runner._parse_status_rest("some injected log output"))

    def test_parse_final_counts(self):
        self.assertEqual(runner._parse_final_counts(None), {
            "failures": 0, "errors": 0, "skipped": 0,
            "expected_failures": 0, "unexpected_successes": 0,
        })
        self.assertEqual(runner._parse_final_counts(""), {
            "failures": 0, "errors": 0, "skipped": 0,
            "expected_failures": 0, "unexpected_successes": 0,
        })
        parsed = runner._parse_final_counts(
            "failures=2, errors=1, skipped=3, expected failures=4, "
            "unexpected successes=5, unknown=9, broken=x",
        )
        self.assertEqual(parsed, {
            "failures": 2, "errors": 1, "skipped": 3,
            "expected_failures": 4, "unexpected_successes": 5,
        })

    def test_extract_class_old_and_new_format(self):
        self.assertEqual(
            runner._extract_class("ai.tests.test_chat.ChatTests", "test_x"),
            "ChatTests",
        )
        self.assertEqual(
            runner._extract_class("ai.tests.test_chat.ChatTests.test_x", "test_x"),
            "ChatTests",
        )
        self.assertEqual(runner._extract_class("Class", "test_x"), "Class")

    def test_parse_inline_results_summary_final(self):
        lines = [
            "test_one (ai.tests.ChatTests) ... ok",
            "test_two (ai.tests.ChatTests.test_two) ... skipped 'reason'",
            "Ran 2 tests in 0.123s",
            "OK (skipped=1)",
        ]
        events = list(runner._parse_test_output(lines))
        results = [p for k, p in events if k == "result"]
        self.assertEqual(results[0]["class"], "ChatTests")
        self.assertEqual(results[0]["status"], "ok")
        self.assertEqual(results[1]["method"], "test_two")
        self.assertEqual(results[1]["status"], "skipped")
        self.assertEqual(results[1]["reason"], "reason")
        summary = [p for k, p in events if k == "summary"][0]
        self.assertEqual(summary, {"ran": 2, "seconds": 0.123})
        final = [p for k, p in events if k == "final"][0]
        self.assertTrue(final["ok"])
        self.assertEqual(final["skipped"], 1)

    def test_parse_pending_with_injected_log_and_docstring_closure(self):
        lines = [
            "test_pending (ai.tests.ChatTests)",
            "log injected between start and stop",
            "docstring body ... ok 'why'",
            "test_fail (ai.tests.ChatTests) ... FAIL",
            "Ran 2 tests in 0.5s",
            "FAILED (failures=1, errors=2, skipped=0)",
        ]
        events = list(runner._parse_test_output(lines))
        logs = [p for k, p in events if k == "log"]
        self.assertEqual(logs, ["log injected between start and stop"])
        results = [p for k, p in events if k == "result"]
        self.assertEqual(results[0]["status"], "ok")
        self.assertEqual(results[0]["reason"], "why")
        self.assertEqual(results[1]["status"], "fail")
        final = [p for k, p in events if k == "final"][0]
        self.assertFalse(final["ok"])
        self.assertEqual(final["failures"], 1)
        self.assertEqual(final["errors"], 2)

    def test_parse_traceback_sections(self):
        lines = [
            "===========================================",
            "FAIL: test_bad (ai.tests.ChatTests.test_bad)",
            "-------------------------------------------",
            "Traceback (most recent call last):",
            "  File \"x.py\", line 1",
            "AssertionError: boom",
            "===========================================",
            "ERROR: test_err (ai.tests.ChatTests)",
            "-------------------------------------------",
            "ValueError: bad",
            "Ran 1 test in 0.01s",
            "FAILED (failures=1, errors=1)",
        ]
        events = list(runner._parse_test_output(lines))
        tbs = [p for k, p in events if k == "traceback"]
        self.assertEqual(len(tbs), 2)
        self.assertEqual(tbs[0]["method"], "test_bad")
        self.assertIn("AssertionError: boom", tbs[0]["traceback"])
        self.assertEqual(tbs[1]["method"], "test_err")
        summary = [p for k, p in events if k == "summary"][0]
        self.assertEqual(summary["ran"], 1)
        final = [p for k, p in events if k == "final"][0]
        self.assertFalse(final["ok"])
        self.assertEqual(final["errors"], 1)

    def test_parse_section_header_non_section_line_logged_and_reset(self):
        lines = [
            "===========================================",
            "unexpected line after separator",
        ]
        events = list(runner._parse_test_output(lines))
        self.assertIn(("log", "unexpected line after separator"), events)

    def test_parse_section_body_final_ok_flushes_traceback(self):
        lines = [
            "===========================================",
            "FAIL: test_bad (ai.tests.ChatTests)",
            "-------------------------------------------",
            "AssertionError",
            "===========================================",
            "OK (failures=0)",
        ]
        # В теле секции FINAL_OK тоже должен сбросить текущий traceback.
        lines = lines[:4] + ["OK (skipped=0)"]
        events = list(runner._parse_test_output(lines))
        self.assertEqual([k for k, _ in events], ["traceback", "final"])

    def test_parse_log_passthrough_and_blank_lines(self):
        events = list(runner._parse_test_output(["", "plain output"]))
        self.assertEqual(events, [("log", ""), ("log", "plain output")])


class ConsoleFormattingTests(SimpleTestCase):
    def test_format_test_line(self):
        self.assertEqual(
            runner._format_test_line("Класс", "test_ok", "ok"),
            ("✓ Класс · test_ok", "ok"),
        )
        self.assertEqual(
            runner._format_test_line("Класс", "test_sk", "skipped", "reason"),
            ("○ Класс · test_sk — Пропущен: reason", "skip"),
        )
        self.assertEqual(
            runner._format_test_line("Класс", "test_sk", "skipped"),
            ("○ Класс · test_sk — Пропущен", "skip"),
        )
        self.assertEqual(
            runner._format_test_line("Класс", "test_ef", "expected_failure"),
            ("◐ Класс · test_ef — Ожидаемый провал", "skip"),
        )
        self.assertEqual(
            runner._format_test_line("Класс", "test_fail", "error"),
            ("✗ Класс · test_fail — Ошибка", "fail"),
        )
        self.assertEqual(
            runner._format_test_line("Класс", "test_us", "unexpected_success"),
            ("✗ Класс · test_us — Неожиданный успех", "fail"),
        )
        self.assertEqual(
            runner._format_test_line("Класс", "test_unknown", "weird"),
            ("• Класс · test_unknown — weird", "raw"),
        )

    def test_log_header_and_footer_round_trip(self):
        run_id = "abcdef1234567890"
        started = time.time()
        header = runner._format_log_header(run_id, started, 42)
        parsed = runner._parse_log_header(header)
        self.assertEqual(parsed["run_id"], run_id)
        self.assertEqual(parsed["user_id"], "42")
        self.assertIsNone(runner._parse_log_header("not header"))
        self.assertIsNone(runner._parse_log_header(None))

        footer = runner._format_log_footer("completed", {
            "ran": 5, "seconds": 1.5, "ok": True, "failures": 0,
            "errors": 0, "skipped": 1,
        })
        parsed_footer = runner._parse_log_footer(footer)
        self.assertEqual(parsed_footer["status"], "completed")
        self.assertEqual(parsed_footer["ran"], "5")
        self.assertEqual(parsed_footer["ok"], "1")
        self.assertEqual(parsed_footer["skipped"], "1")
        self.assertIsNone(runner._parse_log_footer("nope"))
        self.assertIsNone(runner._parse_log_footer(None))

        empty_footer = runner._format_log_footer("failed", None)
        parsed_empty = runner._parse_log_footer(empty_footer)
        self.assertEqual(parsed_empty["ran"], "0")
        self.assertEqual(parsed_empty["ok"], "0")

    def test_disk_log_path_and_tee_lines(self):
        path = runner._disk_log_path("/tmp/logs", 1700000000, "abcdef0123456789")
        self.assertEqual(path.name, "test_console_20231114_221320_abcdef01.log")
        self.assertEqual(path.parent, Path("/tmp/logs"))

        out = io.StringIO()
        lines = list(runner._tee_lines(["a\n", "b\n"], out))
        self.assertEqual(lines, ["a\n", "b\n"])
        self.assertEqual(out.getvalue(), "a\nb\n")

        class Broken:
            def write(self, _):
                raise OSError("disk full")

            def flush(self):
                raise OSError("disk full")

        self.assertEqual(list(runner._tee_lines(["x\n"], Broken())), ["x\n"])

    def test_rotate_logs_keeps_latest_and_ignores_other_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i in range(12):
                name = f"test_console_202601{i:02d}_000000_{i:08x}.log"
                (root / name).write_text("x")
            (root / "other.log").write_text("keep")
            runner._rotate_logs(root)
            remaining = sorted(p.name for p in root.iterdir())
            self.assertEqual(len([n for n in remaining if n.startswith("test_console_")]), 10)
            self.assertIn("other.log", remaining)
            self.assertNotIn("test_console_20260100_000000_00000000.log", remaining)
            # Отсутствующий каталог не должен падать.
            runner._rotate_logs(root / "missing")


class ConsoleDiskLogsTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _write_log(self, name, lines):
        (self.root / name).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_read_disk_log_validation_and_errors(self):
        name = "test_console_20260101_000000_abcdef01.log"
        self._write_log(name, ["hello"])
        self.assertEqual(runner.read_disk_log(name, self.root), "hello\n")
        self.assertIsNone(runner.read_disk_log("../secret", self.root))
        self.assertIsNone(runner.read_disk_log(name, self.root / "missing"))
        self.assertIsNone(runner.read_disk_log(
            "test_console_20260101_000000_ffffffff.log", self.root,
        ))

    def test_list_disk_logs_completed_running_interrupted_and_sorting(self):
        run_id_running = "aaaaaaaaaaaaaaaa"
        name_completed = "test_console_20260102_000000_11111111.log"
        self._write_log(name_completed, [
            runner._format_log_header("11111111", time.time(), 1),
            runner._format_log_footer("completed", {
                "ran": 2, "seconds": 0.5, "ok": True, "failures": 0,
                "errors": 0, "skipped": 0,
            }),
        ])
        name_running = "test_console_20260103_000000_aaaaaaaa.log"
        self._write_log(name_running, [
            runner._format_log_header(run_id_running, time.time(), 1),
            "still running",
        ])
        name_interrupted = "test_console_20260101_000000_22222222.log"
        self._write_log(name_interrupted, [
            runner._format_log_header("22222222", time.time(), 2),
        ])
        (self.root / "ignored.log").write_text("x")

        with runner._jobs_lock:
            runner._jobs["running-log-test"] = {
                "run_id": run_id_running,
                "status": "running",
            }
        try:
            entries = runner.list_disk_logs(self.root)
        finally:
            with runner._jobs_lock:
                runner._jobs.pop("running-log-test", None)

        by_name = {e["filename"]: e for e in entries}
        self.assertEqual(set(by_name), {name_completed, name_running, name_interrupted})
        completed = by_name[name_completed]
        self.assertEqual(completed["status"], "completed")
        self.assertTrue(completed["summary"]["ok"])
        self.assertEqual(completed["summary"]["ran"], 2)
        self.assertEqual(by_name[name_running]["status"], "running")
        self.assertEqual(by_name[name_interrupted]["status"], "interrupted")
        self.assertEqual(
            [e["filename"] for e in entries],
            [name_running, name_completed, name_interrupted],
        )

    def test_list_disk_logs_handles_missing_dir_and_unreadable_file(self):
        self.assertEqual(runner.list_disk_logs(self.root / "missing"), [])
        name = "test_console_20260101_000000_abcdef01.log"
        self._write_log(name, ["plain"])
        with patch.object(Path, "read_text", side_effect=OSError("denied")):
            self.assertEqual(runner.list_disk_logs(self.root), [])


class ConsoleJobsTests(SimpleTestCase):
    def setUp(self):
        with runner._jobs_lock:
            runner._saved_jobs = dict(runner._jobs)
            runner._jobs.clear()

    def tearDown(self):
        with runner._jobs_lock:
            runner._jobs.clear()
            runner._jobs.update(runner._saved_jobs)
            del runner._saved_jobs

    def test_append_log_missing_and_cap(self):
        runner._append_log("missing", "x")
        with runner._jobs_lock:
            runner._jobs["r"] = {"log": [], "updated_at_ts": 0}
        for i in range(runner._MAX_LOG_LINES + 5):
            runner._append_log("r", str(i), kind="raw")
        with runner._jobs_lock:
            log = runner._jobs["r"]["log"]
        self.assertEqual(len(log), runner._MAX_LOG_LINES)
        self.assertEqual(log[0]["text"], "5")
        self.assertEqual(log[-1]["text"], str(runner._MAX_LOG_LINES + 4))

    def test_prune_old_jobs(self):
        now = runner._MAX_JOB_AGE_SECONDS + 1000.0
        with runner._jobs_lock:
            runner._jobs.update({
                "old-done": {"status": "completed", "updated_at_ts": 0},
                "old-fail": {"status": "failed", "updated_at_ts": 0},
                "old-run": {"status": "running", "updated_at_ts": now - 10000},
                "fresh": {"status": "completed", "updated_at_ts": now - 1},
            })
        runner._prune_old_jobs(now)
        with runner._jobs_lock:
            self.assertEqual(set(runner._jobs), {"old-run", "fresh"})

    def test_snapshots_and_list_user_runs(self):
        self.assertIsNone(runner.get_test_run_snapshot(""))
        self.assertIsNone(runner.get_test_run_snapshot("nope"))
        now = time.time()
        with runner._jobs_lock:
            runner._jobs.update({
                "old-running": {
                    "run_id": "old-running", "user_id": 1, "status": "running",
                    "created_at_ts": 10, "updated_at_ts": 10, "completed": 1,
                    "total": 5, "current": "C",
                },
                "old-done": {
                    "run_id": "old-done", "user_id": 1, "status": "completed",
                    "created_at_ts": 20, "updated_at_ts": 20,
                },
                "new-done": {
                    "run_id": "new-done", "user_id": 1, "status": "completed",
                    "created_at_ts": now, "updated_at_ts": now,
                },
                "other-user": {
                    "run_id": "other-user", "user_id": 2, "status": "running",
                    "created_at_ts": now, "updated_at_ts": now,
                },
            })
        self.assertIsNone(runner.get_latest_run_snapshot(None))
        self.assertIsNone(runner.get_latest_run_snapshot(3))
        latest = runner.get_latest_run_snapshot(1)
        self.assertEqual(latest["run_id"], "new-done")
        self.assertIsNot(latest, runner._jobs["new-done"])

        latest_running = runner.get_latest_run_snapshot(1, max_age_seconds=1)
        self.assertEqual(latest_running["run_id"], "new-done")

        runs = runner.list_user_runs(1, since_ts=now - 1)
        self.assertEqual({r["run_id"] for r in runs}, {"new-done", "old-running"})
        only_running = runner.list_user_runs(1, since_ts=now + 100)
        self.assertEqual([r["run_id"] for r in only_running], ["old-running"])
        self.assertEqual(only_running[0]["run_type"], "test_console")

    def test_start_test_run_rejects_when_running_and_prunes(self):
        with runner._jobs_lock:
            runner._jobs["busy"] = {"status": "running", "updated_at_ts": time.time()}
        run_id, error = runner.start_test_run(1)
        self.assertIsNone(run_id)
        self.assertIn("уже выполняется", error)

        with runner._jobs_lock:
            runner._jobs.clear()
            runner._jobs["stale"] = {"status": "completed", "updated_at_ts": 0}
        with patch("ai.runners.console_runner.threading.Thread") as thread:
            thread.return_value.start = MagicMock()
            run_id, error = runner.start_test_run(1)
            self.assertIsNotNone(run_id)
            self.assertEqual(error, "")
            thread.assert_called_once()
        with runner._jobs_lock:
            self.assertNotIn("stale", runner._jobs)
            self.assertEqual(runner._jobs[run_id]["status"], "running")


class ConsoleWorkerTests(SimpleTestCase):
    def setUp(self):
        with runner._jobs_lock:
            runner._saved_jobs = dict(runner._jobs)
            runner._jobs.clear()
            runner._jobs["r1"] = {
                "run_id": "r1", "user_id": 7, "status": "running",
                "error_message": "", "total": None, "completed": 0,
                "current": "", "results": [], "summary": None, "log": [],
                "created_at_ts": time.time(), "updated_at_ts": time.time(),
            }

    def tearDown(self):
        with runner._jobs_lock:
            runner._jobs.clear()
            runner._jobs.update(runner._saved_jobs)
            del runner._saved_jobs

    def test_run_worker_popen_failure_marks_failed(self):
        with patch("ai.runners.console_runner._count_test_cases", return_value=0), \
                patch("ai.runners.console_runner.subprocess.Popen",
                      side_effect=OSError("no python")):
            runner._run_worker("r1")
        with runner._jobs_lock:
            job = runner._jobs["r1"]
        self.assertEqual(job["status"], "failed")
        self.assertIn("Не удалось запустить subprocess", job["error_message"])

    def test_run_worker_success_writes_log_and_summary(self):
        class FakeProc:
            stdout = [
                "test_ok (ai.tests.ChatViewTests) ... ok\n",
                "Ran 1 test in 0.01s\n",
                "OK (skipped=0)\n",
            ]

            def wait(self):
                return 0

        with tempfile.TemporaryDirectory() as tmp, \
                patch("ai.runners.console_runner._count_test_cases", return_value=1), \
                patch("ai.runners.console_runner.subprocess.Popen", return_value=FakeProc()), \
                patch("ai.runners.console_runner._log_dir", return_value=Path(tmp)):
            runner._run_worker("r1")
            files = list(Path(tmp).glob("test_console_*.log"))
            self.assertEqual(len(files), 1)
            text = files[0].read_text(encoding="utf-8")
            self.assertIn("=== RUN run_id=r1", text)
            self.assertIn("=== END status=completed", text)
            self.assertIn("test_ok", text)

        with runner._jobs_lock:
            job = runner._jobs["r1"]
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["total"], 1)
        self.assertEqual(job["summary"]["ran"], 1)
        self.assertTrue(job["summary"]["ok"])
        self.assertEqual(job["results"][0]["class_ru"], "Тесты чат-представления")
        self.assertEqual(job["log"][0]["text"], "▶ Запускаем проверки…")

    def test_run_worker_without_summary_marks_failed_and_log_failure_does_not_crash(self):
        class FakeProc:
            stdout = ["plain output\n"]

            def wait(self):
                return 0

        with tempfile.TemporaryDirectory() as tmp, \
                patch("ai.runners.console_runner._count_test_cases", return_value=0), \
                patch("ai.runners.console_runner.subprocess.Popen", return_value=FakeProc()), \
                patch("ai.runners.console_runner._log_dir", side_effect=OSError("ro")), \
                patch("ai.runners.console_runner.open", side_effect=OSError("ro"), create=True):
            runner._run_worker("r1")

        with runner._jobs_lock:
            job = runner._jobs["r1"]
        self.assertEqual(job["status"], "failed")
        self.assertIn("без итоговой строки", job["error_message"])
        self.assertTrue(any("Лог прогона не записан" in e["text"] for e in job["log"]))
        self.assertTrue(any("Не удалось получить итог" in e["text"] for e in job["log"]))
