"""LLM processing worker configured by ``Q2_PROCESSING_FUNC``."""

import logging
from typing import Any

from aiogram.methods import SendDocument
from aiogram.methods.base import TelegramMethod
from aiogram.types import BufferedInputFile, Update
from django_telegram_q2.telegram.worker import Worker as BaseWorker

from apps.inference.client import call_llm
from apps.inference.models import Worker as WorkerModel

logger = logging.getLogger(__name__)

# Caption preserved from django-telegram-q2 v1.1.2 document delivery.
DOCUMENT_CAPTION = "Response is attached as a text file."

# Standard response document format detection copied from
# django-telegram-q2 v1.1.2 (telegram/documents.py) to preserve legacy
# attachment naming and content type behavior.
DOCUMENT_FORMAT_HTML = "html"
DOCUMENT_FORMAT_MARKDOWN = "markdown"
DOCUMENT_FORMAT_TEXT = "text"

_STANDARD_HTML_TAG_RE = __import__("re").compile(
    r"</?[a-z][a-z0-9-]*(?:\s+[^>]*)?>",
    __import__("re").IGNORECASE,
)
_STANDARD_MARKDOWN_PATTERNS = (
    __import__("re").compile(r"```[\s\S]+?```"),
    __import__("re").compile(r"`[^`\n]+`"),
    __import__("re").compile(r"\*\*[^*\n]+\*\*"),
    __import__("re").compile(r"(?<!\*)\*[^*\n]+\*(?!\*)"),
    __import__("re").compile(r"__[^_\n]+__"),
    __import__("re").compile(r"(?<!_)_[^_\n]+_(?!_)"),
    __import__("re").compile(r"^\s{0,3}#{1,6}\s+\S", __import__("re").MULTILINE),
    __import__("re").compile(r"^\s{0,3}[-*+]\s+\S", __import__("re").MULTILINE),
    __import__("re").compile(r"^\s{0,3}\d+\.\s+\S", __import__("re").MULTILINE),
    __import__("re").compile(r"\[[^\]\n]+\]\([^) \n]+\)"),
)


def _detect_document_format(text: str) -> str:
    """Detect the best file format for long text responses."""
    if _STANDARD_HTML_TAG_RE.search(text):
        return DOCUMENT_FORMAT_HTML
    if any(pattern.search(text) for pattern in _STANDARD_MARKDOWN_PATTERNS):
        return DOCUMENT_FORMAT_MARKDOWN
    return DOCUMENT_FORMAT_TEXT


def _document_format_filename(document_format: str) -> str:
    """Return the legacy attachment filename for a detected format.

    The v1.1.2 package named files ``response-{job_id}.{ext}``. The new worker
    contract does not expose the Job id, so Skilled uses the simplest stable
    alternative that preserves extension/format semantics.
    """
    extension = {
        DOCUMENT_FORMAT_HTML: "html",
        DOCUMENT_FORMAT_MARKDOWN: "md",
        DOCUMENT_FORMAT_TEXT: "txt",
    }[document_format]
    return f"response.{extension}"


def _extract_prompt_texts(
    updates: list[Update],
) -> list[tuple[int | str, int | None, str]]:
    """Extract normalized plain-text prompts from native aiogram updates.

    Preserves django-telegram-q2 v1.1.2 semantics: only text messages are
    accepted, text is stripped, blank text is ignored, and every text starting
    with ``/`` is ignored. v1.1.2 applied the same prefix check at intake
    (``updates.extract_prompt``), before commands existed as a separate event
    type. django-telegram-q2 2.0 classifies a message as a command only when
    Telegram marks it with a leading ``bot_command`` entity, so a text that
    merely starts with ``/`` is a plain message upstream. The prefix filter is
    deliberately kept for legacy compatibility until the intended contract is
    settled (see issue #205).

    Callback queries and non-text updates produce no prompt, so newly supported
    upstream event types do not introduce Skilled functionality.
    """
    prompts: list[tuple[int | str, int | None, str]] = []
    for update in updates:
        message = update.message
        if message is None:
            continue
        text = message.text
        if text is None:
            continue
        text = text.strip()
        if not text or text.startswith("/"):
            continue
        prompts.append((message.chat.id, message.message_id, text))
    return prompts


class LlmWorker(BaseWorker):
    """Process a Job via LLM call."""

    poll_filters = {"bot__worker__isnull": False, "bot__worker__enabled": True}
    poll_select_related: tuple[str, ...] = ()
    pk_select_related: tuple[str, ...] = ()

    def process(
        self,
        *,
        bot_id: int,
        updates: list[Update],
    ) -> tuple[list[TelegramMethod[Any]] | None, str | None]:
        """Run the LLM pipeline for a job and return ``(methods, error)``.

        The ``call_llm`` call is intentionally not wrapped in a try/except.
        The base ``Worker.run`` catches ``Exception``, persists it through
        ``outputs.store_error`` and re-raises. ``store_error`` writes the
        terminal processing output: ``processing_error``,
        ``processing_finished_at`` and the error message as the ``raw_output``
        delivery sequence. Re-raising marks the Q2 task as failed; with
        ``ack_failures`` disabled (the default, and not enabled in Skilled),
        django-q2 leaves it unacknowledged and the ORM broker re-delivers it
        after ``Q_CLUSTER["retry"]`` seconds.

        That re-delivery cannot repeat the LLM call: ``Worker.run`` claims the
        Job through ``ready_for_processing()``, which excludes Jobs that
        already have a processing result or error, so the retried task becomes
        a no-op and is acknowledged. Inference is only repeated by the separate
        stale-processing recovery, which resets a claim that never finished
        (``Q2_PROCESSING_STALE_JOB_SECONDS``), not by Q2 retry. Delivery is
        handled by the upstream package as a separate resumable stage; this
        worker only produces processing output.

        Returning ``(None, error)`` makes ``Worker.run`` call ``store_error``
        and return normally: the same terminal processing output is persisted,
        but the task succeeds and is acknowledged without the no-op
        re-delivery. For an unexpected LLM exception, prefer re-raising so the
        failure stays visible to Q2; do not return ``(None, error)`` as if the
        exception were handled.
        """
        try:
            wm = WorkerModel.objects.select_related(
                "profile__provider", "wrapper__skill"
            ).get(bot_id=bot_id)
        except WorkerModel.DoesNotExist:
            return None, "No worker configured for bot"

        if not wm.enabled:
            return None, f"Worker disabled for bot {bot_id}"

        prompts = _extract_prompt_texts(updates)
        if not prompts:
            # No supported prompt: command, callback query, blank or non-text
            # update. Skilled intentionally does not support commands or
            # callback queries and sends no outgoing response.
            return [], None

        chat_id, reply_to_message_id, _ = prompts[0]
        raw_input = "\n".join(text for _, _, text in prompts)

        logger.info("Processing job for bot %d", bot_id)
        result = call_llm(
            provider=wm.profile.provider,
            profile=wm.profile,
            skill=wm.wrapper.skill,
            wrapper=wm.wrapper,
            raw_input=raw_input,
        )

        # v1.1.2 delivery sent every successful text response as a document
        # (plain/markdown/html selected by content detection). Preserve that.
        document_format = _detect_document_format(result)
        method: TelegramMethod[Any] = SendDocument(
            chat_id=chat_id,
            document=BufferedInputFile(
                result.encode("utf-8"),
                filename=_document_format_filename(document_format),
            ),
            caption=DOCUMENT_CAPTION,
            reply_to_message_id=reply_to_message_id,
            allow_sending_without_reply=reply_to_message_id is not None,
        )

        return [method], None
