from unittest.mock import patch

from django.test import TestCase

from ai.models import Prompt, PromptTranslationTask, SharedPrompt, Topic


def _echo_handler(captured=None):
    async def handler(prompt, conv_id):
        if captured is not None:
            captured.append(prompt)
        marker = "\n\nТекст:\n"
        idx = prompt.find(marker)
        payload = prompt[idx + len(marker):] if idx >= 0 else prompt
        return (payload, 0)
    return handler


class PromptTranslationServiceTests(TestCase):
    def test_protects_placeholders_fences_and_inline_code(self):
        from ai.services.prompt_translation import translate_text

        source = (
            "Реши задачу на {language} по теме {тема}.\n\n```c\nint a[100];\n```\n"
            "Используй `{message}` как вход."
        )
        with patch(
            "ai.services.prompt_translation.registry.handler",
            return_value=_echo_handler(),
        ):
            translated = translate_text(source, "ru", "en")
        self.assertEqual(translated, source)
        self.assertNotIn("@@PH", translated)

    def test_dropped_placeholder_raises(self):
        from ai.services.prompt_translation import translate_text

        async def handler(prompt, conv_id):
            return ("Перевод без маркера", 0)

        with patch(
            "ai.services.prompt_translation.registry.handler",
            return_value=handler,
        ):
            with self.assertRaises(RuntimeError):
                translate_text("Текст {message}", "ru", "en")

    def test_cleans_think_prefix_and_quotes(self):
        from ai.services.prompt_translation import translate_text

        async def handler(prompt, conv_id):
            return ("<think>рассуждаю</think>\nTranslation: \"Hello world\"", 0)

        with patch(
            "ai.services.prompt_translation.registry.handler",
            return_value=handler,
        ):
            self.assertEqual(translate_text("Привет мир", "ru", "en"), "Hello world")

    def test_detects_changed_language_and_priority(self):
        from ai.services.prompt_translation import detect_source_language

        prompt = Prompt(
            prompt_name_ru="Имя", prompt_text_ru="РУ",
            prompt_name_en="Name", prompt_text_en="EN",
            prompt_text_fr="FR",
        )
        self.assertEqual(
            detect_source_language(prompt, "prompt", ["prompt_text_fr"]), "fr",
        )
        self.assertEqual(detect_source_language(prompt, "prompt"), "ru")
        self.assertEqual(
            detect_source_language(prompt, "prompt", ["mode"]), "ru",
        )


class PromptTranslationQueueTests(TestCase):
    def setUp(self):
        self.prompt = Prompt.objects.create(
            prompt_name_ru="Решить задачу",
            prompt_text_ru="Текст {message}",
        )

    def _run_with_handler(self, handler):
        with patch(
            "ai.services.prompt_translation.registry.handler",
            return_value=handler,
        ):
            done = __import__(
                "ai.services.prompt_translation", fromlist=["process_next_translation_task"],
            ).process_next_translation_task()
        return done

    def test_process_translates_only_other_two_languages(self):
        from ai.services.prompt_translation import schedule_translation

        task = schedule_translation(self.prompt, "prompt")
        self.assertEqual(task.source_lang, "ru")
        self.assertEqual(sorted(task.targets), ["en", "fr"])
        self.assertTrue(self._run_with_handler(_echo_handler()))

        self.prompt.refresh_from_db()
        self.assertEqual(self.prompt.prompt_name_ru, "Решить задачу")
        self.assertEqual(self.prompt.prompt_name_en, "Решить задачу")
        self.assertEqual(self.prompt.prompt_name_fr, "Решить задачу")
        self.assertEqual(self.prompt.prompt_text_en, "Текст {message}")
        self.assertEqual(self.prompt.prompt_text_fr, "Текст {message}")
        task.refresh_from_db()
        self.assertEqual(task.status, PromptTranslationTask.STATUS_DONE)

    def test_new_save_cancels_previous_task(self):
        from ai.services.prompt_translation import schedule_translation

        first = schedule_translation(self.prompt, "prompt")
        second = schedule_translation(self.prompt, "prompt")
        first.refresh_from_db()
        self.assertEqual(first.status, PromptTranslationTask.STATUS_CANCELLED)
        self.assertEqual(second.status, PromptTranslationTask.STATUS_PENDING)

    def test_stale_source_hash_cancels_without_writing(self):
        from ai.services.prompt_translation import schedule_translation

        task = schedule_translation(self.prompt, "prompt")
        Prompt.objects.filter(pk=self.prompt.pk).update(prompt_text_ru="Новый текст")
        self.assertTrue(self._run_with_handler(_echo_handler()))
        task.refresh_from_db()
        self.assertEqual(task.status, PromptTranslationTask.STATUS_CANCELLED)
        self.prompt.refresh_from_db()
        self.assertEqual(self.prompt.prompt_text_en, "")

    def test_translation_failure_marks_task_failed_and_keeps_object(self):
        from ai.services.prompt_translation import schedule_translation

        async def broken(prompt, conv_id):
            raise RuntimeError("model down")

        task = schedule_translation(self.prompt, "prompt")
        self.assertTrue(self._run_with_handler(broken))
        task.refresh_from_db()
        self.assertEqual(task.status, PromptTranslationTask.STATUS_FAILED)
        self.assertIn("model down", task.error)
        self.prompt.refresh_from_db()
        self.assertEqual(self.prompt.prompt_text_en, "")
        self.assertEqual(self.prompt.prompt_text_ru, "Текст {message}")

    def test_no_source_text_means_no_task(self):
        from ai.services.prompt_translation import schedule_translation

        empty = Prompt.objects.create()
        self.assertIsNone(schedule_translation(empty, "prompt"))

    def test_requeue_stale_running_tasks(self):
        from ai.services.prompt_translation import requeue_stale_translation_tasks

        task = PromptTranslationTask.objects.create(
            object_type="prompt", object_id=self.prompt.pk,
            source_lang="ru", targets=["en", "fr"], source_hash="x",
            status=PromptTranslationTask.STATUS_RUNNING,
        )
        self.assertEqual(requeue_stale_translation_tasks(), 1)
        task.refresh_from_db()
        self.assertEqual(task.status, PromptTranslationTask.STATUS_PENDING)

    def test_topic_and_shared_prompt_specs(self):
        from ai.services.prompt_translation import schedule_translation

        lang = __import__("ai.models", fromlist=["ProgrammingLanguage"]).ProgrammingLanguage.objects.create(
            language_name="Pascal",
        )
        topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=lang,
        )
        task = schedule_translation(topic, "topic")
        self.assertEqual(task.source_lang, "ru")
        self.assertEqual(sorted(task.targets), ["en", "fr"])
        shared = SharedPrompt.objects.create(
            prompt_name_ru="Общий", prompt_text_ru="Текст",
        )
        task2 = schedule_translation(shared, "shared_prompt")
        self.assertEqual(sorted(task2.targets), ["en", "fr"])
