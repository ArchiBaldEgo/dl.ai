"""Целевые coverage-тесты для сервисов ai/services (только новые тесты).

Покрывают непокрытые ветки перечисленных сервисов без изменения
production-кода и существующих тестов.
"""

from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from ai.core.constants import AI_CACHE_KEY_PREFIX, WIZARD_VERSION
from ai.integrations.dl_api_client import (
    DLApiError,
    DLForbiddenError,
    DLUnauthorizedError,
)
from ai.models import (
    AIAccessGroup,
    AIRequestLog,
    AIModelAvailability,
    AIModelTestResult,
    AIModelTestRun,
    AIWizardSeen,
    DLEducationName,
    ExternalDLAccount,
    FindErrorCode,
    ProgrammingLanguage,
    Prompt,
    SharedPrompt,
    TaskLanguageStatus,
    Topic,
)


# ---------------------------------------------------------------------------
# ai/services/task_language_status.py
# ---------------------------------------------------------------------------


class TaskLanguageStatusCovTests(SimpleTestCase):
    def test_extension_missing_language(self):
        from ai.services.task_language_status import extension_for_language

        with patch("ai.services.task_language_status.ProgrammingLanguage.objects.filter") as flt:
            flt.return_value.only.return_value.first.return_value = None
            self.assertEqual(extension_for_language(999999), "")

    def test_empty_node_helpers(self):
        from ai.services.task_language_status import (
            latest_refreshed_at,
            statuses_for_nodes,
        )

        self.assertEqual(
            statuses_for_nodes(course_id=1, programming_language_id=2, node_ids=[]),
            {},
        )
        self.assertIsNone(
            latest_refreshed_at(course_id=1, programming_language_id=2, node_ids=[]),
        )

    def test_is_correct_bool_and_strings(self):
        from ai.services.task_language_status import _is_correct

        self.assertTrue(_is_correct({"isCorrect": True}))
        self.assertFalse(_is_correct({"isCorrect": False}))
        self.assertTrue(_is_correct({"isCorrect": " True "}))
        self.assertTrue(_is_correct({"isCorrect": "1"}))
        self.assertTrue(_is_correct({"isCorrect": "yes"}))
        self.assertFalse(_is_correct({"isCorrect": "no"}))
        self.assertTrue(_is_correct({"isCorrect": 1}))

    def test_probe_first_node_forbidden_activates_and_retries(self):
        from ai.services.task_language_status import _probe_first_node

        calls = []

        def fake_fetch(session_id, course_id, node_id, extension):
            calls.append((session_id, course_id, node_id, extension))
            if len(calls) == 1:
                raise DLForbiddenError("forbidden")
            return (2, 3, 0)

        with patch("ai.services.task_language_status._fetch_status", side_effect=fake_fetch), \
                patch("ai.services.task_language_status.ensure_course_session") as ensure:
            result = _probe_first_node("sess", 5, 7, "pas")
        self.assertEqual(result, (2, 3, 0))
        ensure.assert_called_once_with("sess", 5, 7)
        self.assertEqual(len(calls), 2)

    def test_refresh_statuses_requires_extension(self):
        from ai.services.task_language_status import (
            TaskStatusRefreshError,
            refresh_statuses,
        )

        with patch("ai.services.task_language_status.extension_for_language", return_value=""):
            with self.assertRaises(ValueError):
                refresh_statuses(
                    session_id="s", course_id=1,
                    programming_language_id=2, node_ids=[1],
                )

    def test_refresh_statuses_empty_nodes(self):
        from ai.services.task_language_status import refresh_statuses

        with patch("ai.services.task_language_status.extension_for_language", return_value="pas"):
            result = refresh_statuses(
                session_id="s", course_id=1,
                programming_language_id=2, node_ids=[],
            )
        self.assertEqual(result["statuses"], {})
        self.assertEqual(result["summary"], {"solved": 0, "attempted": 0, "none": 0})
        self.assertEqual(result["errors"], {})
        self.assertEqual(result["extension"], "pas")
        self.assertIsNone(result["refreshed_at"])


class TaskLanguageStatusRefreshCovTests(TestCase):
    def _run(self, fetch):
        from ai.services.task_language_status import refresh_statuses

        with patch("ai.services.task_language_status.extension_for_language",
                   return_value="pas"), \
                patch("ai.services.task_language_status._fetch_status", side_effect=fetch):
            return refresh_statuses(
                session_id="s", course_id=5,
                programming_language_id=11, node_ids=[1, 2],
            )

    def test_language_extension_lookup_known(self):
        from ai.services.task_language_status import extension_for_language

        lang = ProgrammingLanguage.objects.create(language_name="PascalCov")
        self.assertEqual(extension_for_language(lang.pk), "pas")

    def test_worker_fatal_error_raises(self):
        from ai.services.task_language_status import TaskStatusRefreshError

        def fetch(session_id, course_id, node_id, extension):
            if node_id == 1:
                return (1, 1, 1)
            raise DLUnauthorizedError("expired")

        with self.assertRaises(TaskStatusRefreshError):
            self._run(fetch)

    def test_worker_api_error_goes_to_errors(self):
        def fetch(session_id, course_id, node_id, extension):
            if node_id == 1:
                return (1, 1, 1)
            raise DLApiError("task not found")

        result = self._run(fetch)
        self.assertEqual(result["errors"], {"2": "task not found"})
        self.assertEqual(result["statuses"][1], TaskLanguageStatus.STATUS_SOLVED)
        self.assertEqual(result["summary"]["solved"], 1)

    def test_worker_unexpected_error_is_logged_and_collected(self):
        def fetch(session_id, course_id, node_id, extension):
            if node_id == 1:
                return (2, 1, 0)
            raise RuntimeError("boom")

        with patch("ai.services.task_language_status.logger.warning") as warning:
            result = self._run(fetch)
        self.assertEqual(result["errors"], {"2": "boom"})
        warning.assert_called_once()
        self.assertEqual(result["summary"]["attempted"], 1)


