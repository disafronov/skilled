"""Worker task tests."""

from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch

from aiogram.methods import SendDocument
from aiogram.types import Update
from django.test import TestCase
from django_telegram_q2.telegram.models import Bot, Job

from apps.inference.models import Worker as WorkerModel
from apps.inference.tasks import worker
from apps.inference.worker import LlmWorker


def _make_update(
    *,
    update_id: int,
    chat_id: int,
    text: str,
    message_id: int = 10,
    date: int = 1,
    user_id: int = 77,
) -> Update:
    """Build a minimal aiogram Update carrying a text message."""
    return Update.model_validate(
        {
            "update_id": update_id,
            "message": {
                "message_id": message_id,
                "date": date,
                "chat": {"id": chat_id, "type": "private"},
                "from": {"id": user_id, "is_bot": False, "first_name": "User"},
                "text": text,
            },
        }
    )


def _make_command_update(
    *,
    update_id: int,
    chat_id: int,
    text: str = "/start",
    message_id: int = 10,
    entity_offset: int = 0,
    entity_length: int | None = None,
) -> Update:
    """Build an aiogram Update with an explicit bot_command message entity."""
    if entity_length is None:
        entity_length = len(text.split()[0])
    return Update.model_validate(
        {
            "update_id": update_id,
            "message": {
                "message_id": message_id,
                "date": 1,
                "chat": {"id": chat_id, "type": "private"},
                "from": {"id": 77, "is_bot": False, "first_name": "User"},
                "text": text,
                "entities": [
                    {
                        "type": "bot_command",
                        "offset": entity_offset,
                        "length": entity_length,
                    }
                ],
            },
        }
    )


def _make_callback_update(*, update_id: int, chat_id: int, data: str = "cb") -> Update:
    """Build an aiogram Update carrying a callback query."""
    return Update.model_validate(
        {
            "update_id": update_id,
            "callback_query": {
                "id": "q1",
                "from": {"id": 77, "is_bot": False, "first_name": "User"},
                "chat_instance": "ci",
                "data": data,
                "message": {
                    "message_id": 10,
                    "date": 1,
                    "chat": {"id": chat_id, "type": "private"},
                    "from": {
                        "id": 99,
                        "is_bot": True,
                        "first_name": "Bot",
                        "username": "b",
                    },
                    "text": "choose",
                },
            },
        }
    )


def _make_job(bot: Bot, *, updates: list[Update], **kwargs) -> Job:
    """Create a Job with JSON aiogram payloads (v2 contract)."""
    defaults = {
        "bot": bot,
        "chat_id": 123,
        "user_id": 77,
        "message_id": 10,
        "ack_finished_at": datetime.now(dt_timezone.utc),
        "raw_input": [u.model_dump(mode="json", exclude_none=True) for u in updates],
    }
    defaults.update(kwargs)
    return Job.objects.create(**defaults)


class WorkerTaskTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.now = datetime.now(dt_timezone.utc)
        from apps.inference.models import Profile, Provider
        from apps.library.models import Skill, Wrapper

        skill = Skill.objects.create(name="task-skill", content="s")
        wrapper = Wrapper.objects.create(name="task-wrapper", skill=skill, content="w")
        provider = Provider.objects.create(
            name="task-provider",
            api_type="openai",
            base_url="https://example.com",
            auth_token="tok",
        )
        profile = Profile.objects.create(
            provider=provider,
            name="task-profile",
            model="gpt-4o",
        )
        cls.bot = Bot.objects.create(
            name="task-bot",
            telegram_api_token="telegram-token",
            telegram_bot_id=1,
            telegram_usernames=["taskbot"],
        )
        WorkerModel.objects.create(
            bot=cls.bot,
            profile=profile,
            wrapper=wrapper,
        )

    def test_worker_returns_when_no_job_exists(self):
        worker()
        self.assertFalse(Job.objects.exists())

    @patch("apps.inference.worker.call_llm", return_value="llm output")
    def test_worker_stores_successful_output(self, call_llm_mock):
        job = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=1, chat_id=123, text="hello", message_id=10)
            ],
        )
        worker()
        job.refresh_from_db()
        self.assertIsNone(job.processing_error)
        self.assertIsNotNone(job.processing_started_at)
        self.assertIsNotNone(job.processing_finished_at)
        self.assertIsInstance(job.raw_output, list)
        self.assertEqual(len(job.raw_output), 1)
        method = job.raw_output[0]
        self.assertEqual(method["method"], "sendDocument")
        self.assertEqual(method["chat_id"], 123)
        self.assertEqual(method["reply_to_message_id"], 10)
        self.assertEqual(method["caption"], "Response is attached as a text file.")
        call_llm_mock.assert_called_once()

    @patch("apps.inference.worker.call_llm", return_value="oldest output")
    def test_worker_processes_oldest_pending_job_first(self, call_llm_mock):
        older = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=1, chat_id=123, text="older", message_id=10)
            ],
        )
        newer = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=2, chat_id=123, text="newer", message_id=11)
            ],
        )
        Job.objects.filter(pk=older.pk).update(
            created_at=self.now - timedelta(seconds=10)
        )
        Job.objects.filter(pk=newer.pk).update(created_at=self.now)
        worker()
        older.refresh_from_db()
        newer.refresh_from_db()
        self.assertIsNotNone(older.processing_finished_at)
        self.assertEqual(older.raw_output[0]["method"], "sendDocument")
        self.assertIsNone(newer.processing_finished_at)
        call_llm_mock.assert_called_once()

    @patch("apps.inference.worker.call_llm", return_value="pending output")
    def test_worker_ignores_finished_jobs_without_started_timestamp(
        self, call_llm_mock
    ):
        finished = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=1, chat_id=123, text="finished", message_id=10)
            ],
            raw_output=[
                {"method": "sendMessage", "chat_id": 123, "text": "already done"}
            ],
            processing_started_at=self.now,
            processing_finished_at=self.now,
        )
        pending = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=2, chat_id=123, text="pending", message_id=11)
            ],
        )
        Job.objects.filter(pk=finished.pk).update(
            created_at=self.now - timedelta(seconds=10)
        )
        Job.objects.filter(pk=pending.pk).update(created_at=self.now)
        worker()
        finished.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(finished.raw_output[0]["text"], "already done")
        self.assertIsNotNone(pending.processing_finished_at)
        call_llm_mock.assert_called_once()

    @patch("apps.inference.worker.call_llm", side_effect=RuntimeError("llm down"))
    def test_worker_stores_error_and_raises(self, call_llm_mock):
        job = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=1, chat_id=123, text="hello", message_id=10)
            ],
        )
        with self.assertRaisesRegex(RuntimeError, "llm down"):
            worker()
        job.refresh_from_db()
        self.assertEqual(job.processing_error, "llm down")
        self.assertIsNotNone(job.processing_finished_at)
        # package stores a delivery sequence for processing errors
        self.assertIsInstance(job.raw_output, list)

    @patch("apps.inference.worker.call_llm", side_effect=RuntimeError("llm down"))
    def test_worker_retry_after_failure_does_not_repeat_inference(self, call_llm_mock):
        """A Q2 re-delivery finds a terminal Job and must not call the LLM again."""
        job = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=1, chat_id=123, text="hello", message_id=10)
            ],
        )
        with self.assertRaisesRegex(RuntimeError, "llm down"):
            worker()
        job.refresh_from_db()
        # The exception path persists terminal processing output before re-raising.
        self.assertIsNotNone(job.processing_finished_at)
        self.assertEqual(job.raw_output[0]["method"], "sendMessage")
        self.assertIn("llm down", job.raw_output[0]["text"])

        # Simulate django-q2 re-delivering the failed task: the Job is no
        # longer ready for processing, so the retry is a no-op.
        with patch(
            "apps.inference.worker.call_llm", return_value="retried"
        ) as retry_mock:
            worker(job_pk=job.pk)
        retry_mock.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.processing_error, "llm down")
        self.assertEqual(job.raw_output[0]["method"], "sendMessage")

    @patch("apps.inference.worker.call_llm", return_value="requeued output")
    def test_worker_requeues_stale_started_job(self, call_llm_mock):
        stale_seconds = 3600
        stale_started_at = self.now - timedelta(seconds=stale_seconds + 1)
        job = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=1, chat_id=123, text="hello", message_id=10)
            ],
            processing_started_at=stale_started_at,
        )
        worker()
        job.refresh_from_db()
        self.assertIsNone(job.processing_error)
        self.assertIsNotNone(job.processing_finished_at)
        self.assertGreater(job.processing_started_at, stale_started_at)
        call_llm_mock.assert_called_once()

    @patch(
        "django_telegram_q2.telegram.worker.transaction.atomic",
        side_effect=RuntimeError("db down"),
    )
    def test_worker_raises_outer_failure(self, atomic_mock):
        with self.assertRaisesRegex(RuntimeError, "db down"):
            worker()

    @patch("django_telegram_q2.telegram.worker.logger")
    def test_worker_returns_when_job_pk_not_found(self, logger):
        worker(job_pk=9999)
        logger.debug.assert_called_once()

    @patch("apps.inference.worker.call_llm", return_value="llm output")
    def test_worker_processes_specific_job_by_pk(self, call_llm_mock):
        pending = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=1, chat_id=123, text="pending", message_id=10)
            ],
        )
        other = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=2, chat_id=456, text="other", message_id=11)
            ],
            chat_id=456,
        )
        worker(job_pk=pending.pk)
        pending.refresh_from_db()
        other.refresh_from_db()
        self.assertIsNotNone(pending.processing_finished_at)
        self.assertIsNone(other.processing_finished_at)

    def test_worker_fails_when_worker_disabled_by_pk(self):
        bot2 = Bot.objects.create(
            name="disabled-worker-bot",
            telegram_api_token="tok2",
            telegram_bot_id=2,
            telegram_usernames=["disabled"],
        )
        WorkerModel.objects.create(
            bot=bot2,
            profile=self.bot.worker.profile,
            wrapper=self.bot.worker.wrapper,
            enabled=False,
        )
        job = _make_job(
            bot2,
            updates=[
                _make_update(update_id=1, chat_id=123, text="disabled", message_id=10)
            ],
        )
        worker(job_pk=job.pk)
        job.refresh_from_db()
        self.assertIsNotNone(job.processing_finished_at)
        self.assertIn("Worker disabled", job.processing_error)

    def test_worker_fails_when_worker_missing_by_pk(self):
        bot2 = Bot.objects.create(
            name="no-worker-bot",
            telegram_api_token="tok3",
            telegram_bot_id=3,
            telegram_usernames=["noworker"],
        )
        job = _make_job(
            bot2,
            updates=[
                _make_update(update_id=1, chat_id=123, text="missing", message_id=10)
            ],
        )
        worker(job_pk=job.pk)
        job.refresh_from_db()
        self.assertIsNotNone(job.processing_finished_at)
        self.assertIn("No worker configured", job.processing_error)
        # (None, error) also persists a terminal delivery sequence.
        self.assertEqual(job.raw_output[0]["method"], "sendMessage")
        self.assertIn("No worker configured", job.raw_output[0]["text"])

    @patch("apps.inference.worker.call_llm", return_value="llm output")
    def test_worker_skips_already_finished_job_by_pk(self, call_llm_mock):
        job = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=1, chat_id=123, text="done", message_id=10)
            ],
            raw_output=[
                {"method": "sendDocument", "chat_id": 123, "document": "attach://x"}
            ],
            processing_started_at=self.now,
            processing_finished_at=self.now,
        )
        worker(job_pk=job.pk)
        call_llm_mock.assert_not_called()

    @patch("apps.inference.worker.call_llm")
    def test_worker_ignores_command_and_callback_updates(self, call_llm_mock):
        job = _make_job(
            self.bot,
            updates=[
                _make_command_update(update_id=1, chat_id=123, text="/start"),
                _make_callback_update(update_id=2, chat_id=123, data="x"),
            ],
        )
        worker(job_pk=job.pk)
        job.refresh_from_db()
        call_llm_mock.assert_not_called()
        self.assertIsNone(job.processing_error)
        self.assertIsNotNone(job.processing_finished_at)
        self.assertEqual(job.raw_output, [])

    @patch("apps.inference.worker.call_llm", return_value="combined")
    def test_worker_combines_multiple_text_updates_in_order(self, call_llm_mock):
        job = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=1, chat_id=123, text="first", message_id=10),
                _make_update(update_id=2, chat_id=123, text="second", message_id=11),
            ],
        )
        worker(job_pk=job.pk)
        call_llm_mock.assert_called_once()
        self.assertEqual(call_llm_mock.call_args.kwargs["raw_input"], "first\nsecond")

    @patch("apps.inference.worker.call_llm", return_value="ok")
    def test_worker_uses_first_supported_message_for_reply_target(self, call_llm_mock):
        job = _make_job(
            self.bot,
            updates=[
                _make_callback_update(update_id=1, chat_id=999, data="x"),
                _make_update(update_id=2, chat_id=555, text="real", message_id=42),
            ],
            chat_id=555,
            message_id=42,
        )
        worker(job_pk=job.pk)
        job.refresh_from_db()
        method = job.raw_output[0]
        self.assertEqual(method["chat_id"], 555)
        self.assertEqual(method["reply_to_message_id"], 42)

    @patch("apps.inference.worker.call_llm", return_value="x" * 5000)
    def test_long_text_response_is_sent_as_document(self, call_llm_mock):
        job = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=1, chat_id=123, text="hello", message_id=10)
            ],
        )
        worker(job_pk=job.pk)
        job.refresh_from_db()
        method = job.raw_output[0]
        self.assertEqual(method["method"], "sendDocument")
        self.assertTrue(method["document"].startswith("attach://"))

    @patch("apps.inference.worker.call_llm", return_value="<b>hi</b>")
    def test_html_response_uses_html_document(self, call_llm_mock):
        job = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=1, chat_id=123, text="hello", message_id=10)
            ],
        )
        worker(job_pk=job.pk)
        job.refresh_from_db()
        # Document name/content type are preserved by worker-side BufferedInputFile.
        # The serialized method carries attach:// reference; attachment holds filename.
        attachment = job.attachments.get()
        self.assertEqual(attachment.filename, "response.html")

    @patch("apps.inference.worker.call_llm", return_value="# title")
    def test_markdown_response_uses_markdown_document(self, call_llm_mock):
        job = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=1, chat_id=123, text="hello", message_id=10)
            ],
        )
        worker(job_pk=job.pk)
        job.refresh_from_db()
        attachment = job.attachments.get()
        self.assertEqual(attachment.filename, "response.md")

    @patch("apps.inference.worker.call_llm", return_value="plain text")
    def test_plain_text_response_uses_txt_document(self, call_llm_mock):
        job = _make_job(
            self.bot,
            updates=[
                _make_update(update_id=1, chat_id=123, text="hello", message_id=10)
            ],
        )
        worker(job_pk=job.pk)
        job.refresh_from_db()
        attachment = job.attachments.get()
        self.assertEqual(attachment.filename, "response.txt")
        self.assertEqual(bytes(attachment.content), b"plain text")


