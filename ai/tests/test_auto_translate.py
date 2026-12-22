"""Тесты для ai/services/auto_translate.py и management-команды auto_translate."""

from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from ai.models import Prompt, SharedPrompt, Topic
from ai.services import auto_translate as at


class PlaceholderTests(SimpleTestCase):
    def test_protect_replaces_each_placeholder_in_order(self):
        protected, placeholders = at._protect_placeholders(
            "Привет {language}, {язык} и {topic}!"
        )
        self.assertEqual(protected, "Привет @@PH0@@, @@PH1@@ и @@PH2@@!")
        self.assertEqual(placeholders, ["{language}", "{язык}", "{topic}"])

    def test_protect_duplicate_placeholders_get_distinct_markers(self):
        protected, placeholders = at._protect_placeholders("{x} and {x}")
        self.assertEqual(protected, "@@PH0@@ and @@PH1@@")
        self.assertEqual(placeholders, ["{x}", "{x}"])

    def test_restore_placeholders_handles_upper_and_lowercase_markers(self):
        restored = at._restore_placeholders(
            "Bonjour @@PH0@@ et @@ph1@@", ["{язык}", "{тема}"]
        )
        self.assertEqual(restored, "Bonjour {язык} et {тема}")

    def test_protect_restore_roundtrip(self):
        text = "Solve {task} in {язык}: {topic}"
        protected, placeholders = at._protect_placeholders(text)
        self.assertNotIn("{", protected)
        self.assertEqual(at._restore_placeholders(protected, placeholders), text)
        self.assertEqual(
            at._restore_placeholders(protected.lower(), placeholders),
            text.lower(),
        )


class StripExtraTests(SimpleTestCase):
    def test_strips_whitespace_and_surrounding_quotes(self):
        cases = {
            '  "Hello"  ': "Hello",
            "'Bonjour'": "Bonjour",
            "«Привет»": "Привет",
            "“Hello”": "Hello",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(at._strip_extra(raw), expected)

    def test_empty_and_plain_text(self):
        self.assertEqual(at._strip_extra(""), "")
        self.assertEqual(at._strip_extra("   "), "")
        self.assertEqual(at._strip_extra("Обычный текст"), "Обычный текст")

    def test_rejects_api_error_patterns_case_insensitively(self):
        for raw in (
            "Ошибка API при переводе",
            "ОШИБКА API",
            "Код 429: too many requests",
            "код 410",
            "Timeout connecting to host",
            "Rate Limit exceeded",
            "Unauthorized access",
            "Сервис недоступен",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(at._strip_extra(raw), "")

    def test_unmatched_quote_is_not_stripped(self):
        self.assertEqual(at._strip_extra('"Hello'), '"Hello')
        self.assertEqual(at._strip_extra("Hello\""), "Hello\"")


class TranslateChunkTests(SimpleTestCase):
    def test_uses_google_translator_with_config_proxies(self):
        proxies = {"http": "http://proxy:3128", "https": "http://proxy:3128"}
        with patch("deep_translator.GoogleTranslator") as translator_cls, patch(
            "ai.model_clients.config.proxies", proxies
        ):
            translator_cls.return_value.translate.return_value = "Hello"
            result = at._translate_chunk("Привет", "en")

        self.assertEqual(result, "Hello")
        translator_cls.assert_called_once_with(
            source="auto", target="en", proxies=proxies
        )
        translator_cls.return_value.translate.assert_called_once_with("Привет")

    def test_none_translation_becomes_empty_string(self):
        with patch("deep_translator.GoogleTranslator") as translator_cls, patch(
            "ai.model_clients.config.proxies", None
        ):
            translator_cls.return_value.translate.return_value = None
            result = at._translate_chunk("Привет", "fr")

        self.assertEqual(result, "")
        translator_cls.assert_called_once_with(source="auto", target="fr", proxies=None)


class SplitByParagraphsTests(SimpleTestCase):
    def test_short_text_returns_single_chunk(self):
        self.assertEqual(at._split_by_paragraphs("Короткий текст", max_len=100),
                         ["Короткий текст"])

    def test_empty_text_returns_single_empty_chunk(self):
        self.assertEqual(at._split_by_paragraphs("", max_len=10), [""])

    def test_splits_on_paragraph_boundaries(self):
        p1 = "a" * 30
        p2 = "b" * 30
        p3 = "c" * 30
        chunks = at._split_by_paragraphs(f"{p1}\n\n{p2}\n\n{p3}", max_len=70)
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0], f"{p1}\n\n{p2}")
        self.assertEqual(chunks[1], p3)
        for c in chunks:
            self.assertLessEqual(len(c), 70)

    def test_long_paragraph_split_by_lines(self):
        lines = ["x" * 20 for _ in range(5)]
        para = "\n".join(lines)
        chunks = at._split_by_paragraphs(para, max_len=50)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("\n".join(chunks), para)
        for c in chunks:
            self.assertLessEqual(len(c), 50)

    def test_long_single_line_hard_split(self):
        line = "z" * 130
        chunks = at._split_by_paragraphs(line, max_len=50)
        self.assertEqual([len(c) for c in chunks], [50, 50, 30])
        self.assertEqual("".join(chunks), line)

    def test_large_paragraph_with_long_line_between_short_lines(self):
        text = "short\n" + ("y" * 120) + "\nend"
        chunks = at._split_by_paragraphs(text, max_len=50)
        for c in chunks:
            self.assertLessEqual(len(c), 50)
        self.assertIn("short", chunks[0])
        self.assertEqual("".join(chunks).replace("\n", ""),
                         text.replace("\n", ""))