# ---------------------------------------------------------------------------
# ai/services/dl_course_tree.py
# ---------------------------------------------------------------------------


class DlCourseTreeCovTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_enrich_non_dict_and_count_non_dict(self):
        from ai.services.dl_course_tree import _count_tasks, _enrich_node

        self.assertEqual(_enrich_node("not-a-dict"), "not-a-dict")
        nodes = [
            "skip-me",
            {"isFolder": False},
            {"isFolder": True, "children": [{"isFolder": False}]},
        ]
        self.assertEqual(_count_tasks(nodes), 2)

    def test_cached_payload_populates_stale_key(self):
        from ai.services.dl_course_tree import _cached_payload

        payload = {"tree": [], "task_count": 0}
        cache.set(f"{AI_CACHE_KEY_PREFIX}:dl_tree:10", payload, 60)
        self.assertEqual(_cached_payload(10), payload)
        self.assertEqual(
            cache.get(f"{AI_CACHE_KEY_PREFIX}:dl_tree_stale:10"), payload,
        )

    def test_stale_payload_from_cache_and_db_error(self):
        from ai.services.dl_course_tree import _stale_payload

        payload = {"tree": [{"x": 1}], "task_count": 1}
        cache.set(f"{AI_CACHE_KEY_PREFIX}:dl_tree_stale:11", payload)
        self.assertEqual(_stale_payload(11), payload)

        cache.clear()
        with patch("ai.models.AICourseTreeCache.objects.filter",
                   side_effect=RuntimeError("db down")), \
                patch("ai.services.dl_course_tree.logger.warning") as warning:
            self.assertIsNone(_stale_payload(12))
        warning.assert_called_once()

    def test_store_db_error_does_not_raise(self):
        from ai.services.dl_course_tree import _store

        with patch("ai.models.AICourseTreeCache.objects.update_or_create",
                   side_effect=RuntimeError("db down")), \
                patch("ai.services.dl_course_tree.logger.warning") as warning:
            payload = _store(13, [], 0)
        self.assertEqual(payload, {"tree": [], "task_count": 0})
        warning.assert_called_once()

    def test_load_invalid_and_zero_course_id(self):
        from ai.services.dl_course_tree import DlCourseTreeError, load_course_tree

        with self.assertRaises(DlCourseTreeError):
            load_course_tree(session_id="s", course_id="abc")
        self.assertEqual(
            load_course_tree(session_id="s", course_id="0"),
            {"tree": [], "task_count": 0, "stale": False},
        )

    def test_load_uses_fresh_cache(self):
        from ai.services.dl_course_tree import load_course_tree

        payload = {"tree": [{"isFolder": False}], "task_count": 1}
        cache.set(f"{AI_CACHE_KEY_PREFIX}:dl_tree:14", payload, 60)
        self.assertEqual(
            load_course_tree(session_id="", course_id=14),
            {**payload, "stale": False},
        )

    def test_load_requires_session_without_cache(self):
        from ai.services.dl_course_tree import DlCourseTreeError, load_course_tree

        with self.assertRaises(DlCourseTreeError):
            load_course_tree(session_id="", course_id=15)

    def test_load_missing_root_and_empty_tree(self):
        from ai.services.dl_course_tree import DlCourseTreeError, load_course_tree

        with patch("ai.services.dl_course_tree.dl_api_client.fetch_course_nodes",
                   return_value={}):
            with self.assertRaises(DlCourseTreeError):
                load_course_tree(session_id="s", course_id=16)

        with patch("ai.services.dl_course_tree.dl_api_client.fetch_course_nodes",
                   return_value={"tasksRootId": 7}), \
                patch("ai.services.dl_course_tree.dl_api_client.fetch_node_tree",
                      return_value={"tree": []}):
            with self.assertRaises(DlCourseTreeError):
                load_course_tree(session_id="s", course_id=17)


# ---------------------------------------------------------------------------
# ai/services/user_directory.py
# ---------------------------------------------------------------------------


class UserDirectoryCovTests(SimpleTestCase):
    def test_external_account_none_and_unauthenticated(self):
        from ai.services.user_directory import _external_account

        self.assertIsNone(_external_account(None))
        self.assertIsNone(
            _external_account(SimpleNamespace(is_authenticated=False)),
        )

    def test_display_name_first_last_and_external(self):
        from ai.services.user_directory import display_name_for_user

        user = SimpleNamespace(
            is_authenticated=True,
            get_full_name=lambda: "",
            first_name="Ivan",
            last_name="",
            get_username=lambda: "u",
        )
        self.assertEqual(display_name_for_user(user), "Ivan")

        account = SimpleNamespace(
            external_first_name="Petr", external_last_name="Petrov",
        )
        user2 = SimpleNamespace(
            is_authenticated=True,
            get_full_name=lambda: "",
            first_name="",
            last_name="",
            external_dl_account=account,
            get_username=lambda: "user_7",
        )
        self.assertEqual(display_name_for_user(user2), "Petr Petrov")

    def test_surname_variants(self):
        from ai.services.user_directory import surname_for_user

        self.assertEqual(surname_for_user(None), "")

        user_last = SimpleNamespace(last_name="Ivanov")
        self.assertEqual(surname_for_user(user_last), "Ivanov")

        account = SimpleNamespace(external_last_name="Petrov")
        user_ext = SimpleNamespace(
            last_name="", external_dl_account=account,
            is_authenticated=True,
        )
        self.assertEqual(surname_for_user(user_ext), "Petrov")

        user_display = SimpleNamespace(
            is_authenticated=True,
            get_full_name=lambda: "",
            first_name="Sidorov",
            last_name="",
            get_username=lambda: "user_9",
        )
        self.assertEqual(surname_for_user(user_display), "Sidorov")

    def test_search_none_identity_q_short_circuits(self):
        from ai.services import user_directory

        with patch("ai.services.user_directory.user_identity_q", return_value=None):
            self.assertEqual(
                user_directory.search_users_for_sharing("ab"), [],
            )


