# Дополнительные тесты непокрытых ветвей
# ai/management/commands/fetch_find_error_references.py.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

import hashlib
import io
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from ai.integrations.dl_api_client import DLApiError
from ai.management.commands import fetch_find_error_references as ffer
from ai.models import (
    FindErrorCaseGroup, ProgrammingLanguage, TaskSolution,
)


class FetchReferencesHelpersExtraTests(SimpleTestCase):
    def test_hash_strips_whitespace_and_is_sha256(self):
        expected = hashlib.sha256(b"int main(){}").hexdigest()
        self.assertEqual(ffer._hash("  int main(){}\n"), expected)
        self.assertEqual(len(ffer._hash("x")), 64)
        self.assertEqual(ffer._hash(None), hashlib.sha256(b"").hexdigest())

    def test_pick_shortest_solution_filters_and_shortest(self):
        self.assertEqual(ffer._pick_shortest_solution(None), "")
        self.assertEqual(ffer._pick_shortest_solution([]), "")
        self.assertEqual(ffer._pick_shortest_solution([
            {"code": None},
            {"code": "   "},
            {"code": "x", "isCorrect": False},
        ]), "")
        self.assertEqual(ffer._pick_shortest_solution([
            {"code": "  long solution  "},
            {"code": "ab"},
            {"code": "wrong but short", "isCorrect": False},
            {"code": 1234},
        ]), "ab")
        # isCorrect по умолчанию True, code приводится к строке и strip.
        self.assertEqual(ffer._pick_shortest_solution([
            {"code": "  zzz  "}, {"code": 42},
        ]), "42")