class TranslateTextTests(SimpleTestCase):
    def test_empty_or_whitespace_returns_empty(self):
        with patch.object(at, "_translate_chunk") as chunk:
            self.assertEqual(at.translate_text("", "en"), "")
            self.assertEqual(at.translate_text("   \n  ", "en"), "")
        chunk.assert_not_called()

    def test_unsupported_language_returns_empty(self):
        with patch.object(at, "_translate_chunk") as chunk:
            self.assertEqual(at.translate_text("Привет", "de"), "")
        chunk.assert_not_called()

    def test_success_calls_chunk_with_target_lang(self):
        with patch.object(at, "_translate_chunk", return_value="Hello") as chunk:
            result = at.translate_text("Привет", "en")
        self.assertEqual(result, "Hello")
        chunk.assert_called_once_with("Привет", "en")

    def test_ru_target_is_supported(self):
        with patch.object(at, "_translate_chunk", return_value="Привет") as chunk:
            self.assertEqual(at.translate_text("Hello", "ru"), "Привет")
        chunk.assert_called_once_with("Hello", "ru")

    def test_placeholders_preserved_and_lowercase_markers_restored(self):
        with patch.object(
            at, "_translate_chunk", return_value="Solve @@ph0@@ in @@PH1@@"
        ):
            result = at.translate_text("Реши {task} на {язык}", "en")
        self.assertEqual(result, "Solve {task} in {язык}")

    def test_long_text_is_chunked_and_joined_with_blank_line(self):
        p1, p2, p3 = "a" * 1500, "b" * 1500, "c" * 1500
        text = f"{p1}\n\n{p2}\n\n{p3}"
        with patch.object(at, "_translate_chunk", side_effect=["A", "B", "C"]) as chunk:
            result = at.translate_text(text, "en")
        self.assertEqual(result, "A\n\nB\n\nC")
        self.assertEqual(chunk.call_count, 3)
        for c in chunk.call_args_list:
            self.assertLessEqual(len(c.args[0]), 2000)

    def test_retries_once_on_empty_translation(self):
        with patch.object(at, "_translate_chunk", side_effect=["", "Hello"]) as chunk, \
                patch("time.sleep") as sleep:
            result = at.translate_text("Привет", "en")
        self.assertEqual(result, "Hello")
        self.assertEqual(chunk.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_failure_after_retry_returns_empty(self):
        with patch.object(at, "_translate_chunk", side_effect=["", ""]) as chunk, \
                patch("time.sleep"):
            result = at.translate_text("Привет", "en")
        self.assertEqual(result, "")
        self.assertEqual(chunk.call_count, 2)

    def test_failure_on_later_chunk_returns_empty(self):
        p1, p2 = "a" * 1500, "b" * 1500
        with patch.object(at, "_translate_chunk", side_effect=["A", "", ""]) as chunk, \
                patch("time.sleep"):
            result = at.translate_text(f"{p1}\n\n{p2}", "fr")
        self.assertEqual(result, "")
        self.assertEqual(chunk.call_count, 3)

    def test_exception_returns_empty(self):
        with patch.object(at, "_translate_chunk", side_effect=RuntimeError("boom")), \
                patch("time.sleep") as sleep:
            result = at.translate_text("Привет", "en")
        self.assertEqual(result, "")
        sleep.assert_not_called()

    def test_error_pattern_in_translation_returns_empty(self):
        with patch.object(at, "_translate_chunk", return_value="Rate limit exceeded"):
            self.assertEqual(at.translate_text("Привет", "en"), "")


class GetFieldTests(SimpleTestCase):
    def test_prefers_suffix_field(self):
        obj = SimpleNamespace(topic_name_ru="Тема", topic_name_en="Topic")
        self.assertEqual(at._get_field(obj, "topic_name", "en"), "Topic")

    def test_falls_back_to_ru_when_suffix_empty(self):
        obj = SimpleNamespace(topic_name_ru="Тема", topic_name_en="")
        self.assertEqual(at._get_field(obj, "topic_name", "fr"), "Тема")

    def test_returns_empty_when_nothing_set(self):
        obj = SimpleNamespace(topic_name_ru="", topic_name_en="")
        self.assertEqual(at._get_field(obj, "topic_name", "en"), "")
        self.assertEqual(at._get_field(SimpleNamespace(), "topic_name", "en"), "")


class SetFieldTests(SimpleTestCase):
    def test_sets_empty_field(self):
        topic = Topic(topic_name_ru="Тема")
        self.assertTrue(at._set_field(topic, "topic_name", "en", "Topic", overwrite=False))
        self.assertEqual(topic.topic_name_en, "Topic")

    def test_skips_existing_when_not_overwrite(self):
        topic = Topic(topic_name_en="Old")
        self.assertFalse(at._set_field(topic, "topic_name", "en", "New", overwrite=False))
        self.assertEqual(topic.topic_name_en, "Old")

    def test_overwrites_existing_when_requested(self):
        topic = Topic(topic_name_en="Old")
        self.assertTrue(at._set_field(topic, "topic_name", "en", "New", overwrite=True))
        self.assertEqual(topic.topic_name_en, "New")

    def test_whitespace_only_current_is_treated_as_empty(self):
        topic = Topic(topic_name_en="   ")
        self.assertTrue(at._set_field(topic, "topic_name", "en", "New", overwrite=False))
        self.assertEqual(topic.topic_name_en, "New")

    def test_empty_new_value_returns_false(self):
        topic = Topic(topic_name_en="")
        self.assertFalse(at._set_field(topic, "topic_name", "en", "   ", overwrite=True))
        self.assertEqual(topic.topic_name_en, "")

    def test_truncates_to_charfield_max_length(self):
        topic = Topic()
        long_value = "x" * 300
        self.assertTrue(at._set_field(topic, "topic_name", "en", long_value, overwrite=True))
        self.assertEqual(len(topic.topic_name_en), 255)

    def test_textfield_is_not_truncated(self):
        prompt = Prompt()
        long_value = "y" * 5000
        self.assertTrue(
            at._set_field(prompt, "prompt_text", "en", long_value, overwrite=True)
        )
        self.assertEqual(len(prompt.prompt_text_en), 5000)

    def test_object_without_meta_field_still_sets_attribute(self):
        obj = SimpleNamespace()
        obj._meta = MagicMock()
        obj._meta.get_field.side_effect = ValueError("no field")
        self.assertTrue(at._set_field(obj, "topic_name", "en", "Topic", overwrite=False))
        self.assertEqual(obj.topic_name_en, "Topic")


class GetTranslatableModelsTests(SimpleTestCase):
    def setUp(self):
        at._TRANSLATABLE_MODELS.clear()

    def tearDown(self):
        at._TRANSLATABLE_MODELS.clear()

    def test_registers_expected_models_and_caches(self):
        models = at.get_translatable_models()
        self.assertEqual(
            models,
            [
                (Topic, ["topic_name"]),
                (SharedPrompt, ["prompt_name", "prompt_text"]),
                (Prompt, ["prompt_name", "prompt_text"]),
            ],
        )
        self.assertIs(at.get_translatable_models(), models)
        self.assertEqual(len(models), 3)

    def test_custom_registration_is_returned_as_is(self):
        at._register_translatable(Topic, ["topic_name"])
        self.assertEqual(
            at.get_translatable_models(), [(Topic, ["topic_name"])]
        )


class TranslateObjectTests(TestCase):
    def setUp(self):
        at._TRANSLATABLE_MODELS.clear()

    def tearDown(self):
        at._TRANSLATABLE_MODELS.clear()

    def test_no_source_skips_translation(self):
        topic = Topic(topic_name_ru="")
        with patch.object(at, "translate_text") as translate, patch.object(
            topic, "save"
        ) as save:
            results = at.translate_object(topic, ["topic_name"])
        self.assertEqual(results, {})
        translate.assert_not_called()
        save.assert_not_called()

    def test_existing_translation_skipped(self):
        topic = Topic(
            topic_name_ru="Тема", topic_name_en="Topic", topic_name_fr="Thème"
        )
        with patch.object(at, "translate_text") as translate, patch.object(
            topic, "save"
        ) as save:
            results = at.translate_object(topic, ["topic_name"])
        self.assertEqual(
            results,
            {
                "topic_name_en": "skipped (already set)",
                "topic_name_fr": "skipped (already set)",
            },
        )
        translate.assert_not_called()
        save.assert_not_called()

    def test_translates_missing_fields_and_saves(self):
        topic = Topic.objects.create(topic_name_ru="Циклы")
        with patch.object(
            at, "translate_text", side_effect=["Loops", "Boucles"]
        ) as translate:
            results = at.translate_object(topic, ["topic_name"])

        self.assertEqual(
            results,
            {"topic_name_en": "Loops", "topic_name_fr": "Boucles"},
        )
        self.assertEqual(translate.call_args_list[0].args, ("Циклы", "en"))
        self.assertEqual(translate.call_args_list[1].args, ("Циклы", "fr"))
        topic.refresh_from_db()
        self.assertEqual(topic.topic_name_en, "Loops")
        self.assertEqual(topic.topic_name_fr, "Boucles")

    def test_overwrite_replaces_existing_and_saves(self):
        topic = Topic.objects.create(
            topic_name_ru="Циклы", topic_name_en="Old", topic_name_fr="Ancien"
        )
        with patch.object(
            at, "translate_text", side_effect=["Loops", "Boucles"]
        ) as translate:
            results = at.translate_object(
                topic, ["topic_name"], target_langs=("en",), overwrite=True
            )

        self.assertEqual(results, {"topic_name_en": "Loops"})
        translate.assert_called_once_with("Циклы", "en")
        topic.refresh_from_db()
        self.assertEqual(topic.topic_name_en, "Loops")
        self.assertEqual(topic.topic_name_fr, "Ancien")

    def test_target_langs_filter(self):
        topic = Topic.objects.create(topic_name_ru="Циклы")
        with patch.object(at, "translate_text", return_value="Boucles"):
            results = at.translate_object(
                topic, ["topic_name"], target_langs=("fr",)
            )
        self.assertEqual(results, {"topic_name_fr": "Boucles"})
        topic.refresh_from_db()
        self.assertEqual(topic.topic_name_en, "")
        self.assertEqual(topic.topic_name_fr, "Boucles")

    def test_failed_translation_does_not_save(self):
        topic = Topic(topic_name_ru="Циклы")
        with patch.object(at, "translate_text", return_value="") as translate, \
                patch.object(topic, "save") as save:
            results = at.translate_object(topic, ["topic_name"])
        self.assertEqual(
            results,
            {"topic_name_en": "failed", "topic_name_fr": "failed"},
        )
        self.assertEqual(translate.call_count, 2)
        save.assert_not_called()

    def test_saves_once_for_multiple_fields(self):
        prompt = SharedPrompt(prompt_name_ru="Имя", prompt_text_ru="Текст")
        with patch.object(
            at, "translate_text", side_effect=["Name", "Nom", "Text", "Texte"]
        ), patch.object(prompt, "save") as save:
            results = at.translate_object(prompt, ["prompt_name", "prompt_text"])
        self.assertEqual(
            results,
            {
                "prompt_name_en": "Name",
                "prompt_name_fr": "Nom",
                "prompt_text_en": "Text",
                "prompt_text_fr": "Texte",
            },
        )
        save.assert_called_once()


class AutoTranslateCommandTests(TestCase):
    def setUp(self):
        self.models_patch = patch(
            "ai.services.auto_translate.get_translatable_models",
            return_value=[(Topic, ["topic_name"])],
        )
        self.models_patch.start()
        self.addCleanup(self.models_patch.stop)

    def test_dry_run_missing_fields(self):
        missing = Topic.objects.create(topic_name_ru="Циклы")
        Topic.objects.create(
            topic_name_ru="Все", topic_name_en="All", topic_name_fr="Tous"
        )
        out = StringIO()
        with patch("ai.services.auto_translate.translate_object") as translate:
            call_command("auto_translate", "--dry-run", stdout=out)
        text = out.getvalue()
        self.assertIn(f"ID={missing.pk}", text)
        self.assertIn("needs: topic_name_en, topic_name_fr", text)
        self.assertIn("all fields set", text)
        self.assertIn("Done: 0 translated, 1 skipped, 0 failed", text)
        translate.assert_not_called()
        missing.refresh_from_db()
        self.assertEqual(missing.topic_name_en, "")

    def test_dry_run_all_fields_set(self):
        Topic.objects.create(
            topic_name_ru="Все", topic_name_en="All", topic_name_fr="Tous"
        )
        out = StringIO()
        call_command("auto_translate", "--dry-run", stdout=out)
        text = out.getvalue()
        self.assertNotIn("needs:", text)
        self.assertIn("all fields set", text)
        self.assertIn("Done: 0 translated, 1 skipped, 0 failed", text)

    def test_dry_run_overwrite_lists_all_fields(self):
        Topic.objects.create(
            topic_name_ru="Все", topic_name_en="All", topic_name_fr="Tous"
        )
        out = StringIO()
        call_command("auto_translate", "--dry-run", "--overwrite", stdout=out)
        text = out.getvalue()
        self.assertIn("needs: topic_name_en, topic_name_fr", text)
        self.assertIn("Done: 0 translated, 0 skipped, 0 failed", text)

    def test_dry_run_lang_filter(self):
        Topic.objects.create(topic_name_ru="Циклы")
        out = StringIO()
        call_command("auto_translate", "--dry-run", "--lang", "en", stdout=out)
        text = out.getvalue()
        self.assertIn("needs: topic_name_en", text)
        self.assertNotIn("topic_name_fr", text)

    def test_translates_objects_and_prints_summary(self):
        topic = Topic.objects.create(topic_name_ru="Циклы")
        out = StringIO()
        with patch(
            "ai.services.auto_translate.translate_object",
            return_value={
                "topic_name_en": "Loops",
                "topic_name_fr": "Boucles",
            },
        ) as translate:
            call_command("auto_translate", stdout=out)
        text = out.getvalue()
        self.assertIn("translated ✓", text)
        self.assertIn("Done: 2 translated, 0 skipped, 0 failed", text)
        translate.assert_called_once()
        args, kwargs = translate.call_args
        self.assertEqual(args, (topic, ["topic_name"]))
        self.assertIsNone(kwargs["target_langs"])
        self.assertFalse(kwargs["overwrite"])

    def test_result_branches_and_counts(self):
        t_trans = Topic.objects.create(topic_name_ru="Перевод")
        t_skip = Topic.objects.create(topic_name_ru="Пропуск")
        t_fail = Topic.objects.create(topic_name_ru="Ошибка")
        mapping = {
            t_trans.pk: {"topic_name_en": "Translated"},
            t_skip.pk: {
                "topic_name_en": "skipped (already set)",
                "topic_name_fr": "skipped (already set)",
            },
            t_fail.pk: {
                "topic_name_en": "failed",
                "topic_name_fr": "skipped (already set)",
            },
        }

        def fake_translate(obj, *args, **kwargs):
            return mapping[obj.pk]

        out = StringIO()
        with patch(
            "ai.services.auto_translate.translate_object",
            side_effect=fake_translate,
        ):
            call_command("auto_translate", stdout=out)
        text = out.getvalue()
        self.assertIn("translated ✓", text)
        self.assertIn("skipped (already set)", text)
        self.assertIn("FAILED", text)
        self.assertIn("Done: 1 translated, 3 skipped, 1 failed", text)

    def test_passes_lang_and_overwrite_options(self):
        Topic.objects.create(topic_name_ru="Циклы")
        out = StringIO()
        with patch(
            "ai.services.auto_translate.translate_object",
            return_value={"topic_name_fr": "Boucles"},
        ) as translate:
            call_command(
                "auto_translate", "--lang", "fr", "--overwrite", stdout=out
            )
        _, kwargs = translate.call_args
        self.assertEqual(kwargs["target_langs"], ("fr",))
        self.assertTrue(kwargs["overwrite"])
        self.assertIn("Done: 1 translated, 0 skipped, 0 failed", out.getvalue())

    def test_model_filter_limits_processed_models(self):
        Topic.objects.create(topic_name_ru="Циклы")
        Prompt.objects.create(prompt_name_ru="Промпт", prompt_text_ru="Текст")
        out = StringIO()
        with patch(
            "ai.services.auto_translate.get_translatable_models",
            return_value=[
                (Topic, ["topic_name"]),
                (Prompt, ["prompt_name", "prompt_text"]),
            ],
        ):
            call_command("auto_translate", "--model", "Prompt", "--dry-run", stdout=out)
        text = out.getvalue()
        self.assertIn("[Prompt] 1 record(s)", text)
        self.assertNotIn("[Topic]", text)
        self.assertIn("prompt_name_en", text)
        self.assertIn("prompt_text_fr", text)