class UserDirectorySearchCovTests(TestCase):
    def test_search_invalid_limit_falls_back(self):
        from ai.services.user_directory import search_users_for_sharing

        get_user_model().objects.create_user(
            username="abuser", password="x", first_name="Ab",
        )
        result = search_users_for_sharing("ab", limit="not-a-number")
        self.assertEqual(len(result), 1)
        self.assertIn("display", result[0])


# ---------------------------------------------------------------------------
# ai/services/similar_check.py
# ---------------------------------------------------------------------------


class SimilarCheckCovTests(SimpleTestCase):
    def test_extract_code_empty_and_structural_branches(self):
        from ai.services import code_carver, similar_check

        self.assertEqual(similar_check.extract_code(""), "")

        with patch.object(code_carver, "has_mpa_markers", return_value=True), \
                patch.object(code_carver, "extract_mpa_c", return_value="MPA"):
            self.assertEqual(similar_check.extract_code("anything"), "MPA")

        with patch.object(code_carver, "has_mpa_markers", return_value=False), \
                patch.object(code_carver, "has_asm_markers", return_value=True), \
                patch.object(code_carver, "extract_asm_i86", return_value="ASM"):
            self.assertEqual(similar_check.extract_code("anything"), "ASM")

    def test_shingles_and_jaccard_empty(self):
        from ai.services import similar_check

        self.assertEqual(similar_check._shingles([]), set())
        self.assertEqual(similar_check._jaccard(set(), {"x"}), 0.0)

    def test_compare_and_empty_score(self):
        from ai.services import similar_check

        self.assertEqual(similar_check.compare("int a = 1;", "int a = 1;"), (100.0, "exact"))
        self.assertEqual(similar_check.compare("", "int a = 1;"), (0.0, ""))

    def test_score_containment_branch(self):
        from ai.services import similar_check

        short = similar_check.normalize(
            "int main() { " + " ".join(f"a{i}=1;" for i in range(15)) + " }"
        )
        long_text = short + " " + " ".join(f"1+{i}" for i in range(20))
        tokens = similar_check.tokens(short)
        percent, kind = similar_check._score(
            short, tokens, similar_check.structure_tokens(tokens), long_text,
        )
        self.assertEqual(kind, "contains")
        self.assertGreater(percent, 0.0)

    def test_find_matches_naive_datetime_and_empty_text(self):
        from ai.services import similar_check

        with patch.object(similar_check, "_candidates", return_value=[]):
            self.assertEqual(
                similar_check.find_matches(
                    text="int a = 1; " * 10,
                    submitted_at=datetime(2026, 1, 1, 12, 0, 0),
                ),
                [],
            )
        self.assertEqual(similar_check.find_matches(text="   "), [])


# ---------------------------------------------------------------------------
# ai/services/user_search.py
# ---------------------------------------------------------------------------


class UserSearchCovTests(SimpleTestCase):
    def test_initial_parts_empty_and_invalid(self):
        from ai.services.user_search import _initial_parts

        self.assertIsNone(_initial_parts("."))
        self.assertIsNone(_initial_parts("1.2"))
        self.assertEqual(_initial_parts("И.О."), ["И", "О"])

    def test_exact_user_id_q_empty_and_bad_digit(self):
        from ai.services.user_search import exact_user_id_q

        self.assertIsNone(exact_user_id_q(""))
        self.assertIsNotNone(exact_user_id_q("²"))

    def test_empty_queries_short_circuit(self):
        from ai.services.user_search import (
            filter_users,
            flat_text_q,
            flat_user_q,
            identity_index_q,
            user_identity_q,
            UserIdentity,
        )

        sentinel = object()
        self.assertIsNone(user_identity_q(""))
        self.assertIs(filter_users(sentinel, ""), sentinel)
        self.assertIsNone(flat_text_q(["username"], ""))
        self.assertIsNone(flat_text_q([], "abc"))
        self.assertIsNone(identity_index_q(""))
        self.assertIsNone(flat_user_q(["username"], ""))
        self.assertEqual(UserIdentity.resolve("").pks, set())

    def test_flat_user_q_returns_flat_when_identity_none(self):
        from ai.services import user_search

        with patch("ai.services.user_search.identity_index_q", return_value=None):
            q = user_search.flat_user_q(["username"], "abc")
        self.assertIsNotNone(q)


# ---------------------------------------------------------------------------
# ai/services/token_usage.py
# ---------------------------------------------------------------------------


class _FakeLogQS:
    def __init__(self, rows):
        self._rows = rows

    def filter(self, *args, **kwargs):
        return self

    def values(self, *fields):
        return list(self._rows)


