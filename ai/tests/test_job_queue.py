"""Тесты для ai/services/job_queue.py — Redis-очереди фоновых прогонов."""

import json
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from ai.services import job_queue


class JobQueueKeysTests(SimpleTestCase):
    def test_keys_default(self):
        self.assertEqual(
            job_queue._keys(),
            (
                "ai:prompt_lab:queue",
                "ai:prompt_lab:processing",
                "ai:prompt_lab:worker:alive",
            ),
        )

    def test_keys_empty_and_whitespace_fall_back_to_default(self):
        expected = job_queue._keys()
        for value in ("", "   ", None):
            with self.subTest(value=value):
                self.assertEqual(job_queue._keys(value), expected)

    def test_keys_custom_queue_stripped(self):
        self.assertEqual(
            job_queue._keys("  arm  "),
            (
                "ai:arm:queue",
                "ai:arm:processing",
                "ai:arm:worker:alive",
            ),
        )


class JobQueueClientTests(SimpleTestCase):
    @override_settings(CHANNELS_REDIS_URL="", REDIS_URL="")
    def test_client_no_url_returns_none(self):
        self.assertIsNone(job_queue._client())

    @override_settings(CHANNELS_REDIS_URL="redis://channels:6379/0", REDIS_URL="redis://other:6379/1")
    def test_client_prefers_channels_url(self):
        with patch("redis.Redis.from_url") as from_url:
            from_url.return_value = object()
            job_queue._client()
        from_url.assert_called_once_with("redis://channels:6379/0", decode_responses=True)

    @override_settings(CHANNELS_REDIS_URL="", REDIS_URL="redis://plain:6379/2")
    def test_client_falls_back_to_redis_url(self):
        with patch("redis.Redis.from_url") as from_url:
            from_url.return_value = object()
            job_queue._client()
        from_url.assert_called_once_with("redis://plain:6379/2", decode_responses=True)


class MarkWorkerAliveTests(SimpleTestCase):
    def test_no_client_noop(self):
        with patch.object(job_queue, "_client", return_value=None):
            job_queue.mark_worker_alive()
        self.assertTrue(True)

    def test_success_sets_key_with_ttl(self):
        client = MagicMock()
        with patch.object(job_queue, "_client", return_value=client):
            job_queue.mark_worker_alive("arm")
        client.set.assert_called_once_with(
            "ai:arm:worker:alive", "1", ex=job_queue.WORKER_ALIVE_TTL,
        )

    def test_error_is_logged_and_not_raised(self):
        client = MagicMock()
        client.set.side_effect = RuntimeError("redis down")
        with patch.object(job_queue, "_client", return_value=client), \
                patch.object(job_queue.logger, "exception") as log_exc:
            job_queue.mark_worker_alive("arm")
        log_exc.assert_called_once()
        self.assertIn("arm", log_exc.call_args[0])


class WorkerAliveTests(SimpleTestCase):
    def test_no_client_returns_false(self):
        with patch.object(job_queue, "_client", return_value=None):
            self.assertFalse(job_queue.worker_alive())

    def test_true_and_false_from_exists(self):
        client = MagicMock()
        with patch.object(job_queue, "_client", return_value=client):
            client.exists.return_value = 1
            self.assertTrue(job_queue.worker_alive("arm"))
            client.exists.assert_called_with("ai:arm:worker:alive")
            client.exists.return_value = 0
            self.assertFalse(job_queue.worker_alive("arm"))
            client.exists.return_value = None
            self.assertFalse(job_queue.worker_alive("arm"))

    def test_error_returns_false(self):
        client = MagicMock()
        client.exists.side_effect = RuntimeError("boom")
        with patch.object(job_queue, "_client", return_value=client):
            self.assertFalse(job_queue.worker_alive())


class EnqueueTests(SimpleTestCase):
    def test_no_client_returns_false(self):
        with patch.object(job_queue, "_client", return_value=None):
            self.assertFalse(job_queue.enqueue({"run_id": "1"}))

    def test_success_lpushes_json(self):
        client = MagicMock()
        payload = {"run_id": "r1", "text": "привет"}
        with patch.object(job_queue, "_client", return_value=client):
            self.assertTrue(job_queue.enqueue(payload, "arm"))
        client.lpush.assert_called_once_with(
            "ai:arm:queue", json.dumps(payload, ensure_ascii=False),
        )
        raw = client.lpush.call_args[0][1]
        self.assertEqual(json.loads(raw), payload)

    def test_serialization_error_returns_false_and_logs(self):
        client = MagicMock()
        with patch.object(job_queue, "_client", return_value=client), \
                patch.object(job_queue.logger, "exception") as log_exc:
            self.assertFalse(job_queue.enqueue({"bad": object()}))
        client.lpush.assert_not_called()
        log_exc.assert_called_once()

    def test_redis_error_returns_false_and_logs(self):
        client = MagicMock()
        client.lpush.side_effect = RuntimeError("redis down")
        with patch.object(job_queue, "_client", return_value=client), \
                patch.object(job_queue.logger, "exception") as log_exc:
            self.assertFalse(job_queue.enqueue({"run_id": "1"}))
        log_exc.assert_called_once()