class FetchReferencesCommandExtraTests(TestCase):
    def setUp(self):
        FindErrorCaseGroup.objects.all().delete()
        TaskSolution.objects.all().delete()
        self.lang = ProgrammingLanguage.objects.create(language_name="C-MPA Extra")
        self._ref_counter = 0

    def _group(self, **overrides):
        self._ref_counter += 1
        data = {
            "dataset": "refs-extra",
            "name": f"Задача {self._ref_counter}",
            "source_ref": f"refs-extra/task-{self._ref_counter}",
            "programming_language": self.lang,
            "dl_node_id": 1000 + self._ref_counter,
            "dl_course_id": 1415,
            "file_extension": ".mpc",
        }
        data.update(overrides)
        return FindErrorCaseGroup.objects.create(**data)

    def test_models_q_ids_refs_both_and_none(self):
        a = self._group(source_ref="q/a")
        b = self._group(source_ref="q/b")
        qs = FindErrorCaseGroup.objects.filter(
            ffer.models_q(ids=[a.pk], refs=[b.source_ref])
        )
        self.assertEqual(set(qs.values_list("pk", flat=True)), {a.pk, b.pk})
        qs = FindErrorCaseGroup.objects.filter(ffer.models_q(ids=[a.pk], refs=[]))
        self.assertEqual(list(qs.values_list("pk", flat=True)), [a.pk])
        qs = FindErrorCaseGroup.objects.filter(
            ffer.models_q(ids=[], refs=[b.source_ref])
        )
        self.assertEqual(list(qs.values_list("pk", flat=True)), [b.pk])
        qs = FindErrorCaseGroup.objects.filter(ffer.models_q(ids=[], refs=[]))
        self.assertEqual(set(qs.values_list("pk", flat=True)), {a.pk, b.pk})

    def test_groups_filters_dataset_refs_ids_limit(self):
        a = self._group(dataset="ds-one", source_ref="ds-one/a")
        b = self._group(dataset="ds-one", source_ref="ds-one/b")
        c = self._group(dataset="ds-two", source_ref="ds-two/c")
        d = self._group(dataset="ds-two", source_ref="ds-two/d")
        cmd = ffer.Command(stdout=io.StringIO())

        def ids(options):
            return [g.pk for g in cmd._groups(options)]

        self.assertEqual(ids({"dataset": "ds-one", "group": [], "limit": 0}),
                         [a.pk, b.pk])
        self.assertEqual(
            ids({"dataset": "", "group": [str(c.pk), "ds-two/d", "  "], "limit": 0}),
            [c.pk, d.pk],
        )
        self.assertEqual(
            ids({"dataset": "", "group": [str(a.pk)], "limit": 0}), [a.pk],
        )
        self.assertEqual(
            ids({"dataset": "", "group": ["no-such-ref"], "limit": 0}), [],
        )
        self.assertEqual(
            ids({"dataset": "", "group": ["", "  "], "limit": 0}),
            [a.pk, b.pk, c.pk, d.pk],
        )
        self.assertEqual(
            ids({"dataset": "", "group": [], "limit": 2}),
            [a.pk, b.pk],
        )
        self.assertEqual(
            ids({"dataset": "", "group": [], "limit": -1}),
            [a.pk, b.pk, c.pk, d.pk],
        )

    def test_from_cache_guard_missing_and_metadata(self):
        cmd = ffer.Command(stdout=io.StringIO())
        no_node = self._group(dl_node_id=None)
        self.assertEqual(cmd._from_cache(no_node), ("", {}))
        no_lang = self._group(programming_language=None)
        self.assertEqual(cmd._from_cache(no_lang), ("", {}))

        group = self._group(dl_node_id=2001, file_extension="")
        self.assertEqual(cmd._from_cache(group), ("", {}))
        TaskSolution.objects.create(
            task_node_id=2001, programming_language_id=self.lang.pk,
            file_extension=".mpc", code="wrong verdict",
            verdict=TaskSolution.VERDICT_FAILED,
        )
        self.assertEqual(cmd._from_cache(group), ("", {}))
        TaskSolution.objects.filter(task_node_id=2001).delete()
        TaskSolution.objects.create(
            task_node_id=2001, programming_language_id=self.lang.pk,
            file_extension=".mpc", code="   ",
            verdict=TaskSolution.VERDICT_PASSED,
        )
        # Особенность: исключается только code="", пробельный код
        # превращается в "" после strip, но meta всё равно возвращается.
        self.assertEqual(cmd._from_cache(group), ("", {
            "task_node_id": 2001, "queue_id": 0, "model_key": "",
            "model_title": "", "submitted_at": "",
        }))
        TaskSolution.objects.filter(task_node_id=2001).delete()

        submitted = timezone.now()
        TaskSolution.objects.create(
            task_node_id=2001, programming_language_id=self.lang.pk,
            file_extension=".mpc", code="  int answer;  ",
            verdict=TaskSolution.VERDICT_PASSED,
            queue_id=None, model_key="", model_title="",
            submitted_at=None,
        )
        self.assertEqual(cmd._from_cache(group), ("int answer;", {
            "task_node_id": 2001, "queue_id": 0, "model_key": "",
            "model_title": "", "submitted_at": "",
        }))

        group2 = self._group(dl_node_id=2002, file_extension=".pas")
        TaskSolution.objects.create(
            task_node_id=2002, programming_language_id=self.lang.pk,
            file_extension=".pas", code=" program x; ",
            verdict=TaskSolution.VERDICT_PASSED,
            queue_id=17, model_key="Model_X", model_title="Model X",
            submitted_at=submitted,
        )
        self.assertEqual(cmd._from_cache(group2), ("program x;", {
            "task_node_id": 2002, "queue_id": 17, "model_key": "Model_X",
            "model_title": "Model X", "submitted_at": submitted.isoformat(),
        }))

    def test_from_cache_extension_mismatch(self):
        cmd = ffer.Command(stdout=io.StringIO())
        group = self._group(dl_node_id=2003, file_extension=".pas")
        TaskSolution.objects.create(
            task_node_id=2003, programming_language_id=self.lang.pk,
            file_extension=".mpc", code="int x;",
            verdict=TaskSolution.VERDICT_PASSED,
        )
        self.assertEqual(cmd._from_cache(group), ("", {}))

    def test_ensure_task_id_guards_and_success(self):
        cmd = ffer.Command(stdout=io.StringIO())
        already = self._group(dl_task_id=99, dl_node_id=3001)
        with patch.object(ffer, "fetch_task_info") as fetch_info:
            cmd._ensure_task_id(already, "SID")
            cmd._ensure_task_id(self._group(dl_node_id=None), "SID")
            cmd._ensure_task_id(self._group(dl_node_id=3002), "")
        fetch_info.assert_not_called()
        self.assertEqual(already.dl_task_id, 99)

        group = self._group(dl_node_id=3003, dl_course_id=77, dl_task_id=None)
        with patch.object(ffer, "fetch_task_info",
                          return_value={"taskId": "123"}) as fetch_info:
            cmd._ensure_task_id(group, "SID")
        fetch_info.assert_called_once_with(3003, "SID", course_id=77)
        group.refresh_from_db()
        self.assertEqual(group.dl_task_id, 123)

        no_task = self._group(dl_node_id=3004, dl_task_id=None)
        with patch.object(ffer, "fetch_task_info",
                          return_value={"statement": "no id"}):
            cmd._ensure_task_id(no_task, "SID")
        no_task.refresh_from_db()
        self.assertIsNone(no_task.dl_task_id)

    def test_from_dl_task_guards_solution_and_extension(self):
        cmd = ffer.Command(stdout=io.StringIO())
        self.assertEqual(cmd._from_dl_task(self._group(), ""), ("", {}))
        no_node = self._group(dl_node_id=None)
        self.assertEqual(cmd._from_dl_task(no_node, "SID"), ("", {}))

        no_task = self._group(dl_task_id=None)
        with patch.object(cmd, "_ensure_task_id"):
            self.assertEqual(cmd._from_dl_task(no_task, "SID"), ("", {}))

        group = self._group(dl_task_id=55, file_extension=".pas")
        with patch.object(cmd, "_ensure_task_id") as ensure, \
                patch.object(ffer, "fetch_task_solution",
                             return_value={"solution": "   "}) as fetch_sol:
            self.assertEqual(cmd._from_dl_task(group, "SID"), ("", {}))
        ensure.assert_called_once_with(group, "SID")
        fetch_sol.assert_called_once_with("SID", 55, ".pas")

        group.file_extension = ""
        with patch.object(cmd, "_ensure_task_id"), \
                patch.object(ffer, "fetch_task_solution",
                             return_value={"solution": "  int ok; \n"}) as fetch_sol:
            self.assertEqual(cmd._from_dl_task(group, "SID"),
                             ("int ok;", {"task_id": 55}))
        fetch_sol.assert_called_once_with("SID", 55, ".mpc")

    def test_from_dl_solution_guards_success_and_shortest(self):
        cmd = ffer.Command(stdout=io.StringIO())
        self.assertEqual(cmd._from_dl_solution(self._group(), ""), ("", {}))
        self.assertEqual(cmd._from_dl_solution(self._group(dl_node_id=None), "SID"),
                         ("", {}))
        self.assertEqual(cmd._from_dl_solution(self._group(dl_course_id=None), "SID"),
                         ("", {}))

        group = self._group(dl_node_id=4001, dl_course_id=88, file_extension=".pas")
        with patch.object(ffer, "get_solutions_from_dl",
                          return_value={"solutions": []}) as get_sol:
            self.assertEqual(cmd._from_dl_solution(group, "SID"), ("", {}))
        get_sol.assert_called_once_with(
            "SID", 88, 4001, extension="pas",
            include_correct=True, include_incorrect=False,
        )

        group.file_extension = ""
        with patch.object(ffer, "get_solutions_from_dl", return_value={
            "solutions": [
                {"code": "very long code", "isCorrect": True},
                {"code": "short", "isCorrect": True},
                {"code": "x", "isCorrect": False},
            ],
        }) as get_sol:
            self.assertEqual(cmd._from_dl_solution(group, "SID"),
                             ("short", {"course_id": 88, "node_id": 4001}))
        self.assertEqual(get_sol.call_args.kwargs["extension"], "mpc")

    def test_resolve_priority_session_skip_and_api_error_warning(self):
        group = self._group()
        out = io.StringIO()
        cmd = ffer.Command(stdout=out)

        with patch.object(cmd, "_from_cache",
                          return_value=("cached", {"n": 1})):
            result = cmd._resolve(group, {"source": "cache", "session_id": ""})
        self.assertEqual(result, ("cached", "cache", {"n": 1}))

        with patch.object(cmd, "_from_cache", return_value=("", {})) as cache, \
                patch.object(cmd, "_from_dl_task") as dl_task, \
                patch.object(cmd, "_from_dl_solution") as dl_sol:
            result = cmd._resolve(group, {"source": "all", "session_id": ""})
        self.assertEqual(result, ("", "", {}))
        cache.assert_called_once_with(group)
        dl_task.assert_not_called()
        dl_sol.assert_not_called()

        with patch.object(cmd, "_from_dl_task",
                          side_effect=DLApiError("boom")):
            result = cmd._resolve(group, {"source": "dl_task", "session_id": "SID"})
        self.assertEqual(result, ("", "", {}))
        self.assertIn("dl_task — boom", out.getvalue())

        with patch.object(cmd, "_from_cache", return_value=("", {})), \
                patch.object(cmd, "_from_dl_task",
                             side_effect=DLApiError("api down")), \
                patch.object(cmd, "_from_dl_solution",
                             return_value=("dl code", {"course_id": 1})):
            result = cmd._resolve(group, {"source": "all", "session_id": "SID"})
        self.assertEqual(result, ("dl code", "dl_solution", {"course_id": 1}))
        self.assertIn("api down", out.getvalue())

        with patch.object(cmd, "_from_cache", return_value=("", {})), \
                patch.object(cmd, "_from_dl_task",
                             return_value=("task code", {"task_id": 1})), \
                patch.object(cmd, "_from_dl_solution") as dl_sol:
            result = cmd._resolve(group, {"source": "all", "session_id": "SID"})
        self.assertEqual(result, ("task code", "dl_task", {"task_id": 1}))
        dl_sol.assert_not_called()

    def test_handle_no_groups_raises_and_warns_missing_session(self):
        out = io.StringIO()
        with self.assertRaisesMessage(
            CommandError, "Группы не найдены по заданным фильтрам.",
        ):
            call_command(
                "fetch_find_error_references", dataset="missing", source="all",
                session_id="", stdout=out,
            )
        self.assertIn("--session-id не задан: DL-источники пропущены",
                      out.getvalue())

    def test_handle_skips_existing_and_overwrite_fills(self):
        group = self._group(reference_code="old code")
        out = io.StringIO()
        with patch.object(ffer.Command, "_resolve",
                          return_value=("new code", "cache", {"k": "v"})) as resolve:
            call_command(
                "fetch_find_error_references", source="cache", stdout=out,
            )
        self.assertEqual(resolve.call_count, 0)
        group.refresh_from_db()
        self.assertEqual(group.reference_code, "old code")
        self.assertIn("уже были 1", out.getvalue())

        out = io.StringIO()
        with patch.object(ffer.Command, "_resolve",
                          return_value=("new code", "cache", {"k": "v"})):
            call_command(
                "fetch_find_error_references", source="cache", overwrite=True,
                stdout=out,
            )
        group.refresh_from_db()
        self.assertEqual(group.reference_code, "new code")
        self.assertEqual(group.reference_source, "cache")
        self.assertEqual(group.reference_meta, {"k": "v"})
        self.assertEqual(group.reference_hash, ffer._hash("new code"))
        self.assertIsNotNone(group.reference_updated_at)
        self.assertIn("[эталон]", out.getvalue())
        self.assertIn("с эталоном 1", out.getvalue())

    def test_handle_missing_reference_counts(self):
        group = self._group()
        out = io.StringIO()
        with patch.object(ffer.Command, "_resolve", return_value=("", "", {})):
            call_command(
                "fetch_find_error_references", source="cache", stdout=out,
            )
        group.refresh_from_db()
        self.assertEqual(group.reference_code, "")
        self.assertIn(f"[нет эталона] {group.name}", out.getvalue())
        self.assertIn("без эталона 1", out.getvalue())

    def test_handle_dry_run_rolls_back(self):
        group = self._group()
        out = io.StringIO()
        with patch.object(ffer.Command, "_resolve",
                          return_value=("dry code", "dl_task", {"task_id": 5})):
            call_command(
                "fetch_find_error_references", source="all", session_id="SID",
                dry_run=True, stdout=out,
            )
        group.refresh_from_db()
        self.assertEqual(group.reference_code, "")
        self.assertEqual(group.reference_source, "")
        self.assertEqual(group.reference_meta, {})
        self.assertIsNone(group.reference_updated_at)
        text = out.getvalue()
        self.assertIn("[эталон]", text)
        self.assertIn("Dry-run: изменения не сохранены.", text)
        self.assertIn("с эталоном 1", text)

    def test_handle_filters_group_and_limit(self):
        a = self._group(source_ref="filter/a")
        b = self._group(source_ref="filter/b")
        out = io.StringIO()
        with patch.object(ffer.Command, "_resolve",
                          return_value=("code", "cache", {})):
            call_command(
                "fetch_find_error_references", source="cache",
                group=[a.source_ref], limit=1, stdout=out,
            )
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual(a.reference_code, "code")
        self.assertEqual(b.reference_code, "")
        self.assertIn("с эталоном 1", out.getvalue())
        self.assertIn("без эталона 0", out.getvalue())