class TokenUsagePureCovTests(SimpleTestCase):
    def test_web_pool_filter_and_names_of_string(self):
        from ai.services.token_usage import _names_of, _web_pool_filter

        condition = _web_pool_filter()
        self.assertEqual(len(condition.children), 2)
        self.assertEqual(_names_of({"model_names": "M1"}), ["M1"])

    def test_collect_log_models_multi_model_web_incomplete(self):
        from ai.services.token_usage import _collect_log_models

        combos = [{
            "model_names": ["Web_DeepSeek", "M2"],
            "completion": 10,
            "prompt": 5,
            "requests": 1,
        }]
        by_model, incomplete = _collect_log_models(combos)
        self.assertTrue(incomplete)
        self.assertIn("Web_DeepSeek, M2", by_model)

    def test_legacy_string_names_and_none_sent_at(self):
        from ai.services.token_usage import _collect_log_slices_legacy

        now = timezone.now()
        rows = [
            {
                "model_names": "M1", "tokens": 10, "tokens_prompt": 5,
                "mode": "chat", "user_full_name": "", "username": "u1",
                "external_user_id": "", "sent_at": now,
            },
            {
                "model_names": ["M2"], "tokens": 3, "tokens_prompt": 1,
                "mode": "", "user_full_name": "", "username": "",
                "external_user_id": "", "sent_at": None,
            },
        ]
        result = _collect_log_slices_legacy(_FakeLogQS(rows))
        self.assertEqual(result["total"]["total_tokens"], 19)
        self.assertIn("—", [row["key"] for row in result["by_day"]])
        self.assertIn("M1", [row["key"] for row in result["by_model"]])

    def test_legacy_multi_model_web_incomplete(self):
        from ai.services.token_usage import _collect_log_slices_legacy

        rows = [{
            "model_names": ["Web_DeepSeek", "M2"],
            "tokens": 4, "tokens_prompt": 2, "mode": "batch_solve",
            "user_full_name": "ФИО", "username": "u", "external_user_id": "1",
            "sent_at": timezone.now(),
        }]
        result = _collect_log_slices_legacy(_FakeLogQS(rows))
        self.assertTrue(result["incomplete"])
        self.assertEqual(result["by_model"][0]["key"], "Web_DeepSeek, M2")

    def test_batch_sql_skips_topic_missing_in_by_topic(self):
        from ai.services import token_usage

        class FakeBatchQS:
            def __init__(self):
                self._fields = None

            def filter(self, *args, **kwargs):
                return self

            def aggregate(self, **kwargs):
                return {"completion": 5, "prompt": 2, "pairs": 1}

            def annotate(self, **kwargs):
                return self

            def values(self, *fields):
                self._fields = fields
                return self

            def __iter__(self):
                if self._fields == ("name",):
                    return iter([{"name": "M", "completion": 5, "prompt": 2, "requests": 1}])
                if self._fields == ("topic",):
                    return iter([{"topic": "T1", "completion": 5, "prompt": 2, "requests": 1}])
                if self._fields == ("topic", "name"):
                    return iter([
                        {"topic": "T1", "name": "M"},
                        {"topic": "Missing", "name": "M"},
                    ])
                return iter([])

        class FakeManager:
            def filter(self, *args, **kwargs):
                return FakeBatchQS()

        with patch.object(AIModelTestResult, "objects", FakeManager()):
            result = token_usage._collect_batch_slices_sql([])
        self.assertIn("T1", result["by_topic"])
        self.assertNotIn("Missing", result["by_topic"])


class TokenUsageDbCovTests(TestCase):
    def test_filter_by_source(self):
        from ai.services.token_usage import collect_log_slices

        now = timezone.now()
        AIRequestLog.objects.create(
            sent_at=now, mode=AIRequestLog.MODE_CHAT,
            source=AIRequestLog.SOURCE_WEBSOCKET,
            status=AIRequestLog.STATUS_SUCCESS,
            model_names=["M"], tokens=10, tokens_prompt=5,
        )
        AIRequestLog.objects.create(
            sent_at=now, mode=AIRequestLog.MODE_CHAT,
            source=AIRequestLog.SOURCE_HTTP,
            status=AIRequestLog.STATUS_SUCCESS,
            model_names=["M"], tokens=100, tokens_prompt=50,
        )
        report = collect_log_slices(
            AIRequestLog.objects.all(), source=AIRequestLog.SOURCE_HTTP,
        )
        self.assertEqual(report["total"]["total_tokens"], 150)

    def test_batch_model_filter_uses_legacy_and_skips_non_matching(self):
        from ai.services.token_usage import collect_batch_slices

        run = AIModelTestRun.objects.create(
            run_id="cov-run-1",
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            started_at=timezone.now(),
        )
        AIModelTestResult.objects.create(
            run=run, model_key="A", model_title="Model A",
            verdict=AIModelTestResult.VERDICT_SOLVED,
            tokens=10, tokens_prompt=5,
        )
        report = collect_batch_slices(
            AIModelTestRun.objects.all(), model="no-such-model",
        )
        self.assertEqual(report["pairs"], 0)
        self.assertEqual(report["total"]["total_tokens"], 0)


# ---------------------------------------------------------------------------
# ai/services/message_composer.py
# ---------------------------------------------------------------------------


