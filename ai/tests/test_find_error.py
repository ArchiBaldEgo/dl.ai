# Генерируемый тестовый модуль (выделен из бывшего ai/tests.py).
# Mock-атрибуты на request — штатная Django-идиома; глушим проверки pyright.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import SimpleTestCase, RequestFactory, TestCase, TransactionTestCase
from pathlib import Path
import json
from datetime import timedelta
import tempfile
import time
import uuid
from django.utils import timezone
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
import os
from ai.models import AIAccessGroup, AIRequestLog, AIPinnedBatchRun, FindErrorCase, FindErrorCaseGroup, FindErrorCaseLabel, ProgrammingLanguage, PromptLabResult, PromptLabRun, Prompt, TaskSolution, Topic
from io import StringIO
from django.core.management import call_command

from .helpers import (
    _AdminViewRequestMixin,
)


class FindErrorCatalogTests(SimpleTestCase):
    def test_catalog_has_no_19_and_expected_codes(self):
        from ai.services.find_error_catalog import ERROR_CATALOG, VALID_ERROR_CODES

        self.assertEqual(set(ERROR_CATALOG), set(range(1, 19)) - {19} | {20, 21, 22})
        self.assertNotIn(19, VALID_ERROR_CODES)

    def test_eval_suffix_asks_for_last_line(self):
        from ai.services.find_error_catalog import build_eval_suffix

        suffix = build_eval_suffix()
        self.assertIn("КОДЫ:", suffix)
        self.assertIn("последней строкой", suffix)
        self.assertIn("21.", suffix)

class FindErrorCatalogDbTests(TestCase):
    """Дополнительные коды: каталог расширяется импортом error_N.txt."""

    def tearDown(self):
        from django.core.cache import cache
        from ai.models import FindErrorCode
        from ai.services.find_error_catalog import CATALOG_CACHE_KEY

        FindErrorCode.objects.filter(code=99).delete()
        cache.delete(CATALOG_CACHE_KEY)

    def test_add_code_extends_catalog_and_parser(self):
        from django.core.cache import cache
        from ai.models import FindErrorCode
        from ai.services.find_error_catalog import (
            CATALOG_CACHE_KEY,
            add_error_code,
            build_eval_suffix,
            get_error_catalog,
            valid_error_codes,
        )
        from ai.services.grading import parse_error_codes

        cache.delete(CATALOG_CACHE_KEY)
        self.assertTrue(add_error_code(99, "новая ошибка"))
        self.assertEqual(get_error_catalog()[99], "новая ошибка")
        self.assertIn(99, valid_error_codes())
        self.assertIn("99. новая ошибка", build_eval_suffix())
        self.assertEqual(parse_error_codes("КОДЫ: 3, 99"), [3, 99])
        # Существующий код не перетирается и уже есть в БД (сид-миграция).
        self.assertFalse(add_error_code(3, "иное"))
        self.assertTrue(FindErrorCode.objects.filter(code=3).exists())
        self.assertNotEqual(FindErrorCode.objects.get(code=3).label, "иное")

class ParseErrorCodesTests(SimpleTestCase):
    def test_parses_last_line_variants(self):
        from ai.services.grading import parse_error_codes

        self.assertEqual(parse_error_codes("разбор\nКОДЫ: 3, 17"), [3, 17])
        self.assertEqual(parse_error_codes("КОДЫ: error_3 error_17"), [3, 17])
        self.assertEqual(parse_error_codes("КОДЫ: 3 17 3"), [3, 17])
        # Берём ПОСЛЕДНЮЮ строку, даже если слово «коды» встречалось раньше.
        self.assertEqual(parse_error_codes("КОДЫ: 3\nещё разбор\nКОДЫ: 21"), [21])

    def test_no_errors_tokens(self):
        from ai.services.grading import parse_error_codes

        self.assertEqual(parse_error_codes("КОДЫ: —"), [])
        self.assertEqual(parse_error_codes("КОДЫ: нет"), [])
        self.assertEqual(parse_error_codes("КОДЫ: ошибок нет"), [])
        # «нет» в хвосте фразы не должно стирать уже перечисленные коды.
        self.assertEqual(parse_error_codes("КОДЫ: 3, 17 — других нет"), [3, 17])

    def test_missing_line_and_invalid_codes(self):
        from ai.services.grading import parse_error_codes

        self.assertEqual(parse_error_codes("просто разбор без строки"), [])
        self.assertEqual(parse_error_codes(""), [])
        self.assertEqual(parse_error_codes("КОДЫ: 19, 999, 3"), [3])

class CompareErrorCodesTests(SimpleTestCase):
    def test_partial_match_metrics(self):
        from ai.services.grading import compare_error_codes

        result = compare_error_codes([3, 17], [3, 17, 21])
        self.assertEqual(result["matched"], [3, 17])
        self.assertEqual(result["missed"], [21])
        self.assertEqual(result["extra"], [])
        self.assertFalse(result["exact"])
        self.assertEqual(result["precision"], 1.0)
        self.assertAlmostEqual(result["recall"], 2 / 3)
        self.assertAlmostEqual(result["f1"], 0.8)

    def test_extra_and_exact(self):
        from ai.services.grading import compare_error_codes

        result = compare_error_codes([3, 7], [3])
        self.assertEqual(result["extra"], [7])
        self.assertTrue(compare_error_codes([3, 17], [17, 3])["exact"])

    def test_empty_sets(self):
        from ai.services.grading import compare_error_codes

        empty = compare_error_codes([], [])
        self.assertTrue(empty["exact"])
        self.assertEqual(empty["precision"], 1.0)
        self.assertEqual(empty["recall"], 1.0)

        missed = compare_error_codes([], [3])
        self.assertFalse(missed["exact"])
        self.assertEqual(missed["recall"], 0.0)

    def test_aggregate_per_code(self):
        from ai.services.grading import aggregate_error_code_metrics

        report = aggregate_error_code_metrics([
            {"parsed_codes": [3], "expected_codes": [3, 17]},
            {"parsed_codes": [3], "expected_codes": [3]},
        ])
        self.assertEqual(report["cases"], 2)
        self.assertEqual(report["exact"], 1)
        self.assertEqual(report["per_code"][3]["expected"], 2)
        self.assertEqual(report["per_code"][3]["found"], 2)
        self.assertEqual(report["per_code"][17]["missed"], 1)
        self.assertEqual(report["per_code"][17]["recall"], 0.0)

class ImportFindErrorCasesTests(TestCase):
    def setUp(self):
        self.lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.topic = Topic.objects.create(
            topic_name_ru="Одномерный массив", programming_language=self.lang,
        )
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        group = self.root / "1. Отчисление"
        case = group / "1"
        case.mkdir(parents=True)
        (case / "1.mpc").write_text("int __bits(8) b[20];\nvoid main() {}\n", encoding="utf-8")
        (case / "error_3.txt").write_bytes("Не инициализирована\n".encode("cp1251"))
        (case / "error_17.txt").write_bytes("Нет __bits\n".encode("cp1251"))
        (group / "url.txt").write_bytes(
            "https://dl.gsu.by/task.jsp?nid=123456&cid=42\n".encode("cp1251")
        )
        (group / "info.txt").write_bytes("Найдите ошибку\n".encode("cp1251"))

    def _run(self, *args, **kwargs):
        import io

        from django.core.management import call_command

        out = io.StringIO()
        call_command(
            "import_find_error_cases", str(self.root),
            "--dataset", "ds", "--language", "C-MPA",
            "--topic", "Одномерный массив", *args, stdout=out, **kwargs,
        )
        return out.getvalue()

    def test_dry_run_writes_nothing(self):
        output = self._run("--dry-run")
        self.assertIn("Dry-run", output)
        self.assertFalse(FindErrorCaseGroup.objects.exists())

    def test_creates_group_case_labels_and_parses_url(self):
        output = self._run()
        self.assertIn("кейсов +1", output)
        group = FindErrorCaseGroup.objects.get(source_ref="ds/1. Отчисление")
        self.assertEqual(group.dl_node_id, 123456)
        self.assertEqual(group.dl_course_id, 42)
        self.assertEqual(group.statement_source, "info_txt")
        self.assertIn("Найдите ошибку", group.statement)
        case = FindErrorCase.objects.get(source_ref="ds/1. Отчисление/1")
        self.assertEqual(case.status, FindErrorCase.STATUS_READY)
        self.assertEqual(sorted(case.labels.values_list("code", flat=True)), [3, 17])

    def test_reimport_is_idempotent_and_keeps_manual_label_edit(self):
        self._run()
        case = FindErrorCase.objects.get(source_ref="ds/1. Отчисление/1")
        label = case.labels.get(code=3)
        label.text = "ручная правка"
        label.save()

        output = self._run()
        self.assertIn("пропущено 1", output)
        label.refresh_from_db()
        self.assertEqual(label.text, "ручная правка")

    def test_force_updates_and_source_change_updates(self):
        self._run()
        case = FindErrorCase.objects.get(source_ref="ds/1. Отчисление/1")
        case.labels.filter(code=3).update(text="ручная правка")

        # Исходник не изменился: без --force пропуск.
        self._run()
        self.assertEqual(case.labels.get(code=3).text, "ручная правка")

        # Исходник изменился: обновляемся и затираем метки (источник — истина).
        (self.root / "1. Отчисление" / "1" / "1.mpc").write_text(
            "int __bits(8) b[21];\n", encoding="utf-8"
        )
        self._run()
        case.refresh_from_db()
        self.assertIn("b[21]", case.code)
        self.assertEqual(case.labels.get(code=3).text, "Не инициализирована")

    def test_unknown_language_is_a_clear_error(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError) as ctx:
            call_command(
                "import_find_error_cases", str(self.root),
                "--dataset", "ds", "--language", "Нет такого",
            )
        self.assertIn("Язык не найден", str(ctx.exception))
        self.assertIn("C-MPA", str(ctx.exception))

