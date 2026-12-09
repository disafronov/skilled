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


def _document_format_content_type(document_format: str) -> str:
    """Return the content type for a detected document format."""
    return {
        DOCUMENT_FORMAT_HTML: "text/html",
        DOCUMENT_FORMAT_MARKDOWN: "text/markdown",
        DOCUMENT_FORMAT_TEXT: "text/plain",
    }[document_format]


def _extract_prompt_texts(
    updates: list[Update],
) -> list[tuple[int | str, int | None, str]]:
    """Extract normalized plain-text prompts from native aiogram updates.

    Preserves django-telegram-q2 v1.1.2 semantics: only plain text messages are
    accepted, text is stripped, blank text is ignored, and commands starting
    with ``/`` are ignored. Commands/callback queries are also ignored so newly
    supported upstream event types do not introduce Skilled functionality.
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
        The base ``Worker.run`` catches ``Exception``, records it as a
        processing error via package output helpers and re-raises, which hands
        the failure to django-q2's retry mechanism (``Q_CLUSTER["retry"]``).

        A Q2 task retry does not necessarily repeat the LLM call when the
        corresponding Job has already reached a terminal processing state.
        Delivery is handled by the upstream package as a separate resumable
        stage; this worker only produces processing output.

        Returning ``(None, error)`` here for an unexpected LLM exception would
        bypass the Q2 retry path and store a terminal processing error instead
        of letting django-q2 retry the task. Do not do that.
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
            # Commands/callback queries are accepted by upstream intake in v2.
            # Skilled intentionally does not support them: no outgoing response.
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