class MessageComposerCovTests(SimpleTestCase):
    def test_base_builder_raises(self):
        from ai.services.message_composer import ModeMessageBuilder

        with self.assertRaises(NotImplementedError):
            async_to_sync(ModeMessageBuilder().build)({}, None)

    def test_solve_default_message_variants(self):
        from ai.services.message_composer import SolveModeBuilder

        builder = SolveModeBuilder()
        self.assertIn(
            "на языке Pascal",
            builder._build_default_message("Russian", "Pascal", "", "M"),
        )
        self.assertEqual(
            builder._build_default_message("Russian", "", "", "M"),
            "У меня есть задача по программированию. Реши задачу.\n\nЗадача:\nM",
        )
        self.assertIn(
            "J'ai un problème de programmation en Pascal, sujet T.",
            builder._build_default_message("Français", "Pascal", "T", "M"),
        )

    def test_find_error_default_message_english_french(self):
        from ai.services.message_composer import FindErrorModeBuilder

        builder = FindErrorModeBuilder()
        self.assertIn(
            "I have a programming problem in Pascal, topic T.",
            builder._build_default_message("English", "Pascal", "T", "M", "C"),
        )
        self.assertIn(
            "J'ai un problème de programmation en Pascal, sujet T.",
            builder._build_default_message("Français", "Pascal", "T", "M", "C"),
        )

    def test_compose_unknown_builder_and_register_builder(self):
        from ai.services.message_composer import (
            MessageComposer, ModeMessageBuilder,
        )

        composer = MessageComposer()
        message, mode = async_to_sync(composer.compose)(
            {"type": "unknown", "message": "hello"},
        )
        self.assertEqual((message, mode), ("hello", ""))

        class FakeBuilder(ModeMessageBuilder):
            mode = "fake"

            async def build(self, data, resolver):
                return "built:" + str(data.get("message", ""))

        composer.register_builder("99", FakeBuilder())
        message, mode = async_to_sync(composer.compose)(
            {"type": "99", "message": "hi"},
        )
        self.assertEqual((message, mode), ("built:hi", "fake"))

        self.assertEqual(composer.mode_from_message_type("99"), "fake")
        self.assertEqual(composer.mode_from_message_type("1"), "")
        self.assertEqual(composer.mode_from_message_type("missing"), "")


# ---------------------------------------------------------------------------
# ai/services/model_caller.py
# ---------------------------------------------------------------------------


class _FakeRegistry:
    def __init__(self, entries, titles=None, title_to_key=None):
        self._entries = dict(entries)
        self._titles = dict(titles or {})
        self._title_to_key = dict(title_to_key or {})

    def get(self, key):
        return self._entries.get(key)

    def handler(self, key):
        return self._entries.get(key)

    def title(self, key):
        return self._titles.get(key, key)

    def keys(self):
        return self._entries.keys()

    def title_to_key(self):
        return self._title_to_key


class ModelCallerCovTests(SimpleTestCase):
    def test_resolve_model_key_legacy_and_titles(self):
        from ai.services.model_caller import _resolve_model_key

        async def handler(message, client_id, **kwargs):
            return ("ok", 0, False, False, 0)

        reg = _FakeRegistry(
            {
                "DeepSeek_R1_Distill_Llama_70B": handler,
                "K1": handler,
                "K2": handler,
            },
            title_to_key={"Exact Title": "K1", "Renamed_Title": "K2"},
        )
        self.assertEqual(
            _resolve_model_key(reg, "DeepSeek-R1"),
            "DeepSeek_R1_Distill_Llama_70B",
        )
        self.assertEqual(_resolve_model_key(reg, "Exact Title"), "K1")
        self.assertEqual(_resolve_model_key(reg, "renamed title"), "K2")

    def test_personal_model_call(self):
        from ai.services.model_caller import ModelCaller

        caller = ModelCaller(_FakeRegistry({}))
        personal = SimpleNamespace(title="Личная модель")
        with patch("ai.services.user_models.find_user_model",
                   return_value=personal) as find, \
                patch("ai.services.user_models.call_user_model",
                      new=AsyncMock(return_value=("ok", 3, False, False, 4))):
            result = async_to_sync(caller.call)(
                "hello", "cid", "User_1", user=object(),
            )
        self.assertTrue(find.called)
        self.assertEqual(result.response_text, "ok")
        self.assertEqual(result.model_title, "Личная модель")
        self.assertEqual(result.tokens, 3)
        self.assertEqual(result.prompt_tokens, 4)

    def test_handler_exception_returns_error_result(self):
        from ai.services.model_caller import ModelCaller

        async def bad_handler(message, client_id, **kwargs):
            raise RuntimeError("boom")

        reg = _FakeRegistry({"K": bad_handler}, titles={"K": "Title K"})
        caller = ModelCaller(reg)
        result = async_to_sync(caller.call)("hi", "cid", "K")
        self.assertTrue(result.is_error)
        self.assertEqual(result.model_title, "Title K")
        self.assertIn("boom", result.error_message)

    def test_build_result_non_tuple_and_empty_response(self):
        from ai.services.model_caller import ModelCaller

        caller = ModelCaller(_FakeRegistry({}))
        plain = caller._build_result("plain text", "T")
        self.assertEqual(plain.response_text, "plain text")
        self.assertFalse(plain.is_error)

        empty = caller._build_result(("   ", 0, False, False, 0), "T")
        self.assertTrue(empty.is_error)
        self.assertTrue(empty.response_text.strip())


# ---------------------------------------------------------------------------
# ai/services/catalog.py, cache_epochs.py, dl_test_data.py, docs.py
# ---------------------------------------------------------------------------


class CatalogCovTests(TestCase):
    def test_topic_label_for_empty_pk(self):
        from ai.services.catalog import prompt_filter_topic_label

        self.assertIsNone(prompt_filter_topic_label(None))
        self.assertIsNone(prompt_filter_topic_label(0))

    def test_shared_prompt_list_by_language(self):
        from ai.services.catalog import shared_prompt_list

        lang = ProgrammingLanguage.objects.create(language_name="PascalShare")
        linked = SharedPrompt.objects.create(
            prompt_name_ru="Linked", prompt_text_ru="linked text", mode=None,
        )
        linked.programming_languages.add(lang)
        SharedPrompt.objects.create(
            prompt_name_ru="Unlinked", prompt_text_ru="free text", mode=None,
        )
        result = shared_prompt_list("Russian", language_id=lang.pk)
        names = {item["prompt_name"] for item in result}
        self.assertEqual(names, {"Linked", "Unlinked"})