class SeedFindErrorPromptTests(TestCase):
    def setUp(self):
        self.lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.topic = Topic.objects.create(
            topic_name_ru="Одномерный массив", programming_language=self.lang,
        )

    def _seed(self, *args):
        import io

        from django.core.management import call_command

        out = io.StringIO()
        call_command(
            "seed_find_error_prompt", "--language", "C-MPA",
            "--topic", "Одномерный массив", *args, stdout=out,
        )
        return out.getvalue()

    def test_creates_prompt_and_is_create_only(self):
        self._seed()
        prompt = Prompt.objects.get(mode="find_error")
        self.assertEqual(prompt.topic, self.topic)
        self.assertIn("__bits", prompt.prompt_text_ru)
        prompt.prompt_text_ru = "изменено в админке"
        prompt.save()

        output = self._seed()
        self.assertIn("Текст не изменён", output)
        prompt.refresh_from_db()
        self.assertEqual(prompt.prompt_text_ru, "изменено в админке")

        self._seed("--force")
        prompt.refresh_from_db()
        self.assertIn("__bits", prompt.prompt_text_ru)

    def test_unknown_topic_lists_candidates(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError) as ctx:
            call_command(
                "seed_find_error_prompt", "--language", "C-MPA", "--topic", "Нет темы",
            )
        self.assertIn("Тема", str(ctx.exception))