class ReserveTests(SimpleTestCase):
    def test_no_client_returns_none(self):
        with patch.object(job_queue, "_client", return_value=None):
            self.assertIsNone(job_queue.reserve())

    def test_empty_returns_none(self):
        client = MagicMock()
        client.brpoplpush.return_value = None
        with patch.object(job_queue, "_client", return_value=client):
            self.assertIsNone(job_queue.reserve(timeout=7, queue="arm"))
        client.brpoplpush.assert_called_once_with(
            "ai:arm:queue", "ai:arm:processing", timeout=7,
        )

    def test_empty_string_returns_none(self):
        client = MagicMock()
        client.brpoplpush.return_value = ""
        with patch.object(job_queue, "_client", return_value=client):
            self.assertIsNone(job_queue.reserve())

    def test_bad_json_removed_from_processing_and_returns_none(self):
        client = MagicMock()
        client.brpoplpush.return_value = "not-json"
        with patch.object(job_queue, "_client", return_value=client), \
                patch.object(job_queue.logger, "error") as log_err:
            self.assertIsNone(job_queue.reserve(queue="arm"))
        client.lrem.assert_called_once_with("ai:arm:processing", 1, "not-json")
        log_err.assert_called_once()

    def test_bad_json_lrem_error_swallowed(self):
        client = MagicMock()
        client.brpoplpush.return_value = "{broken"
        client.lrem.side_effect = RuntimeError("lrem failed")
        with patch.object(job_queue, "_client", return_value=client):
            self.assertIsNone(job_queue.reserve())

    def test_redis_exception_returns_none_and_logs(self):
        client = MagicMock()
        client.brpoplpush.side_effect = RuntimeError("redis down")
        with patch.object(job_queue, "_client", return_value=client), \
                patch.object(job_queue.logger, "exception") as log_exc:
            self.assertIsNone(job_queue.reserve())
        log_exc.assert_called_once()

    def test_success_returns_raw_and_payload(self):
        raw = json.dumps({"run_id": "r1", "n": 2})
        client = MagicMock()
        client.brpoplpush.return_value = raw
        with patch.object(job_queue, "_client", return_value=client):
            result = job_queue.reserve(queue="arm")
        self.assertEqual(result, (raw, {"run_id": "r1", "n": 2}))
        client.lrem.assert_not_called()

    def test_non_dict_json_payload_is_treated_as_broken(self):
        for raw in ("[]", "42", '"text"', "null"):
            with self.subTest(raw=raw):
                client = MagicMock()
                client.brpoplpush.return_value = raw
                with patch.object(job_queue, "_client", return_value=client):
                    self.assertIsNone(job_queue.reserve(queue="arm"))
                client.lrem.assert_called_once_with(
                    "ai:arm:processing", 1, raw,
                )


class AckTests(SimpleTestCase):
    def test_no_client_noop(self):
        with patch.object(job_queue, "_client", return_value=None):
            job_queue.ack("raw")

    def test_success_lrem(self):
        client = MagicMock()
        with patch.object(job_queue, "_client", return_value=client):
            job_queue.ack("raw", "arm")
        client.lrem.assert_called_once_with("ai:arm:processing", 1, "raw")

    def test_error_logged(self):
        client = MagicMock()
        client.lrem.side_effect = RuntimeError("boom")
        with patch.object(job_queue, "_client", return_value=client), \
                patch.object(job_queue.logger, "exception") as log_exc:
            job_queue.ack("raw", "arm")
        log_exc.assert_called_once()


class QueuedIdsTests(SimpleTestCase):
    def test_no_client_returns_none(self):
        with patch.object(job_queue, "_client", return_value=None):
            self.assertIsNone(job_queue.queued_ids())

    def test_merge_queue_and_processing_skips_bad_and_empty_ids(self):
        queue_items = [
            json.dumps({"run_id": "a"}),
            "not-json",
            json.dumps({"run_id": "  b  "}),
            json.dumps({"run_id": ""}),
            json.dumps({"run_id": None}),
            json.dumps({"other": 1}),
            "[]",
            "42",
        ]
        processing_items = [
            json.dumps({"run_id": "a"}),
            json.dumps({"run_id": "c"}),
            json.dumps({"run_id": 123}),
        ]
        client = MagicMock()
        client.lrange.side_effect = [queue_items, processing_items]
        with patch.object(job_queue, "_client", return_value=client):
            result = job_queue.queued_ids("arm")
        self.assertEqual(result, {"a", "b", "c", "123"})
        self.assertEqual(
            client.lrange.call_args_list,
            [
                (("ai:arm:queue", 0, -1), {}),
                (("ai:arm:processing", 0, -1), {}),
            ],
        )

    def test_redis_exception_returns_none_and_logs(self):
        client = MagicMock()
        client.lrange.side_effect = RuntimeError("redis down")
        with patch.object(job_queue, "_client", return_value=client), \
                patch.object(job_queue.logger, "exception") as log_exc:
            self.assertIsNone(job_queue.queued_ids())
        log_exc.assert_called_once()


class RequeueProcessingTests(SimpleTestCase):
    def test_no_client_returns_zero(self):
        with patch.object(job_queue, "_client", return_value=None):
            self.assertEqual(job_queue.requeue_processing(), 0)

    def test_none_returns_zero(self):
        client = MagicMock()
        client.rpoplpush.return_value = None
        with patch.object(job_queue, "_client", return_value=client):
            self.assertEqual(job_queue.requeue_processing("arm"), 0)
        client.rpoplpush.assert_called_once_with(
            "ai:arm:processing", "ai:arm:queue",
        )

    def test_moves_all_items(self):
        client = MagicMock()
        client.rpoplpush.side_effect = ["a", "b", "c", None]
        with patch.object(job_queue, "_client", return_value=client):
            self.assertEqual(job_queue.requeue_processing("arm"), 3)
        self.assertEqual(client.rpoplpush.call_count, 4)

    def test_exception_returns_count_moved_so_far(self):
        client = MagicMock()
        client.rpoplpush.side_effect = ["a", RuntimeError("redis down")]
        with patch.object(job_queue, "_client", return_value=client), \
                patch.object(job_queue.logger, "exception") as log_exc:
            self.assertEqual(job_queue.requeue_processing("arm"), 1)
        log_exc.assert_called_once()