class CacheEpochsCovTests(SimpleTestCase):
    def test_perf_cache_ttl_invalid_setting_falls_back_to_default(self):
        from ai.services.cache_epochs import perf_cache_ttl

        with self.settings(AI_PERF_CACHE_TTL="not-int"):
            self.assertEqual(perf_cache_ttl(77), 77)

    def test_bump_epoch_incr_value_error_resets_counter(self):
        from ai.services.cache_epochs import bump_epoch, epoch_key

        fake_cache = MagicMock()
        fake_cache.add.return_value = False
        fake_cache.incr.side_effect = ValueError("gone")
        with patch("ai.services.cache_epochs.cache", fake_cache):
            bump_epoch("prompt_meta")
        fake_cache.set.assert_called_once_with(epoch_key("prompt_meta"), 1)


class DlTestDataCovTests(SimpleTestCase):
    def test_fetch_bad_test_number_and_fallback(self):
        from ai.services.dl_test_data import fetch_failed_test_data

        with patch("ai.integrations.dl_api_client.get_failed_tests_from_dl",
                   return_value=[{"canGetData": True, "testNumber": "bad"}]), \
                patch("ai.integrations.dl_api_client.get_test_data_from_dl") as get_data, \
                patch("ai.integrations.dl_api_client.dl_failed_test_number_from_comment",
                      return_value=0):
            self.assertEqual(fetch_failed_test_data("s", 1), [])
        get_data.assert_not_called()

    def test_fetch_stops_at_max_tests_break(self):
        from ai.services.dl_test_data import (
            TEST_DATA_MAX_TESTS, fetch_failed_test_data,
        )

        failed = [
            {"canGetData": True, "testNumber": number}
            for number in range(1, TEST_DATA_MAX_TESTS + 3)
        ]
        with patch("ai.integrations.dl_api_client.get_failed_tests_from_dl",
                   return_value=failed), \
                patch("ai.integrations.dl_api_client.get_test_data_from_dl",
                      return_value={}) as get_data, \
                patch("ai.integrations.dl_api_client.dl_failed_test_number_from_comment",
                      return_value=0):
            self.assertEqual(fetch_failed_test_data("s", 1), [])
        self.assertEqual(get_data.call_count, TEST_DATA_MAX_TESTS)

    def test_parse_non_dict_list_json(self):
        from ai.services.dl_test_data import parse_dl_test_data

        self.assertEqual(parse_dl_test_data('"just a string"'), [])
        self.assertEqual(parse_dl_test_data("123"), [])


class DocsCovTests(SimpleTestCase):
    def test_unknown_chapter_errors(self):
        from ai.services.docs import (
            DocUnavailableError, chapter_fingerprint, chapter_title,
            render_chapter_html,
        )

        with self.assertRaises(DocUnavailableError):
            chapter_title("no-such-slug")
        with self.assertRaises(DocUnavailableError):
            chapter_fingerprint("no-such-slug")
        with self.assertRaises(DocUnavailableError):
            render_chapter_html("no-such-slug")

    def test_extract_docx_chapter_heading_without_newline_and_missing(self):
        from ai.services.docs import DocUnavailableError, _extract_docx_chapter

        with patch("ai.services.docs._read_file",
                   return_value="## Инструкция для пользователя"):
            text = _extract_docx_chapter("Инструкция для пользователя")
        self.assertIn("## Инструкция для пользователя", text)

        with patch("ai.services.docs._read_file",
                   return_value="## Инструкция для другого\nbody"):
            with self.assertRaises(DocUnavailableError):
                _extract_docx_chapter("Инструкция для пользователя")

    def test_markdown_to_html_fallback_on_import_error(self):
        from ai.services.docs import _markdown_to_html

        with patch.dict(sys.modules, {"markdown": None}):
            html = _markdown_to_html("<b>x</b>")
        self.assertEqual(html, "<pre>&lt;b&gt;x&lt;/b&gt;</pre>")


# ---------------------------------------------------------------------------
# ai/services/education_directory.py, find_error_catalog.py, find_error_repair.py
# ---------------------------------------------------------------------------


class EducationDirectoryCovTests(SimpleTestCase):
    def test_dl_name_helpers_without_account(self):
        from ai.services.education_directory import _dl_group_name, _dl_school_name

        self.assertEqual(_dl_school_name(None), "")
        self.assertEqual(_dl_group_name(None), "")

    def test_school_base_number_only_and_kind_only(self):
        from ai.services.education_directory import school_display

        no_only = SimpleNamespace(
            education_school_name="", education_school_id="",
            education_school_kind="", education_school_no="7",
        )
        self.assertEqual(school_display({}, no_only), "№7")

        kind_only = SimpleNamespace(
            education_school_name="", education_school_id="",
            education_school_kind="Школа", education_school_no="",
        )
        self.assertEqual(school_display({}, kind_only), "Школа")

    def test_school_info_group_key_without_title(self):
        from ai.services.education_directory import school_info

        account = SimpleNamespace(
            education_school_name="", education_school_id="",
            education_school_kind="", education_school_no="",
            education_group_mask_id="g1",
        )
        self.assertEqual(
            school_info({}, {"g1": "s1"}, account),
            ("s1", "s1", False),
        )