class PromptLabRunnerTests(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="labuser", password="x", is_staff=True,
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.group = FindErrorCaseGroup.objects.create(
            dataset="ds", name="Группа", source_ref="ds/Группа",
            programming_language=self.lang, topic_name="Массив",
            statement="Найдите ошибку",
        )
        self.case_exact = FindErrorCase.objects.create(
            group=self.group, name="1", source_ref="ds/Группа/1",
            code="int b[20];", source_hash="h1",
        )
        FindErrorCaseLabel.objects.create(case=self.case_exact, code=3)
        self.case_partial = FindErrorCase.objects.create(
            group=self.group, name="2", source_ref="ds/Группа/2",
            code="int b[20];", source_hash="h2",
        )
        FindErrorCaseLabel.objects.create(case=self.case_partial, code=3)
        FindErrorCaseLabel.objects.create(case=self.case_partial, code=21)

    def _wait(self, run, timeout=8.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            run.refresh_from_db()
            if run.status != PromptLabRun.STATUS_RUNNING:
                return run
            time.sleep(0.05)
        self.fail("Прогон не завершился за отведённое время")

    def test_or_models_allowed_groq_rejected(self):
        """Prompt Lab делит предикат с ARM: OR_* идёт (ради статистики), Groq — нет."""
        from ai.runners.prompt_lab_runner import PromptLabError, _resolve_models

        handlers = {
            "OR_test": {"title": "OpenRouter", "handler": lambda *a: None},
            "Web_DeepSeek": {"title": "Web", "handler": lambda *a: None},
            "Groq_test": {"title": "Groq", "handler": lambda *a: None},
        }
        with patch("ai.runners.prompt_lab_runner.get_runtime_model_handlers",
                   return_value=handlers):
            models = _resolve_models(["OR_test", "Web_DeepSeek", "Groq_test"])
            self.assertEqual(
                [m["key"] for m in models], ["OR_test", "Web_DeepSeek"])
            with self.assertRaises(PromptLabError):
                _resolve_models(["Groq_test"])

    def test_run_records_results_metrics_and_request_log(self):
        from ai.runners.prompt_lab_runner import start_prompt_lab_run

        async def handler(message, client_id):
            self.assertIn("КОДЫ:", message)
            return "Разбор.\nКОДЫ: 3", 5, False, False, 10

        models = [{"key": "Ollama_test", "title": "Test", "handler": handler}]
        with patch("ai.runners.prompt_lab_runner._resolve_models", return_value=models):
            run = start_prompt_lab_run(
                user=self.user,
                case_ids=[self.case_exact.pk, self.case_partial.pk],
                model_keys=["Ollama_test"],
                prompt_id=None,
                ui_language="ru",
                include_eval_suffix=True,
            )
            run = self._wait(run)

        self.assertEqual(run.status, PromptLabRun.STATUS_COMPLETED)
        results = {r.case.name: r for r in run.results.all()}
        self.assertTrue(results["1"].exact_match)
        self.assertEqual(results["1"].parsed_codes, [3])
        self.assertFalse(results["2"].exact_match)
        self.assertEqual(results["2"].missed_codes, [21])
        self.assertEqual(results["2"].recall, 0.5)
        self.assertIn("КОДЫ:", results["1"].message)
        report = run.report
        self.assertEqual(report["models"][0]["exact"], 1)
        self.assertEqual(report["models"][0]["cases"], 2)
        # JSONField отдаёт ключи словаря строками после чтения из БД.
        self.assertEqual(report["models"][0]["per_code"]["21"]["missed"], 1)
        # Частота найденных кодов не зависит от разметки.
        self.assertEqual(report["models"][0]["detected_codes"], {"3": 2})
        # Журнал: ОДНА запись на прогон (как у пакетного решения), а не на
        # пару — пер-ячеечные данные живут в PromptLabResult.
        self.assertEqual(AIRequestLog.objects.count(), 1)
        log = AIRequestLog.objects.first()
        self.assertEqual(log.mode, AIRequestLog.MODE_FIND_ERROR_BATCH)
        self.assertEqual(log.source, AIRequestLog.SOURCE_ARM)
        self.assertEqual(log.lab_run_id, run.run_id)
        self.assertEqual(log.batch_run_id, "")
        self.assertEqual(log.status, AIRequestLog.STATUS_SUCCESS)
        self.assertEqual(log.tokens, 10)
        self.assertEqual(log.tokens_prompt, 20)
        self.assertEqual(log.model_names, ["Test"])

    def test_validation_errors(self):
        from ai.runners.prompt_lab_runner import PromptLabError, start_prompt_lab_run

        with self.assertRaises(PromptLabError):
            start_prompt_lab_run(
                user=self.user, case_ids=[], model_keys=["Ollama_test"],
            )
        with self.assertRaises(PromptLabError):
            start_prompt_lab_run(
                user=self.user, case_ids=[self.case_exact.pk], model_keys=[],
            )

        other = Prompt.objects.create(
            mode="solve", prompt_name_ru="Реши", prompt_text_ru="x",
        )
        with patch("ai.runners.prompt_lab_runner._resolve_models", return_value=[
            {"key": "Ollama_test", "title": "Test", "handler": AsyncMock()},
        ]):
            with self.assertRaises(PromptLabError):
                start_prompt_lab_run(
                    user=self.user, case_ids=[self.case_exact.pk],
                    model_keys=["Ollama_test"], prompt_id=other.pk,
                )

    def test_cancel_orphan_run(self):
        from ai.runners.prompt_lab_runner import cancel_prompt_lab_run

        run = PromptLabRun.objects.create(
            run_id=uuid.uuid4().hex, status=PromptLabRun.STATUS_RUNNING,
            case_count=1, case_ids=[self.case_exact.pk],
        )
        self.assertTrue(cancel_prompt_lab_run(run.run_id))
        run.refresh_from_db()
        self.assertEqual(run.status, PromptLabRun.STATUS_CANCELLED)
        self.assertFalse(cancel_prompt_lab_run(run.run_id))

class PromptLabJournalTests(TestCase):
    """Прогон «Пакетного поиска ошибок» в журнале запросов: одна строка,
    счётчики из PromptLabResult, снапшот со статистикой кодов."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(
            username="labjournal", password="x", is_staff=True, is_superuser=True,
        )
        self.run = PromptLabRun.objects.create(
            run_id=uuid.uuid4().hex,
            user=self.user,
            status=PromptLabRun.STATUS_COMPLETED,
            prompt_name="Поиск",
            run_name="Подпись прогона",
            language_name="C-MPA",
            topic_name="Массив",
            model_titles=["Модель A"],
            case_count=2,
            finished_at=timezone.now(),
            report={"models": [], "overall": {}, "results": 2, "errors": 0},
        )
        PromptLabResult.objects.create(
            run=self.run, case=None, case_ref="ds/1", case_name="1",
            group_name="Группа", model_key="M1", model_title="Модель A",
            status=PromptLabResult.STATUS_OK, exact_match=True,
        )
        PromptLabResult.objects.create(
            run=self.run, case=None, case_ref="ds/2", case_name="2",
            group_name="Группа", model_key="M1", model_title="Модель A",
            status=PromptLabResult.STATUS_ERROR, exact_match=False,
        )
        self.log = AIRequestLog.objects.create(
            user=self.user,
            username=self.user.username,
            source=AIRequestLog.SOURCE_ARM,
            mode=AIRequestLog.MODE_FIND_ERROR_BATCH,
            lab_run_id=self.run.run_id,
            sent_at=timezone.now() - timedelta(seconds=5),
            received_at=timezone.now(),
            status=AIRequestLog.STATUS_SUCCESS,
            model_names=["Модель A"],
            message=f"Prompt lab run {self.run.run_id}",
            prompt_name="Поиск",
        )

    def _request(self, path="/ai/admin/ai/request_logs/", data=None):
        request = self.factory.get(path, data or {})
        request.user = self.user
        return request

    def test_is_lab_run_log(self):
        from ai.admin.request_logs import _is_lab_run_log

        self.assertTrue(_is_lab_run_log(self.log))
        self.log.lab_run_id = ""
        self.assertFalse(_is_lab_run_log(self.log))

    def test_journal_row_uses_run_counters(self):
        from ai.admin.request_logs import build_journal_rows

        entries = build_journal_rows(self._request(), [self.log])
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0]["is_lab"])
        row = entries[0]["row"]
        self.assertEqual(row["lab_run_id"], self.run.run_id)
        self.assertEqual(row["cases_total"], 2)
        self.assertEqual(row["cases_exact"], 1)
        self.assertEqual(row["cases_errors"], 1)
        self.assertEqual(row["model_display"], "Модель A")
        self.assertEqual(row["run_name"], "Подпись прогона")
        self.assertEqual(row["programming_language_name"], "C-MPA")
        self.assertEqual(row["topics_display"], "Массив")
        self.assertIn("/lab-snapshot/", row["snapshot_url"])

    def test_journal_table_renders_lab_row(self):
        """Партиал журнала реально рендерит строку и развёртку лаборатории."""
        from django.core.paginator import Paginator
        from django.template.loader import render_to_string

        from ai.admin.request_logs import build_journal_rows
        from ai.core.constants import MOSCOW_TZ

        entries = build_journal_rows(self._request(), [self.log])
        html = render_to_string("admin/ai/request_logs_table.html", {
            "rows": entries,
            "filters_query": "",
            "moscow_tz": MOSCOW_TZ,
            "page_obj": Paginator([1], 1).get_page(1),
        })
        self.assertIn("ai-lab-row", html)
        self.assertIn("ai-lab-detail", html)
        self.assertIn("lab-snapshot", html)
        self.assertIn("<th title=\"Поиск ошибок: точных / всего кейсов\">Кейсы</th>", html)
        self.assertIn("<th title=\"Пакетное решение: решено / не решено / всего пар\">Пары</th>", html)

    def test_snapshot_returns_report_and_catalog(self):
        from ai.admin.request_logs import admin_lab_snapshot_view

        response = admin_lab_snapshot_view(self._request(), self.log.pk)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertTrue(data["ok"])
        self.assertEqual(data["snapshot"]["run_id"], self.run.run_id)
        # Каталог кодов — из services/find_error_catalog (единственный источник).
        self.assertEqual(data["error_catalog"]["3"], "переменная не инициализирована перед использованием")

    def test_live_counters(self):
        from ai.admin.request_logs import admin_lab_counters_view

        response = admin_lab_counters_view(self._request(
            "/ai/admin/ai/request_logs/lab-counters/",
            {"run_ids": self.run.run_id},
        ))
        data = json.loads(response.content)
        info = data["runs"][self.run.run_id]
        self.assertEqual(info["exact"], 1)
        self.assertEqual(info["errors"], 1)
        self.assertEqual(info["cases_total"], 2)
        self.assertEqual(info["status_display"], "Выполнен")
        self.assertTrue(info["finished"])

    def test_lab_row_supports_pin_and_toggle(self):
        """Прогон поиска ошибок закрепляется тем же ★, что и пакетное решение."""
        from ai.admin.pinned import admin_pinned_run_toggle_view
        from ai.admin.request_logs import build_journal_rows
        from ai.models import AIPinnedBatchRun

        entries = build_journal_rows(self._request(), [self.log])
        row = entries[0]["row"]
        self.assertTrue(row["is_own"])
        self.assertFalse(row["pinned"])
        self.assertIn(f"/{self.log.pk}/pin/", row["pin_url"])

        request = self.factory.post(f"/ai/admin/ai/request_logs/{self.log.pk}/pin/")
        request.user = self.user
        response = admin_pinned_run_toggle_view(request, self.log.pk)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)["pinned"])
        self.assertTrue(
            AIPinnedBatchRun.objects.filter(user=self.user, log=self.log).exists()
        )

        entries = build_journal_rows(self._request(), [self.log])
        self.assertTrue(entries[0]["row"]["pinned"])

        # Повторный ★ снимает закрепление.
        response = admin_pinned_run_toggle_view(request, self.log.pk)
        self.assertFalse(json.loads(response.content)["pinned"])
        self.assertFalse(
            AIPinnedBatchRun.objects.filter(user=self.user, log=self.log).exists()
        )

    def test_running_lab_run_cannot_be_pinned(self):
        from ai.admin.pinned import admin_pinned_run_toggle_view

        self.run.status = PromptLabRun.STATUS_RUNNING
        self.run.save(update_fields=["status"])
        request = self.factory.post(f"/ai/admin/ai/request_logs/{self.log.pk}/pin/")
        request.user = self.user
        response = admin_pinned_run_toggle_view(request, self.log.pk)
        self.assertEqual(response.status_code, 400)
        self.assertIn("выполняется", json.loads(response.content)["message"])

    def test_pinned_page_renders_lab_row(self):
        from ai.admin.pinned import admin_pinned_runs_view
        from ai.models import AIPinnedBatchRun

        from django.contrib.sessions.backends.db import SessionStore

        AIPinnedBatchRun.objects.create(user=self.user, log=self.log)
        request = self.factory.get("/ai/admin/pinned-runs/")
        request.user = self.user
        request.session = SessionStore()
        response = admin_pinned_runs_view(request)
        response.render()
        html = response.content.decode()
        self.assertIn("ai-lab-row", html)
        self.assertIn("ai-lab-detail", html)
        self.assertIn("Избранное", html)

class PromptLabBaselineTests(TestCase):
    """Предполётная проверка: программа проходит DL → модель не вызывается."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="labbaseline", password="x", is_staff=True,
        )
        self.language = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.group = FindErrorCaseGroup.objects.create(
            dataset="baseline", name="Задача", source_ref="baseline/task",
            programming_language=self.language, statement="Условие",
            file_extension=".mpc", dl_node_id=123, dl_course_id=1450,
        )
        self.case = FindErrorCase.objects.create(
            group=self.group, name="1", source_ref="baseline/task/1",
            code="int a;\nvoid main() {}\n", labels_status="known",
        )

    def test_passed_baseline_skips_model(self):
        from unittest.mock import AsyncMock, patch

        from ai.runners.prompt_lab_runner import _run_cell

        run = PromptLabRun.objects.create(
            run_id="run-baseline", status=PromptLabRun.STATUS_RUNNING,
            case_count=1, case_ids=[self.case.pk],
            model_keys=["M"], model_titles=["M"],
            pipeline=PromptLabRun.PIPELINE_DETECT,
        )
        handler = AsyncMock(side_effect=AssertionError("модель не должна вызываться"))
        model = {"key": "M", "title": "M", "handler": handler}
        with patch(
            "ai.runners.prompt_lab_runner._test_solution_on_dl",
            return_value={"verdict": "solved", "comment": "Все тесты пройдены"},
        ):
            _run_cell(
                run=run, run_id=run.run_id, case=self.case, model=model,
                models=[model], fixer_mode=PromptLabRun.FIXER_SAME,
                fixer_model=None, prompt_id=None, session_id="SID",
            )
        handler.assert_not_called()
        result = PromptLabResult.objects.get(run=run, model_key="M")
        self.assertEqual(result.metrics_status, PromptLabResult.METRICS_INVALID)
        self.assertEqual(result.baseline_status, "passed")
        self.case.refresh_from_db()
        self.assertEqual(self.case.baseline_status, "passed")

    def test_build_report_counts_invalid_separately(self):
        from ai.runners.prompt_lab_runner import _build_report

        run = PromptLabRun.objects.create(
            run_id="run-invalid-report", status=PromptLabRun.STATUS_COMPLETED,
            case_count=1, model_keys=["M"], model_titles=["M"],
        )
        PromptLabResult.objects.create(
            run=run, case=self.case, case_ref=self.case.source_ref,
            case_name="1", group_name="Задача", model_key="M", model_title="M",
            status=PromptLabResult.STATUS_OK,
            metrics_status=PromptLabResult.METRICS_INVALID,
            baseline_status="passed",
        )
        report = _build_report(run)
        self.assertEqual(report["overall"]["invalid"], 1)
        self.assertEqual(report["overall"]["scored"], 0)
        self.assertEqual(report["overall"]["unscored"], 0)
        self.assertEqual(report["models"][0]["invalid"], 1)

    def test_build_report_unscored_has_no_detection_metrics(self):
        """Без разметки detection-метрики — None, а не 1.0/0; DL-метрики есть."""
        from ai.runners.prompt_lab_runner import _build_report

        run = PromptLabRun.objects.create(
            run_id="run-unscored-report", status=PromptLabRun.STATUS_COMPLETED,
            case_count=1, model_keys=["M"], model_titles=["M"],
        )
        PromptLabResult.objects.create(
            run=run, case=self.case, case_ref=self.case.source_ref,
            case_name="1", group_name="Задача", model_key="M", model_title="M",
            status=PromptLabResult.STATUS_OK,
            metrics_status="unscored", labels_status="unknown",
            baseline_status="failed", dl_status="passed", dl_attempts=1,
        )
        report = _build_report(run)
        model = report["models"][0]
        self.assertEqual(model["total_cases"], 1)
        self.assertEqual(model["cases"], 0)
        self.assertIsNone(model["precision"])
        self.assertIsNone(model["recall"])
        self.assertIsNone(model["f1"])
        self.assertIsNone(model["exact_rate"])
        self.assertIsNone(model["exact"])
        # DL-проверка не зависит от разметки и продолжает считаться.
        self.assertEqual(model["repair"]["pass_at_1"], 1.0)

class PromptLabAdminTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        # Вью лаборатории проверяют права сами (can_access_prompt_lab), поэтому
        # зовём их напрямую: admin_view дополнительно требует external id и
        # «свежую» сессию, которых у RequestFactory-теста нет.
        self.factory = RequestFactory()
        self.staff = get_user_model().objects.create_user(
            username="labstaff", password="x", is_staff=True,
        )

    def _call(self, user, view, method="get", path="/ai/admin/prompts/lab/",
              data=None, content_type=None):
        request = self._admin_request(
            user, method=method, path=path, data=data, content_type=content_type,
        )
        return view(request)

    def test_page_requires_access(self):
        from ai.admin.prompt_lab import admin_prompt_lab_view

        response = self._call(AnonymousUser(), admin_prompt_lab_view)
        self.assertEqual(response.status_code, 403)
        response = self._call(self.staff, admin_prompt_lab_view)
        self.assertEqual(response.status_code, 200)

    def test_key_grants_access_to_non_staff(self):
        from ai.admin.prompt_lab import admin_prompt_lab_view
        from ai.models import AIAccessGroup, AIAdminGroupPermission

        user = get_user_model().objects.create_user(username="labpd", password="x")
        perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.prompt_lab", defaults={"label": "Лаборатория", "section": "page"},
        )
        admin_perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.admin", defaults={"label": "Админка", "section": "page"},
        )
        group = AIAccessGroup.objects.create(name="Тестовая лаборатория")
        group.permissions.add(perm, admin_perm)
        group.users.add(user)
        response = self._call(user, admin_prompt_lab_view)
        self.assertEqual(response.status_code, 200)

    def test_css_follows_admin_theme(self):
        """Лаборатория не хардкодит светлые цвета: иначе тёмная тема белая."""
        from pathlib import Path
        from django.conf import settings
        from django.template.loader import get_template

        source = get_template(
            "admin/ai/prompt_lab.html",
        ).template.source
        self.assertIn("prompt_lab/index.css' %}?v=9", source)
        css = (
            Path(settings.BASE_DIR) / "static/admin/ai/prompt_lab/index.css"
        ).read_text(encoding="utf-8")
        self.assertIn("var(--body-bg)", css)
        self.assertIn("var(--darkened-bg)", css)
        for hardcoded in ("#fff", "#ffffff", "#ddd", "#f6f6f6"):
            self.assertNotIn(hardcoded, css.lower())

    def test_page_has_task_and_program_steps(self):
        """Страница разделена на выбор задач и выбор программ; язык — из БД,
        ручного поля расширения и старого импорта больше нет."""
        from ai.admin.prompt_lab import admin_prompt_lab_view

        response = self._call(self.staff, admin_prompt_lab_view)
        response.render()
        html = response.content.decode()
        self.assertIn("labLanguage", html)
        self.assertIn("labTaskLoadTreeBtn", html)
        self.assertIn("labConfirmTasksBtn", html)
        self.assertIn("labProgramsDlFetchBtn", html)
        self.assertIn("labConfirmProgramsBtn", html)
        self.assertIn("labRunName", html)
        self.assertIn("data-tasks-dl-url", html)
        self.assertIn("Ошибки (шт.)", html)
        self.assertIn("Проверка DL", html)
        self.assertNotIn("labOnlyProblems", html)
        self.assertNotIn("labPipeline", html)
        self.assertIn("data-programs-db-url", html)
        self.assertNotIn("labApiExtension", html)
        self.assertNotIn("labUiLanguage", html)
        self.assertNotIn("labEvalSuffix", html)
        self.assertNotIn("labApiFolder", html)
        self.assertNotIn("labApiNodes", html)

    def test_start_forces_russian_and_eval_suffix(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from ai.admin.prompt_lab import admin_prompt_lab_start_view

        with patch("ai.admin.prompt_lab.start_prompt_lab_run") as start:
            start.return_value = SimpleNamespace(run_id="run-forced")
            response = self._call(
                self.staff, admin_prompt_lab_start_view,
                method="post", path="/ai/admin/prompts/lab/start/",
                data=json.dumps({
                    "case_ids": [1], "model_keys": ["M"],
                    "run_name": "Мой прогон",
                    "ui_language": "en", "include_eval_suffix": False,
                }),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        kwargs = start.call_args.kwargs
        self.assertEqual(kwargs["ui_language"], "ru")
        self.assertTrue(kwargs["include_eval_suffix"])
        self.assertEqual(kwargs["run_name"], "Мой прогон")
        self.assertEqual(kwargs["pipeline"], PromptLabRun.PIPELINE_DETECT_REPAIR_TEST)

    def _zip_upload(self, files, name="dataset.zip"):
        import io
        import zipfile
        from django.core.files.uploadedfile import SimpleUploadedFile

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for path, content in files:
                archive.writestr(path, content)
        return SimpleUploadedFile(
            name, buffer.getvalue(), content_type="application/zip",
        )

    def test_tasks_archive_inspect_and_import(self):
        from ai.admin.prompt_lab_selection import (
            admin_lab_tasks_archive_import_view,
            admin_lab_tasks_archive_inspect_view,
        )

        language = ProgrammingLanguage.objects.create(language_name="Pascal")
        upload = self._zip_upload([
            ("tasks/task1.txt",
             "https://dl.gsu.by/task.jsp?nid=123&cid=1450\nНайдите ошибку"),
            ("tasks/task1/bad.pas", "program x; begin end."),
            ("tasks/task2.txt", "nid=124&cid=1450\nВторое условие"),
        ])
        response = self._call(
            self.staff, admin_lab_tasks_archive_inspect_view,
            method="post", path="/ai/admin/prompts/lab/tasks/archive/inspect/",
            data={"archive": upload},
        )
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload["counts"]["tasks"], 2)
        self.assertTrue(payload["token"])

        response = self._call(
            self.staff, admin_lab_tasks_archive_import_view,
            method="post", path="/ai/admin/prompts/lab/tasks/archive/import/",
            data=json.dumps({
                "token": payload["token"],
                "paths": ["tasks/task1.txt"],
                "language_id": language.pk,
            }),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(len(data["groups"]), 1)
        group = FindErrorCaseGroup.objects.get(pk=data["groups"][0]["id"])
        self.assertEqual(group.dl_node_id, 123)
        self.assertEqual(group.dl_course_id, 1450)
        self.assertEqual(group.programming_language_id, language.pk)
        self.assertEqual(group.file_extension, ".pas")
        self.assertIn("Найдите ошибку", group.statement)
        self.assertFalse(group.cases.exists())

    def test_archive_token_is_bound_to_user(self):
        from ai.admin.prompt_lab_selection import (
            admin_lab_tasks_archive_import_view,
            admin_lab_tasks_archive_inspect_view,
        )

        language = ProgrammingLanguage.objects.create(language_name="Pascal")
        other = get_user_model().objects.create_user(
            username="labother", password="x", is_staff=True,
        )
        upload = self._zip_upload([
            ("t.txt", "nid=1&cid=1450\nУсловие"),
        ])
        response = self._call(
            self.staff, admin_lab_tasks_archive_inspect_view,
            method="post", path="/ai/admin/prompts/lab/tasks/archive/inspect/",
            data={"archive": upload},
        )
        token = json.loads(response.content)["token"]
        response = self._call(
            other, admin_lab_tasks_archive_import_view,
            method="post", path="/ai/admin/prompts/lab/tasks/archive/import/",
            data=json.dumps({
                "token": token, "paths": ["t.txt"],
                "language_id": language.pk,
            }),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(FindErrorCaseGroup.objects.filter(source_ref__contains="t.txt").exists())

    def test_tasks_dl_import_creates_groups_without_cases(self):
        from unittest.mock import patch

        from ai.admin.prompt_lab_selection import admin_lab_tasks_dl_view

        language = ProgrammingLanguage.objects.create(language_name="C-MPA")
        with patch("ai.integrations.dl_api_client.fetch_task_info", return_value={
            "name": "Задача DL", "statement": "Условие", "taskId": 55,
        }):
            response = self._call(
                self.staff, admin_lab_tasks_dl_view,
                method="post", path="/ai/admin/prompts/lab/tasks/dl/",
                data=json.dumps({
                    "session_id": "SID", "course_id": 1450,
                    "node_ids": [777], "language_id": language.pk,
                }),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(len(data["groups"]), 1)
        group = FindErrorCaseGroup.objects.get(pk=data["groups"][0]["id"])
        self.assertEqual(group.dl_node_id, 777)
        self.assertEqual(group.dl_task_id, 55)
        self.assertFalse(group.cases.exists())

    def test_db_task_and_program_search(self):
        from ai.admin.prompt_lab_selection import (
            admin_lab_programs_db_view,
            admin_lab_tasks_db_view,
        )

        language = ProgrammingLanguage.objects.create(language_name="C-MPA")
        group = FindErrorCaseGroup.objects.create(
            dataset="search_ds", name="Задача поиска", source_ref="search_ds/1",
            programming_language=language, statement="Условие",
        )
        case = FindErrorCase.objects.create(
            group=group, name="bad", source_ref="search_ds/1/bad",
            code="int a;", status=FindErrorCase.STATUS_READY,
        )
        response = self._call(
            self.staff, admin_lab_tasks_db_view,
            method="post", path="/ai/admin/prompts/lab/tasks/db/",
            data=json.dumps({"language_id": language.pk, "query": "поиска"}),
            content_type="application/json",
        )
        payload = json.loads(response.content)
        self.assertEqual([item["id"] for item in payload["groups"]], [group.pk])

        response = self._call(
            self.staff, admin_lab_programs_db_view,
            method="post", path="/ai/admin/prompts/lab/programs/db/",
            data=json.dumps({"group_ids": [group.pk], "query": "bad"}),
            content_type="application/json",
        )
        payload = json.loads(response.content)
        self.assertEqual([item["id"] for item in payload["cases"]], [case.pk])

    def test_programs_archive_inspect_and_import(self):
        from ai.admin.prompt_lab_selection import (
            admin_lab_programs_archive_import_view,
            admin_lab_programs_archive_inspect_view,
        )

        language = ProgrammingLanguage.objects.create(language_name="Pascal")
        group = FindErrorCaseGroup.objects.create(
            dataset="archprog", name="task1", source_ref="archprog/task1",
            programming_language=language, dl_node_id=123, dl_course_id=1450,
        )
        upload = self._zip_upload([
            ("programs/task1/bad.pas", "program x; begin end."),
        ])
        response = self._call(
            self.staff, admin_lab_programs_archive_inspect_view,
            method="post", path="/ai/admin/prompts/lab/programs/archive/inspect/",
            data={
                "archive": upload,
                "extension": ".pas",
                "group_ids": json.dumps([group.pk]),
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload["counts"]["files"], 1)
        self.assertTrue(payload["token"])

        response = self._call(
            self.staff, admin_lab_programs_archive_import_view,
            method="post", path="/ai/admin/prompts/lab/programs/archive/import/",
            data=json.dumps({
                "token": payload["token"],
                "selections": [{
                    "path": "programs/task1/bad.pas",
                    "group_id": group.pk,
                }],
                "language_id": language.pk,
            }),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(len(data["cases"]), 1)
        case = FindErrorCase.objects.get(pk=data["cases"][0]["id"])
        self.assertEqual(case.group_id, group.pk)
        self.assertIn("program x", case.code)

    def test_programs_dl_fetch_and_import(self):
        from unittest.mock import patch

        from ai.admin.prompt_lab_selection import (
            admin_lab_programs_dl_fetch_view,
            admin_lab_programs_dl_import_view,
        )

        language = ProgrammingLanguage.objects.create(language_name="C-MPA")
        group = FindErrorCaseGroup.objects.create(
            dataset="dlprog", name="Задача", source_ref="dlprog/1",
            programming_language=language, dl_node_id=123, dl_course_id=1450,
        )
        solutions = {"solutions": [
            {"code": "int bad;", "isCorrect": False, "queueId": 9},
            {"code": "int bad2;", "isCorrect": False, "queueId": 10},
        ]}
        with patch("ai.integrations.dl_api_client.get_solutions_from_dl", return_value=solutions):
            response = self._call(
                self.staff, admin_lab_programs_dl_fetch_view,
                method="post", path="/ai/admin/prompts/lab/programs/dl/fetch/",
                data=json.dumps({
                    "session_id": "SID", "group_ids": [group.pk],
                    "extension": ".mpc",
                }),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(len(payload["programs"]), 2)
        program = payload["programs"][0]

        with patch("ai.services.find_error_import._api_reference",
                   return_value=("", "")):
            response = self._call(
                self.staff, admin_lab_programs_dl_import_view,
                method="post", path="/ai/admin/prompts/lab/programs/dl/import/",
                data=json.dumps({
                    "session_id": "SID", "language_id": language.pk,
                    "programs": [program],
                }),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(len(data["cases"]), 1)
        self.assertTrue(FindErrorCase.objects.filter(group=group).exists())

    def test_load_tree_endpoint(self):
        from unittest.mock import patch

        from ai.admin.prompt_lab import admin_prompt_lab_load_tree_view

        tree = {"tree": [{"nodeId": 7, "name": "Задача", "isFolder": False}],
                "task_count": 1, "stale": False}
        with patch("ai.admin.prompt_lab.load_course_tree", return_value=tree):
            response = self._call(
                self.staff, admin_prompt_lab_load_tree_view,
                method="post", path="/ai/admin/prompts/lab/tree/",
                data=json.dumps({"course_id": 1450}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["task_count"], 1)
        self.assertEqual(payload["tree"][0]["nodeId"], 7)

    def test_status_and_export(self):
        from ai.admin.prompt_lab import (
            admin_prompt_lab_export_view,
            admin_prompt_lab_result_body_view,
            admin_prompt_lab_status_view,
        )

        run = PromptLabRun.objects.create(
            run_id="run-export-1", status=PromptLabRun.STATUS_COMPLETED,
            case_count=1, case_ids=[], model_keys=["Ollama_test"],
            model_titles=["Test"], prompt_name="P",
        )
        group = FindErrorCaseGroup.objects.create(
            dataset="ds", name="Группа", source_ref="ds/Группа",
        )
        case = FindErrorCase.objects.create(
            group=group, name="1", source_ref="ds/Группа/1", code="x", source_hash="h",
        )
        result = PromptLabResult.objects.create(
            run=run, case=case, case_ref=case.source_ref, case_name="1",
            group_name="Группа", model_key="Ollama_test", model_title="Test",
            status=PromptLabResult.STATUS_OK, parsed_codes=[3],
            expected_codes=[3], matched_codes=[3], exact_match=True,
            precision=1.0, recall=1.0, f1=1.0,
            raw_response="Разбор.\nКОДЫ: 3",
        )
        response = self._call(
            self.staff, admin_prompt_lab_status_view,
            path="/ai/admin/prompts/lab/status/?run_id=run-export-1",
        )
        self.assertEqual(response.status_code, 200)
        snapshot = json.loads(response.content)["snapshot"]
        self.assertTrue(snapshot["results"][0]["exact_match"])

        response = self._call(
            self.staff, admin_prompt_lab_export_view,
            path="/ai/admin/prompts/lab/export/?run_id=run-export-1",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("Ожидаемые коды", response.content.decode("utf-8-sig"))

        response = admin_prompt_lab_result_body_view(
            self._admin_request(
                self.staff, path=f"/ai/admin/prompts/lab/result/{result.pk}/body/",
            ),
            result.pk,
        )
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)["result"]
        self.assertEqual(body["parsed_codes"], [3])
        self.assertIn("КОДЫ: 3", body["raw_response"])

class FindErrorCaseAdminTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.staff = get_user_model().objects.create_user(
            username="fe_staff", password="x", is_staff=True,
        )
        self.group = FindErrorCaseGroup.objects.create(
            dataset="ds", name="Группа", source_ref="ds/Группа",
            dl_node_id=123, dl_course_id=9, statement="Старое условие",
        )

    def _request(self, user):
        request = self.factory.get("/ai/admin/ai/finderrorcase/")
        request.user = user
        return request

    def test_access_staff_and_key_holder(self):
        from ai.admin.find_error_cases import FindErrorCaseAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import AIAccessGroup, AIAdminGroupPermission

        admin_obj = FindErrorCaseAdmin(FindErrorCase, ai_admin_site)
        self.assertTrue(admin_obj.has_view_permission(self._request(self.staff)))
        self.assertFalse(admin_obj.has_view_permission(self._request(AnonymousUser())))

        user = get_user_model().objects.create_user(username="fe_pd", password="x")
        perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.prompt_lab", defaults={"label": "Лаборатория", "section": "page"},
        )
        group, _ = AIAccessGroup.objects.get_or_create(name="Тестовая база ошибок")
        group.permissions.add(perm)
        group.users.add(user)
        self.assertTrue(admin_obj.has_view_permission(self._request(user)))
        # Контент-владелец не удаляет историю — удаление только staff/superuser.
        self.assertFalse(admin_obj.has_delete_permission(self._request(user)))
        self.assertTrue(admin_obj.has_delete_permission(self._request(self.staff)))

    def test_inline_code_choices_from_catalog(self):
        from ai.admin.find_error_cases import FindErrorCaseLabelInline
        from ai.admin.site import ai_admin_site

        inline = FindErrorCaseLabelInline(FindErrorCase, ai_admin_site)
        field = inline.formfield_for_dbfield(
            FindErrorCaseLabel._meta.get_field("code"), self._request(self.staff),
        )
        values = [value for value, _label in field.widget.choices]
        self.assertIn(3, values)
        self.assertIn(22, values)
        self.assertNotIn(19, values)

    def test_add_forms_hide_import_fields(self):
        from ai.admin.find_error_cases import FindErrorCaseAdmin, FindErrorCaseGroupAdmin
        from ai.admin.site import ai_admin_site

        group_admin = FindErrorCaseGroupAdmin(FindErrorCaseGroup, ai_admin_site)
        group_fields = [
            name for _title, options in group_admin.get_fieldsets(self._request(self.staff))
            for name in options["fields"]
        ]
        self.assertIn("dl_node_id", group_fields)
        self.assertIn("statement", group_fields)
        for hidden in ("dataset", "source_ref", "statement_source", "statement_updated_at"):
            self.assertNotIn(hidden, group_fields)

        case_admin = FindErrorCaseAdmin(FindErrorCase, ai_admin_site)
        case_fields = [
            name for _title, options in case_admin.get_fieldsets(self._request(self.staff))
            for name in options["fields"]
        ]
        self.assertIn("group", case_fields)
        self.assertIn("code", case_fields)
        for hidden in ("source_ref", "source_hash", "notes"):
            self.assertNotIn(hidden, case_fields)

        # И сами ModelForm'ы добавления не тянут технические поля импорта.
        group_admin = FindErrorCaseGroupAdmin(FindErrorCaseGroup, ai_admin_site)
        group_form = group_admin.get_form(self._request(self.staff), None)
        self.assertNotIn("source_ref", group_form.base_fields)
        self.assertNotIn("dataset", group_form.base_fields)
        self.assertIn("dl_node_id", group_form.base_fields)
        case_admin = FindErrorCaseAdmin(FindErrorCase, ai_admin_site)
        case_form = case_admin.get_form(self._request(self.staff), None)
        self.assertNotIn("source_ref", case_form.base_fields)
        self.assertIn("code", case_form.base_fields)

    def test_manual_group_gets_auto_source_fields(self):
        from ai.admin.find_error_cases import FindErrorCaseGroupAdmin
        from ai.admin.site import ai_admin_site

        admin_obj = FindErrorCaseGroupAdmin(FindErrorCaseGroup, ai_admin_site)
        group = FindErrorCaseGroup(name="Новая задача", statement="Условие руками")
        admin_obj.save_model(
            self._request(self.staff), group, SimpleNamespace(initial={}), change=False,
        )
        group.refresh_from_db()
        self.assertEqual(group.dataset, "manual")
        self.assertEqual(group.source_ref, "manual/Новая задача")
        self.assertEqual(group.statement_source, "manual")
        self.assertIsNotNone(group.statement_updated_at)

        # Коллизия ссылки (модель запрещает одинаковые dataset+name, поэтому
        # занимаем ссылку записью с другим именем) — получаем суффикс.
        FindErrorCaseGroup.objects.create(
            dataset="manual", name="Другая", source_ref="manual/Ещё задача",
        )
        twin = FindErrorCaseGroup(name="Ещё задача")
        admin_obj.save_model(
            self._request(self.staff), twin, SimpleNamespace(initial={}), change=False,
        )
        twin.refresh_from_db()
        self.assertEqual(twin.source_ref, "manual/Ещё задача (2)")

    def test_manual_case_gets_auto_source_ref(self):
        from ai.admin.find_error_cases import FindErrorCaseAdmin
        from ai.admin.site import ai_admin_site

        admin_obj = FindErrorCaseAdmin(FindErrorCase, ai_admin_site)
        case = FindErrorCase(group=self.group, name="1", code="void main() {}")
        admin_obj.save_model(
            self._request(self.staff), case, SimpleNamespace(initial={}), change=False,
        )
        case.refresh_from_db()
        self.assertEqual(case.source_ref, "ds/Группа/1")
        self.assertEqual(case.created_by, self.staff)

    def test_fetch_statement_updates_group(self):
        from unittest.mock import patch

        from ai.admin.find_error_cases import _fetch_statement_for_group

        with patch(
            "ai.admin.find_error_cases.resolve_dl_session_id", return_value="DLSID",
        ), patch(
            "ai.admin.find_error_cases.fetch_task_info",
            return_value={"statement": " Новое условие "},
        ):
            ok, message = _fetch_statement_for_group(self.group, self._request(self.staff))
        self.assertTrue(ok)
        self.assertIn("обновлено", message)
        self.group.refresh_from_db()
        self.assertEqual(self.group.statement, "Новое условие")
        self.assertEqual(self.group.statement_source, "dl")

    def test_fetch_statement_without_session_raises(self):
        from unittest.mock import patch

        from ai.admin.find_error_cases import _fetch_statement_for_group
        from ai.integrations.dl_api_client import DLApiError

        with patch("ai.admin.find_error_cases.resolve_dl_session_id", return_value=""):
            with self.assertRaises(DLApiError):
                _fetch_statement_for_group(self.group, self._request(self.staff))

class FindErrorPromptDocsTests(SimpleTestCase):
    def test_chapter_registered_and_readable(self):
        from ai.services.docs import get_chapter, read_chapter_markdown

        chapter = get_chapter("find-error-prompt")
        self.assertIsNotNone(chapter)
        self.assertEqual(chapter.min_role, "prompt_developer")
        document = read_chapter_markdown("find-error-prompt")
        self.assertIn("КОДЫ", document["text"])
        self.assertIn("Пакетный поиск ошибок", document["text"])

class FindErrorArchiveImportTests(TestCase):
    """ZIP-импорт базы «В чём ошибка?»: форматы A/B и защита распаковки."""

    def _upload(self, files, name="dataset.zip"):
        import io
        import zipfile
        from django.core.files.uploadedfile import SimpleUploadedFile

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for path, content in files:
                archive.writestr(path, content)
        return SimpleUploadedFile(
            name, buffer.getvalue(), content_type="application/zip",
        )

    def test_import_labeled_archive_with_reference(self):
        from ai.services.find_error_import import import_archive

        upload = self._upload([
            ("task/info.txt", "Найти ошибки"),
            ("task/correct.mpc", "int __bits(8) a[20];\nvoid main() {}\n"),
            ("task/1/1.mpc", "int a;\nvoid main() {}\n"),
            ("task/1/error_3.txt", "Переменная не инициализирована."),
        ])
        batch = import_archive(uploaded_file=upload, user=None, dataset_key="ds")
        self.assertEqual(batch.status, batch.STATUS_READY)
        self.assertEqual(batch.counts["cases"], 1)
        self.assertEqual(batch.counts["labeled_cases"], 1)
        self.assertEqual(batch.counts["groups_with_reference"], 1)
        group = FindErrorCaseGroup.objects.get(source_ref="ds/task")
        self.assertEqual(group.reference_source, "archive")
        self.assertIn("int __bits(8)", group.reference_code)
        case = FindErrorCase.objects.get(source_ref="ds/task/1")
        self.assertEqual(case.labels_status, "known")
        self.assertEqual([label.code for label in case.labels.all()], [3])

    def test_unlabeled_archive_marks_labels_unknown(self):
        from ai.services.find_error_import import import_archive

        upload = self._upload([
            ("task/info.txt", "Условие"),
            ("task/a.mpc", "int a;\n"),
            ("task/b.mpc", "int b;\n"),
        ])
        batch = import_archive(uploaded_file=upload, user=None, dataset_key="ds2")
        self.assertEqual(batch.counts["cases"], 2)
        self.assertEqual(batch.counts["labeled_cases"], 0)
        cases = FindErrorCase.objects.filter(group__dataset="ds2")
        self.assertEqual(cases.count(), 2)
        self.assertTrue(all(case.labels_status == "unknown" for case in cases))

    def test_unknown_error_code_is_added_to_catalog(self):
        from django.core.cache import cache

        from ai.models import FindErrorCode
        from ai.services.find_error_catalog import CATALOG_CACHE_KEY
        from ai.services.find_error_import import import_archive

        cache.delete(CATALOG_CACHE_KEY)
        FindErrorCode.objects.filter(code=99).delete()
        upload = self._upload([
            ("task/info.txt", "Условие"),
            ("task/1/1.mpc", "int a;"),
            ("task/1/error_99.txt", "Новая ошибка из датасета"),
        ])
        batch = import_archive(uploaded_file=upload, user=None, dataset_key="ds99")
        self.assertEqual(batch.counts["labeled_cases"], 1)
        extra = FindErrorCode.objects.get(code=99)
        self.assertEqual(extra.label, "Новая ошибка из датасета")
        case = FindErrorCase.objects.get(source_ref="ds99/task/1")
        self.assertEqual([label.code for label in case.labels.all()], [99])
        FindErrorCode.objects.filter(code=99).delete()
        cache.delete(CATALOG_CACHE_KEY)

    def test_zip_slip_rejected(self):
        from ai.services.find_error_import import (
            FindErrorImportError,
            import_archive,
        )

        upload = self._upload([("../evil.txt", "x")])
        with self.assertRaises(FindErrorImportError):
            import_archive(uploaded_file=upload, user=None, dataset_key="ds3")

    def test_service_files_like_pycache_are_skipped(self):
        from ai.services.find_error_import import import_archive

        upload = self._upload([
            ("task/info.txt", "Условие"),
            ("task/a.mpc", "int a;\n"),
            ("task/__pycache__/reencode.cpython-313.pyc", "\x00\x01"),
            (".DS_Store", "\x00\x01"),
            (".gitignore", "__pycache__/"),
        ])
        batch = import_archive(uploaded_file=upload, user=None, dataset_key="ds-ignored")
        self.assertEqual(batch.status, batch.STATUS_READY)
        self.assertEqual(batch.counts["cases"], 1)

    def test_unsupported_file_rejected(self):
        from ai.services.find_error_import import (
            FindErrorImportError,
            import_archive,
        )

        upload = self._upload([("task/a.exe", "MZ")])
        with self.assertRaises(FindErrorImportError):
            import_archive(uploaded_file=upload, user=None, dataset_key="ds4")

    def test_symlink_rejected(self):
        import io
        import zipfile
        from django.core.files.uploadedfile import SimpleUploadedFile
        from ai.services.find_error_import import (
            FindErrorImportError,
            import_archive,
        )

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            info = zipfile.ZipInfo("task/link.mpc")
            info.external_attr = (0o120777 << 16)
            archive.writestr(info, "target")
        upload = SimpleUploadedFile(
            "bad.zip", buffer.getvalue(), content_type="application/zip",
        )
        with self.assertRaises(FindErrorImportError):
            import_archive(uploaded_file=upload, user=None, dataset_key="ds5")

    def test_import_labeled_asm_archive(self):
        """Одношаговый ZIP-импорт понимает .i86 и сохраняет error_N.txt."""
        from ai.services.find_error_import import import_archive

        upload = self._upload([
            ("task/info.txt", "Найти ошибки"),
            ("task/correct.i86", "mov ax, 1\nret\n"),
            ("task/1/1.i86", "mov ax, 2\nret\n"),
            ("task/1/error_3.txt", "Неверный регистр."),
        ])
        batch = import_archive(uploaded_file=upload, user=None, dataset_key="ds-asm")
        self.assertEqual(batch.status, batch.STATUS_READY)
        self.assertEqual(batch.counts["cases"], 1)
        self.assertEqual(batch.counts["labeled_cases"], 1)
        group = FindErrorCaseGroup.objects.get(source_ref="ds-asm/task")
        self.assertEqual(group.file_extension, ".i86")
        self.assertIn("mov ax, 1", group.reference_code)
        case = FindErrorCase.objects.get(source_ref="ds-asm/task/1")
        self.assertEqual(case.labels_status, "known")
        self.assertEqual([label.code for label in case.labels.all()], [3])

    def test_two_step_programs_import_keeps_labels_and_language(self):
        """Двухшаговый импорт ZIP-программ не теряет error_N.txt и язык."""
        from ai.services.find_error_selection import (
            import_selected_archive_programs,
            inspect_archive,
        )

        language = ProgrammingLanguage.objects.create(language_name="Ассемблер i86")
        group = FindErrorCaseGroup.objects.create(
            dataset="asm2", name="task", source_ref="asm2/task",
            programming_language=language, file_extension=".mpc",
        )
        upload = self._upload([
            ("task/1/1.i86", "mov ax, 2\nret\n"),
            ("task/1/error_3.txt", "Неверный регистр."),
            ("task/correct.i86", "mov ax, 1\nret\n"),
        ])
        inspected = inspect_archive(
            uploaded_file=upload, user=None, mode="programs",
            extension=".i86", groups=[group],
        )
        import_selected_archive_programs(
            token=inspected["token"], user=None,
            selections=[{"path": "task/1/1.i86", "group_id": group.pk}],
            language_id=language.pk,
        )
        group.refresh_from_db()
        self.assertEqual(group.file_extension, ".i86")
        self.assertEqual(group.programming_language_id, language.pk)
        self.assertIn("mov ax, 1", group.reference_code)
        case = FindErrorCase.objects.get(
            group=group, source_ref__endswith="/archive/task/1/1.i86",
        )
        self.assertEqual(case.labels_status, "known")
        self.assertEqual([label.code for label in case.labels.all()], [3])

    def test_second_language_does_not_overwrite_existing_group(self):
        """C-MPA и ASM одной DL-задачи не перезаписывают друг друга."""
        from ai.services.find_error_selection import _group_for_language

        asm = ProgrammingLanguage.objects.create(language_name="Ассемблер i86")
        cmpa = ProgrammingLanguage.objects.create(language_name="C-MPA")
        group = FindErrorCaseGroup.objects.create(
            dataset="mix", name="task", source_ref="mix/task",
            programming_language=asm, file_extension=".i86",
            reference_code="mov ax, 9\nret", reference_source="archive",
        )
        FindErrorCase.objects.create(
            group=group, name="1", source_ref="mix/task/1", code="mov ax, 1",
        )
        scoped = _group_for_language(group, cmpa, ".mpc")
        self.assertNotEqual(scoped.pk, group.pk)
        self.assertEqual(scoped.programming_language_id, cmpa.pk)
        self.assertEqual(scoped.file_extension, ".mpc")
        # Эталон другого языка не копируется (для .i86 нужен correct.i86).
        self.assertEqual(scoped.reference_code, "")
        group.refresh_from_db()
        self.assertEqual(group.programming_language_id, asm.pk)
        self.assertEqual(group.file_extension, ".i86")

class FindErrorPipelineMetricsTests(TestCase):
    """Отчёт конвейера: разметка/без разметки и repair-метрики."""

    def setUp(self):
        self.language = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.group = FindErrorCaseGroup.objects.create(
            dataset="pipeline", name="Задача", source_ref="pipeline/task",
            programming_language=self.language, statement="Условие",
            file_extension=".mpc",
        )
        self.run = PromptLabRun.objects.create(
            run_id=uuid.uuid4().hex, status=PromptLabRun.STATUS_COMPLETED,
            case_count=2, model_keys=["m1"], model_titles=["M1"],
        )

    def _case(self, name, labels_status, code="int a;"):
        case = FindErrorCase.objects.create(
            group=self.group, name=name, source_ref=f"pipeline/task/{name}",
            code=code, labels_status=labels_status,
        )
        if labels_status == "known":
            FindErrorCaseLabel.objects.create(case=case, code=3, text="x")
        return case

    def test_unscored_cases_do_not_inflate_metrics(self):
        from ai.runners.prompt_lab_runner import _build_report

        known = self._case("1", "known")
        unknown = self._case("2", "unknown")
        PromptLabResult.objects.create(
            run=self.run, case=known, model_key="m1", model_title="M1",
            status="ok", metrics_status="scored", labels_status="known",
            parsed_codes=[3], expected_codes=[3], matched_codes=[3],
            exact_match=True, precision=1.0, recall=1.0, f1=1.0,
            baseline_status="failed", dl_status="passed", dl_attempts=1,
        )
        PromptLabResult.objects.create(
            run=self.run, case=unknown, model_key="m1", model_title="M1",
            status="ok", metrics_status="unscored", labels_status="unknown",
            parsed_codes=[], expected_codes=[], baseline_status="failed",
            dl_status="failed", dl_failure_reason="compile_error", dl_attempts=1,
        )
        report = _build_report(self.run)
        self.assertEqual(report["overall"]["scored"], 1)
        self.assertEqual(report["overall"]["unscored"], 1)
        self.assertEqual(report["overall"]["exact_rate"], 1.0)
        self.assertEqual(report["overall"]["repair"]["applicable"], 2)
        self.assertEqual(report["overall"]["repair"]["passed_first"], 1)
        self.assertEqual(report["overall"]["repair"]["compile_errors"], 1)

class FindErrorDetectionMessageTests(TestCase):
    """Правильная программа подаётся только детектору и только по режиму."""

    def setUp(self):
        self.language = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.group = FindErrorCaseGroup.objects.create(
            dataset="msg", name="Задача", source_ref="msg/task",
            programming_language=self.language, statement="Условие",
            reference_code="int correct;",
            reference_source="manual",
        )
        self.case = FindErrorCase.objects.create(
            group=self.group, name="1", source_ref="msg/task/1",
            code="int buggy;",
        )

    def test_reference_block_added_in_auto_mode(self):
        from ai.runners.prompt_lab_runner import _compose_case_message

        message, used = _compose_case_message(
            self.case, "ru", None, False, reference_mode="auto",
        )
        self.assertTrue(used)
        self.assertIn("Правильная программа", message)
        self.assertIn("int correct;", message)

    def test_reference_block_skipped_in_ignore_mode(self):
        from ai.runners.prompt_lab_runner import _compose_case_message

        message, used = _compose_case_message(
            self.case, "ru", None, False, reference_mode="ignore",
        )
        self.assertFalse(used)
        self.assertNotIn("int correct;", message)

class FindErrorPipelineRunnerTests(TransactionTestCase):
    """Последовательный конвейер: fix и DL-этап на фейковых моделях/DL."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="pipeliner", password="x", is_staff=True,
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.group = FindErrorCaseGroup.objects.create(
            dataset="pipe", name="Задача", source_ref="pipe/task",
            programming_language=self.lang, statement="Условие",
            file_extension=".mpc", dl_node_id=123, dl_course_id=1415,
        )
        self.case = FindErrorCase.objects.create(
            group=self.group, name="1", source_ref="pipe/task/1",
            code="int a;\nvoid main() {}\n", labels_status="known",
            baseline_status="failed",
        )
        FindErrorCaseLabel.objects.create(case=self.case, code=3, text="init")

    def _wait(self, run, timeout=8.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            run.refresh_from_db()
            if run.status not in (
                PromptLabRun.STATUS_RUNNING, PromptLabRun.STATUS_PAUSED,
            ):
                return run
            time.sleep(0.05)
        self.fail("Прогон не завершился за отведённое время")

    def test_detect_repair_saves_fixed_code(self):
        from ai.runners.prompt_lab_runner import start_prompt_lab_run

        async def handler(message, client_id):
            if "Ошибки, которые нужно исправить" in message:
                return "CODE:\n```cmpa\nint __bits(8) a;\nvoid main() {}\n```", 5, False, False, 10
            return "Разбор.\nКОДЫ: 3", 5, False, False, 10

        models = [{"key": "Ollama_test", "title": "Test", "handler": handler}]
        with patch("ai.runners.prompt_lab_runner._resolve_models", return_value=models):
            run = start_prompt_lab_run(
                user=self.user, case_ids=[self.case.pk],
                model_keys=["Ollama_test"], pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR,
            )
            run = self._wait(run)
        result = run.results.get()
        self.assertEqual(result.fix_status, PromptLabResult.FIX_STATUS_OK)
        self.assertIn("int __bits(8) a;", result.fixed_code)
        self.assertEqual(result.dl_status, PromptLabResult.DL_STATUS_NOT_RUN)

    def test_dl_stage_passed(self):
        from ai.runners.prompt_lab_runner import start_prompt_lab_run

        async def handler(message, client_id):
            if "Ошибки, которые нужно исправить" in message:
                return "CODE:\n```cmpa\nint __bits(8) a;\nvoid main() {}\n```", 5, False, False, 10
            return "Разбор.\nКОДЫ: 3", 5, False, False, 10

        solved = {
            "verdict": "solved", "comment": "Все тесты пройдены",
            "submit_error": "", "queue_id": 77, "cancelled": False,
            "unauthorized": False,
        }
        failed = {
            "verdict": "failed", "comment": "Wrong answer [test1]",
            "submit_error": "", "queue_id": 76, "cancelled": False,
            "unauthorized": False,
        }

        def fake_dl(_session_id, _node_id, code, *_args, **_kwargs):
            # Сначала проверяется исходник (должен не проходить), затем фикс.
            return solved if "int __bits(8)" in (code or "") else failed

        models = [{"key": "Ollama_test", "title": "Test", "handler": handler}]
        with patch("ai.runners.prompt_lab_runner._resolve_models", return_value=models), \
             patch("ai.runners.prompt_lab_runner._test_solution_on_dl", side_effect=fake_dl):
            run = start_prompt_lab_run(
                user=self.user, case_ids=[self.case.pk],
                model_keys=["Ollama_test"],
                pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR_TEST,
                session_id="SID",
            )
            run = self._wait(run)
        result = run.results.get()
        self.assertEqual(result.dl_status, PromptLabResult.DL_STATUS_PASSED)
        self.assertEqual(result.dl_queue_id, 77)
        self.assertEqual(result.baseline_status, "failed")
        self.assertEqual(run.report["overall"]["repair"]["passed_first"], 1)

    def test_oracle_without_labels_skips_fix(self):
        from ai.runners.prompt_lab_runner import start_prompt_lab_run

        self.case.labels_status = "unknown"
        self.case.save(update_fields=["labels_status"])
        self.case.labels.all().delete()

        async def handler(message, client_id):
            return "Разбор.\nКОДЫ: 3", 5, False, False, 10

        models = [{"key": "Ollama_test", "title": "Test", "handler": handler}]
        with patch("ai.runners.prompt_lab_runner._resolve_models", return_value=models):
            run = start_prompt_lab_run(
                user=self.user, case_ids=[self.case.pk],
                model_keys=["Ollama_test"],
                pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR,
                fixer_mode=PromptLabRun.FIXER_ORACLE,
            )
            run = self._wait(run)
        result = run.results.get()
        self.assertEqual(result.fix_status, PromptLabResult.FIX_STATUS_SKIPPED)
        self.assertEqual(result.metrics_status, "unscored")

    def test_asm_detect_and_fix_use_8086_requirements(self):
        """Ассемблерный кейс: детектор и фиксер получают правила 8086."""
        from ai.runners.prompt_lab_runner import start_prompt_lab_run

        asm = ProgrammingLanguage.objects.create(language_name="Ассемблер i86")
        group = FindErrorCaseGroup.objects.create(
            dataset="asm-pipe", name="Задача", source_ref="asm-pipe/task",
            programming_language=asm, statement="Условие",
            file_extension=".i86", dl_node_id=124, dl_course_id=1415,
        )
        case = FindErrorCase.objects.create(
            group=group, name="1", source_ref="asm-pipe/task/1",
            code="mov ax, 2\nret\n", labels_status="known",
            baseline_status="failed",
        )
        FindErrorCaseLabel.objects.create(case=case, code=3, text="init")
        seen = {}

        async def handler(message, client_id):
            if "Ошибки, которые нужно исправить" in message:
                seen["fix"] = message
                return "CODE:\n```asm\nmov ax, 1\nret\n```", 5, False, False, 10
            seen["detect"] = message
            return "Разбор.\nКОДЫ: 3", 5, False, False, 10

        models = [{"key": "Ollama_test", "title": "Test", "handler": handler}]
        with patch("ai.runners.prompt_lab_runner._resolve_models", return_value=models):
            run = start_prompt_lab_run(
                user=self.user, case_ids=[case.pk], model_keys=["Ollama_test"],
                pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR,
            )
            run = self._wait(run)
        self.assertIn("8086", seen["detect"])
        self.assertIn("8086", seen["fix"])
        self.assertNotIn("C-MPA", seen["fix"])
        result = run.results.get()
        self.assertEqual(result.fix_status, PromptLabResult.FIX_STATUS_OK)
        self.assertIn("mov ax, 1", result.fixed_code)

    def test_repair_message_is_language_aware(self):
        from ai.services.find_error_repair import build_repair_message

        asm = build_repair_message(
            statement="Условие", code="mov ax, 1\nret",
            errors_text="error_3: регистр",
            file_extension=".i86", language_name="Ассемблер i86",
        )
        self.assertIn("8086", asm)
        self.assertNotIn("C-MPA", asm)
        self.assertIn("```asm", asm)

        cmpa = build_repair_message(
            statement="Условие", code="int a;", errors_text="error_3",
            file_extension=".mpc", language_name="C-MPA",
        )
        self.assertIn("C-MPA", cmpa)
        self.assertIn("```cmpa", cmpa)

    def test_reference_require_filters_unreferenced_cases(self):
        from ai.runners.prompt_lab_runner import PromptLabError, start_prompt_lab_run

        models = [{"key": "Ollama_test", "title": "Test", "handler": AsyncMock()}]
        with patch("ai.runners.prompt_lab_runner._resolve_models", return_value=models):
            with self.assertRaises(PromptLabError):
                start_prompt_lab_run(
                    user=self.user, case_ids=[self.case.pk],
                    model_keys=["Ollama_test"],
                    reference_mode=PromptLabRun.REFERENCE_REQUIRE,
                )

class FindErrorApiImportTests(TestCase):
    """Импорт из DL API: ошибочные посылки без разметки + эталон."""

    def test_import_from_dl_api(self):
        from ai.models import FindErrorImportBatch
        from ai.services.find_error_import import import_from_dl_api

        with patch(
            "ai.services.find_error_import.fetch_task_info",
            return_value={"statement": "Условие", "name": "Задача", "taskId": 55},
        ), patch(
            "ai.services.find_error_import.get_solutions_from_dl",
            return_value={"solutions": [
                {"code": "int bad;", "isCorrect": False, "queueId": 9},
                {"code": "int bad2;", "isCorrect": False, "queueId": 10},
            ]},
        ), patch(
            "ai.services.find_error_import._api_reference",
            return_value=("int good;", "task_solution_cache"),
        ):
            batch = import_from_dl_api(
                user=None, session_id="SID", course_id=1415, node_ids=[2564284],
            )
        self.assertEqual(batch.status, FindErrorImportBatch.STATUS_READY)
        self.assertEqual(batch.counts["cases"], 2)
        group = FindErrorCaseGroup.objects.get(source_ref="dl_api_1415/2564284")
        self.assertEqual(group.dl_task_id, 55)
        self.assertEqual(group.reference_source, "task_solution_cache")
        self.assertTrue(all(
            case.labels_status == "unknown" for case in group.cases.all()
        ))

class FetchFindErrorReferencesTests(TestCase):
    def test_cache_source_fills_reference(self):
        from django.core.management import call_command
        from io import StringIO

        lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        group = FindErrorCaseGroup.objects.create(
            dataset="refs", name="Задача", source_ref="refs/task",
            programming_language=lang, dl_node_id=2564284,
            file_extension=".mpc",
        )
        TaskSolution.objects.create(
            task_node_id=2564284, programming_language_id=lang.pk,
            file_extension=".mpc", code="int good;", verdict="passed",
            queue_id=5,
        )
        out = StringIO()
        call_command(
            "fetch_find_error_references", dataset="refs", source="cache",
            stdout=out,
        )
        group.refresh_from_db()
        self.assertEqual(group.reference_code, "int good;")
        self.assertEqual(group.reference_source, "cache")
        self.assertTrue(group.reference_hash)

class PromptLabWorkerQueueTests(TransactionTestCase):
    """Worker-режим: web только ставит задание, прогресс/пауза — в БД."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="labworker", password="x", is_staff=True,
        )
        lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.group = FindErrorCaseGroup.objects.create(
            dataset="wq", name="Задача", source_ref="wq/task",
            programming_language=lang, statement="Условие",
        )
        self.case = FindErrorCase.objects.create(
            group=self.group, name="1", source_ref="wq/task/1", code="int a;",
        )
        FindErrorCaseLabel.objects.create(case=self.case, code=3)

    def test_start_enqueues_without_local_thread(self):
        from ai.runners.prompt_lab_runner import start_prompt_lab_run

        models = [{"key": "Ollama_test", "title": "Test", "handler": AsyncMock()}]
        with patch("ai.runners.prompt_lab_runner._resolve_models", return_value=models), \
             patch("ai.services.job_queue.enqueue", return_value=True) as enq:
            run = start_prompt_lab_run(
                user=self.user, case_ids=[self.case.pk],
                model_keys=["Ollama_test"], executor="worker",
            )
        self.assertEqual(run.executor, PromptLabRun.EXECUTOR_WORKER)
        self.assertEqual(run.status, PromptLabRun.STATUS_RUNNING)
        enq.assert_called_once()
        self.assertEqual(run.results.count(), 0)

    def test_pause_resume_worker_via_db(self):
        from ai.runners.prompt_lab_runner import pause_prompt_lab_run, resume_prompt_lab_run

        run = PromptLabRun.objects.create(
            run_id=uuid.uuid4().hex, status=PromptLabRun.STATUS_RUNNING,
            executor=PromptLabRun.EXECUTOR_WORKER,
        )
        self.assertTrue(pause_prompt_lab_run(run.run_id))
        run.refresh_from_db()
        self.assertEqual(run.status, PromptLabRun.STATUS_PAUSED)
        self.assertTrue(resume_prompt_lab_run(run.run_id))
        run.refresh_from_db()
        self.assertEqual(run.status, PromptLabRun.STATUS_RUNNING)

    def test_snapshot_progress_from_db_for_worker(self):
        from ai.runners.prompt_lab_runner import get_prompt_lab_snapshot

        run = PromptLabRun.objects.create(
            run_id=uuid.uuid4().hex, status=PromptLabRun.STATUS_RUNNING,
            executor=PromptLabRun.EXECUTOR_WORKER,
            queue_total=10, queue_done=4,
            current_case_ref="wq/task/1", heartbeat_at=timezone.now(),
        )
        snap = get_prompt_lab_snapshot(run.run_id)
        self.assertEqual(snap["progress"]["done"], 4)
        self.assertEqual(snap["progress"]["total"], 10)
        self.assertEqual(snap["executor"], PromptLabRun.EXECUTOR_WORKER)

class PromptLabWorkerCommandTests(TestCase):
    def test_once_with_empty_queue_exits(self):
        from django.core.management import call_command
        from io import StringIO

        out = StringIO()
        with patch(
            "ai.management.commands.run_prompt_lab_worker.requeue_processing",
            return_value=0,
        ), patch(
            "ai.management.commands.run_prompt_lab_worker.reserve",
            return_value=None,
        ), patch(
            "ai.management.commands.run_prompt_lab_worker.mark_worker_alive",
        ):
            call_command("run_prompt_lab_worker", once=True, stdout=out)
        self.assertIn("worker запущен", out.getvalue())

class PromptLabExecutorFallbackTests(TransactionTestCase):
    def test_auto_falls_back_inline_without_live_worker(self):
        from ai.runners.prompt_lab_runner import start_prompt_lab_run

        user = get_user_model().objects.create_user(
            username="fallback", password="x", is_staff=True,
        )
        lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        group = FindErrorCaseGroup.objects.create(
            dataset="fb", name="Задача", source_ref="fb/task",
            programming_language=lang, statement="Условие",
        )
        case = FindErrorCase.objects.create(
            group=group, name="1", source_ref="fb/task/1", code="int a;",
        )
        models = [{"key": "Ollama_test", "title": "Test", "handler": AsyncMock()}]
        with patch("ai.runners.prompt_lab_runner._resolve_models", return_value=models), \
             patch("ai.runners.prompt_lab_runner._run_sequential"), \
             patch.dict(os.environ, {"AI_PROMPT_LAB_WORKER": "1"}), \
             patch("ai.services.job_queue.worker_alive", return_value=False):
            run = start_prompt_lab_run(
                user=user, case_ids=[case.pk], model_keys=["Ollama_test"],
            )
        self.assertEqual(run.executor, PromptLabRun.EXECUTOR_INLINE)