class LlmWorkerUnitTests(TestCase):
    """Direct unit tests for the new process() contract."""

    @classmethod
    def setUpTestData(cls):
        from apps.inference.models import Profile, Provider
        from apps.library.models import Skill, Wrapper

        skill = Skill.objects.create(name="u-skill", content="s")
        wrapper = Wrapper.objects.create(name="u-wrapper", skill=skill, content="w")
        provider = Provider.objects.create(
            name="u-provider",
            api_type="openai",
            base_url="https://example.com",
            auth_token="tok",
        )
        profile = Profile.objects.create(
            provider=provider, name="u-profile", model="gpt-4o"
        )
        cls.bot = Bot.objects.create(
            name="unit-bot",
            telegram_api_token="telegram-token",
            telegram_bot_id=100,
            telegram_usernames=["ubot"],
        )
        WorkerModel.objects.create(bot=cls.bot, profile=profile, wrapper=wrapper)

    def test_process_returns_empty_list_for_unsupported_updates(self):
        result, error = LlmWorker().process(
            bot_id=self.bot.id,
            updates=[_make_callback_update(update_id=1, chat_id=1)],
        )
        self.assertEqual(result, [])
        self.assertIsNone(error)

    def test_process_returns_error_when_worker_missing(self):
        result, error = LlmWorker().process(
            bot_id=999999,
            updates=[_make_update(update_id=1, chat_id=1, text="hi")],
        )
        self.assertIsNone(result)
        self.assertEqual(error, "No worker configured for bot")

    @patch("apps.inference.worker.call_llm", return_value="short")
    def test_short_response_returns_send_document_like_v1(self, _mock):
        """v1.1.2 delivered all successful text responses as documents."""
        result, error = LlmWorker().process(
            bot_id=self.bot.id,
            updates=[_make_update(update_id=1, chat_id=5, text="hi", message_id=9)],
        )
        self.assertIsNone(error)
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], SendDocument)
        self.assertEqual(result[0].chat_id, 5)
        self.assertEqual(result[0].reply_to_message_id, 9)
        self.assertEqual(result[0].caption, "Response is attached as a text file.")

    @patch("apps.inference.worker.call_llm", return_value="short")
    def test_process_ignores_blank_and_command_text(self, _mock):
        updates = [
            _make_update(update_id=1, chat_id=5, text="   ", message_id=9),
            _make_command_update(update_id=2, chat_id=5, text="/cmd", message_id=10),
            Update.model_validate(
                {
                    "update_id": 3,
                    "message": {
                        "message_id": 11,
                        "date": 1,
                        "chat": {"id": 5, "type": "private"},
                        "from": {"id": 77, "is_bot": False, "first_name": "User"},
                        "photo": [
                            {
                                "file_id": "x",
                                "file_unique_id": "u",
                                "width": 1,
                                "height": 1,
                            }
                        ],
                    },
                }
            ),
        ]
        result, error = LlmWorker().process(bot_id=self.bot.id, updates=updates)
        self.assertEqual(result, [])
        self.assertIsNone(error)

    @patch("apps.inference.worker.call_llm", return_value="ok")
    def test_process_accepts_plain_slash_text_without_command_entity(
        self, call_llm_mock
    ):
        """Plain slash-prefixed text is not a command without a leading entity."""
        result, error = LlmWorker().process(
            bot_id=self.bot.id,
            updates=[
                _make_update(
                    update_id=1,
                    chat_id=5,
                    text="/etc/hosts is missing",
                    message_id=9,
                )
            ],
        )
        self.assertIsNone(error)
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], SendDocument)
        self.assertEqual(result[0].chat_id, 5)
        self.assertEqual(result[0].reply_to_message_id, 9)
        self.assertEqual(
            call_llm_mock.call_args.kwargs["raw_input"], "/etc/hosts is missing"
        )

    @patch("apps.inference.worker.call_llm", return_value="ok")
    def test_process_accepts_non_zero_offset_bot_command_entity_as_text(
        self, call_llm_mock
    ):
        """Only a leading bot_command entity marks a command; later ones do not."""
        result, error = LlmWorker().process(
            bot_id=self.bot.id,
            updates=[
                _make_command_update(
                    update_id=1,
                    chat_id=5,
                    text="see /start here",
                    message_id=9,
                    entity_offset=4,
                    entity_length=6,
                )
            ],
        )
        self.assertIsNone(error)
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], SendDocument)
        self.assertEqual(call_llm_mock.call_args.kwargs["raw_input"], "see /start here")

    def test_process_empty_updates_returns_no_methods(self):
        result, error = LlmWorker().process(bot_id=self.bot.id, updates=[])
        self.assertEqual(result, [])
        self.assertIsNone(error)

    @patch("apps.inference.worker.call_llm", return_value="x" * 5000)
    def test_long_response_returns_send_document(self, _mock):
        result, error = LlmWorker().process(
            bot_id=self.bot.id,
            updates=[_make_update(update_id=1, chat_id=5, text="hi", message_id=9)],
        )
        self.assertIsNone(error)
        self.assertIsInstance(result[0], SendDocument)
        self.assertEqual(result[0].chat_id, 5)