class FindErrorCatalogCovTests(SimpleTestCase):
    def test_add_error_code_invalid_returns_false(self):
        from ai.services.find_error_catalog import add_error_code

        self.assertFalse(add_error_code("not-a-code", "label"))
        self.assertFalse(add_error_code(None, "label"))


class FindErrorCatalogDbCovTests(TestCase):
    def test_add_error_code_updates_empty_label_of_existing(self):
        from ai.services.find_error_catalog import add_error_code

        FindErrorCode.objects.create(code=77, label="")
        self.assertFalse(add_error_code(77, "Новое описание"))
        row = FindErrorCode.objects.get(code=77)
        self.assertEqual(row.label, "Новое описание")


class FindErrorRepairCovTests(SimpleTestCase):
    def test_code_fence_empty_extension(self):
        from ai.services.find_error_repair import _code_fence

        self.assertEqual(_code_fence(""), "")
        self.assertEqual(_code_fence(".mpc"), "cmpa")

    def test_load_repair_prompt_oserror_fallback(self):
        from ai.services.find_error_repair import load_repair_prompt

        load_repair_prompt.cache_clear()
        try:
            with patch.object(Path, "read_text", side_effect=OSError("missing")):
                text = load_repair_prompt(".mpc")
        finally:
            load_repair_prompt.cache_clear()
        self.assertIn("C-MPA", text)


class FindErrorRepairDbCovTests(TestCase):
    def test_labels_error_text_code_without_text(self):
        from ai.services.find_error_repair import labels_error_text

        result = labels_error_text([SimpleNamespace(code=3, text="")])
        self.assertIn("error_3", result)


# ---------------------------------------------------------------------------
# ai/services/grading.py, log_writer.py, model_health.py, model_stats.py
# ---------------------------------------------------------------------------


class GradingCovTests(SimpleTestCase):
    def test_aggregate_extra_and_zero_division_branch(self):
        from ai.services.grading import aggregate_error_code_metrics

        rows = [
            {"expected_codes": [1], "parsed_codes": []},
            {"expected_codes": [], "parsed_codes": [2]},
        ]
        result = aggregate_error_code_metrics(rows, valid_codes=frozenset({1, 2}))
        self.assertEqual(result["per_code"][1]["missed"], 1)
        self.assertEqual(result["per_code"][2]["extra"], 1)
        self.assertEqual(result["f1"], 0.0)


class LogWriterCovTests(TestCase):
    def _log(self):
        return AIRequestLog.objects.create(
            sent_at=timezone.now(), message="m",
            mode=AIRequestLog.MODE_CHAT,
            source=AIRequestLog.SOURCE_WEBSOCKET,
            status=AIRequestLog.STATUS_SUCCESS,
        )

    def test_update_success_empty_response_marks_error(self):
        from ai.services.log_writer import LogWriter

        log = self._log()
        LogWriter().update_success_sync(log, "   ", 0, "M")
        log.refresh_from_db()
        self.assertEqual(log.status, AIRequestLog.STATUS_ERROR)
        self.assertEqual(log.error_message, "Модель вернула пустой ответ")

    def test_async_wrappers_create_success_and_error(self):
        from ai.services.log_writer import LogWriter

        writer = LogWriter()
        now = timezone.now()
        log = async_to_sync(writer.create)(
            user=None,
            username="u",
            external_user_id="",
            user_full_name="",
            client_id="cid",
            source=AIRequestLog.SOURCE_WEBSOCKET,
            mode=AIRequestLog.MODE_CHAT,
            sent_at=now,
            model_names=["M"],
            message="hello",
            programming_language_id=None,
            programming_language_name="",
            topic_id=None,
            topic_name="",
            prompt_id=None,
            prompt_name="",
        )
        self.assertIsNotNone(log.pk)

        async_to_sync(writer.update_success)(log, "ok", 5, "M", now, prompt_tokens=2)
        log.refresh_from_db()
        self.assertEqual(log.status, AIRequestLog.STATUS_SUCCESS)
        self.assertEqual(log.tokens, 5)
        self.assertEqual(log.tokens_prompt, 2)

        async_to_sync(writer.update_error)(log, "friendly", "detailed", now)
        log.refresh_from_db()
        self.assertEqual(log.status, AIRequestLog.STATUS_ERROR)
        self.assertEqual(log.response_text, "friendly")
        self.assertEqual(log.error_message, "detailed")


class ModelHealthCovTests(TestCase):
    def test_kimi_autorecovery_annotation_error_is_swallowed(self):
        from ai.services.model_health import _maybe_autorecover_kimi

        window = date(2026, 1, 1)
        AIModelAvailability.objects.create(
            window_date=window, model_key="Web_Kimi", model_title="t",
            is_available=False, last_message="down",
        )
        with patch("ai.services.model_health.restart_kimi_bot_pool", return_value=True), \
                patch("ai.services.model_health._check_one_model",
                      return_value={"is_available": True}), \
                patch("ai.services.model_health.time.sleep"), \
                patch.object(AIModelAvailability, "save", side_effect=RuntimeError("db")), \
                patch("ai.services.model_health.logger.warning") as warning:
            _maybe_autorecover_kimi({}, window)
        warning.assert_called_once()

    def test_status_rows_capabilities_fallback(self):
        from ai.services import model_health

        item = {"key": "K", "title": "T", "capabilities": None}
        with patch.object(model_health, "get_all_model_options", return_value=[item]), \
                patch.object(model_health, "_user_model_options_for_status", return_value=[]), \
                patch.object(model_health.registry, "billing", return_value="free"), \
                patch.object(model_health.registry, "capabilities",
                             return_value={"chat": True}), \
                patch.object(model_health.registry, "implemented", return_value={}):
            rows = model_health.get_model_status_rows()
        self.assertEqual(rows[0]["capabilities"], {"chat": True})


class ModelStatsCovTests(SimpleTestCase):
    def test_empty_inputs(self):
        from ai.services.model_stats import (
            get_model_stats_map, record_batch_solve_stats,
        )

        self.assertIsNone(record_batch_solve_stats([]))
        self.assertEqual(get_model_stats_map([], language_id=None), {})
        self.assertEqual(get_model_stats_map([""], language_id=1), {})


# ---------------------------------------------------------------------------
# ai/services/onboarding.py, prompt_debug.py, task_developers.py,
# github_pr_tasks.py, prompt_resolver.py
# ---------------------------------------------------------------------------


class OnboardingCovTests(SimpleTestCase):
    def test_invalid_scope_and_non_dict_body(self):
        from ai.services.onboarding import (
            scope_from_request_body, should_show_wizard,
        )

        self.assertFalse(should_show_wizard(None, "bogus"))
        self.assertIsNone(scope_from_request_body(b"[1, 2]"))
        self.assertIsNone(scope_from_request_body(b'"hello"'))

    def test_user_basics_seen_query_error_returns_false(self):
        from ai.services import onboarding

        user = SimpleNamespace(is_authenticated=True, pk=1)
        with patch.object(AIWizardSeen.objects, "filter",
                          side_effect=RuntimeError("no table")), \
                patch.object(onboarding.logger, "exception"):
            self.assertFalse(onboarding.user_basics_seen(user, "solve"))


class OnboardingDbCovTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="wizard_cov", password="x",
        )

    def test_should_show_wizard_false_when_disabled_row(self):
        from ai.services.onboarding import should_show_wizard

        AIWizardSeen.objects.create(user=self.user, scope="disabled")
        self.assertFalse(should_show_wizard(self.user, "chat"))

    def test_record_wizard_seen_swallows_error(self):
        from ai.services import onboarding

        with patch.object(AIWizardSeen.objects, "update_or_create",
                          side_effect=RuntimeError("db")), \
                patch.object(onboarding.logger, "exception") as log_exc:
            onboarding.record_wizard_seen(self.user, "chat")
        log_exc.assert_called_once()


class PromptDebugCovTests(SimpleTestCase):
    def test_is_fixed_empty_attempts(self):
        from ai.services.prompt_debug import is_fixed

        self.assertFalse(is_fixed({"committed": True, "attempts": []}))

    def test_sanitize_addition_truncates_long_text(self):
        from ai.services.prompt_debug import (
            PROMPT_DEBUG_ADDITION_MAX, sanitize_addition,
        )

        result = sanitize_addition("a" * 2000)
        self.assertEqual(len(result), PROMPT_DEBUG_ADDITION_MAX)

    def test_clip_non_positive_limit(self):
        from ai.services.prompt_debug import _clip

        self.assertEqual(_clip("abc", 0), "")

    def test_format_test_data_skips_non_dict(self):
        from ai.services.prompt_debug import format_test_data

        result = format_test_data(["not a dict", {"test_number": 1, "input": "a"}])
        self.assertIn("Тест 1", result)

    def test_build_debug_message_stops_at_budget(self):
        from ai.services.prompt_debug import build_debug_message

        text = build_debug_message(
            current_prompt="a" * 3000,
            dl_comment="b" * 2000,
            test_data=[
                {"test_number": i, "input": "c" * 500}
                for i in range(1, 4)
            ],
            code="d" * 2000,
            task_statement="e" * 1000,
            raw_response="f" * 1000,
        )
        self.assertIn("=== КОД МОДЕЛИ ===", text)
        self.assertNotIn("=== УСЛОВИЕ ЗАДАЧИ ===", text)

    def test_commit_no_clean_additions(self):
        from ai.services.prompt_debug import commit_prompt_additions

        ok, error, info = commit_prompt_additions(
            1, ["", "short"], user=None,
        )
        self.assertFalse(ok)
        self.assertIn("Нет текста дополнения", error)
        self.assertEqual(info, {})


class PromptDebugDbCovTests(TestCase):
    def test_commit_missing_prompt(self):
        from ai.services.prompt_debug import commit_prompt_additions

        ok, error, info = commit_prompt_additions(
            999999, ["Достаточно длинное дополнение к промпту."], user=None,
        )
        self.assertFalse(ok)
        self.assertEqual(error, "Промпт не найден")
        self.assertEqual(info, {})


class TaskDevelopersCovTests(SimpleTestCase):
    def test_none_user_short_circuits(self):
        from ai.services import task_developers

        self.assertFalse(task_developers.is_developer_member(None))
        self.assertFalse(task_developers.has_active_tasks(None))
        self.assertFalse(task_developers.ensure_task_developer(None))
        self.assertFalse(task_developers.release_task_developer_if_idle(None))
        self.assertIsNone(task_developers.clear_auto_grant(None))


class GithubPrTasksCovTests(SimpleTestCase):
    def test_empty_login_or_title_rejected(self):
        from ai.services.github_pr_tasks import match_pr_to_task

        self.assertFalse(match_pr_to_task(author_login="", title="T").allowed)
        self.assertFalse(match_pr_to_task(author_login="nick", title="").allowed)


class PromptResolverCovTests(SimpleTestCase):
    def test_resolve_text_none_prompt_returns_none(self):
        from ai.services.prompt_resolver import PromptResolver

        resolver = PromptResolver()
        with patch.object(resolver, "_get_prompt", new=AsyncMock(return_value=None)):
            self.assertIsNone(
                async_to_sync(resolver.resolve_text)("77"),
            )
