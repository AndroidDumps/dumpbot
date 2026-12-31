import asyncio
import base64
import re
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Awaitable, Dict, Optional, List, TypeVar

import redis.asyncio as redis
from pydantic import BaseModel, Field, model_validator
from rich.console import Console
from telegram import Bot
from telegram.error import RetryAfter, TelegramError, NetworkError, BadRequest
from telegram.request import HTTPXRequest
import telegram

from dumpyarabot import lua_scripts
from dumpyarabot.config import settings
from dumpyarabot.schemas import DumpArguments, DumpJob, JobCancelResult, JobProgress, JobStatus

console = Console()

_T = TypeVar("_T")

# Keep the edit-order keys for 15 days. A job can run for hours, thus the keys
# must live longer than the longest job.
_EDIT_STATE_TTL_SECONDS: int = 15 * 24 * 3600


def sanitize_telegram_error(error: BaseException, max_snippet_chars: int = 200) -> str:
    """Make a Telegram error short and safe for the journal.

    A proxy can send an HTML error page in place of JSON. Such a page can be
    more than 700 lines long. Write only the status code and a short part of
    the body, thus one failure cannot fill the journal.

    Args:
        error: The error to make short.
        max_snippet_chars: The maximum number of characters to keep.

    Returns:
        One line of text. The line contains the error type, the status code
        if the error has one, and a short part of the body.
    """
    error_text = str(error)
    # Read the status code only from the start of the message. The library
    # writes the code as "Bad Gateway (502)." before the body. A body can
    # contain other numbers in brackets, thus a search of the full text can
    # find the wrong code.
    status_match = re.match(r"[^(]{0,60}\((\d{3})\)\.", error_text)
    status = f"HTTP {status_match.group(1)}; " if status_match else ""

    html_match = re.search(r"(?i)(?:<!doctype\s+html|<html\b)", error_text)
    parse_failure_match = re.search(
        r"(?is)Parsing the server response\s+(.+?)\s+failed(?:\.|$)",
        error_text,
    )
    if html_match or parse_failure_match:
        if html_match:
            snippet = error_text[html_match.start():]
            response_kind = "non-JSON/HTML"
        else:
            snippet = parse_failure_match.group(1)
            response_kind = "non-JSON"
        snippet = snippet.replace("\\r", " ").replace("\\n", " ").replace("\\t", " ")
        snippet = re.sub(r"\s+", " ", snippet).strip()
        if len(snippet) > max_snippet_chars:
            snippet = f"{snippet[:max_snippet_chars].rstrip()}…"
        return f"{type(error).__name__}: {status}{response_kind} response: {snippet}"

    compact = re.sub(r"\s+", " ", error_text).strip()
    if len(compact) > max_snippet_chars:
        compact = f"{compact[:max_snippet_chars].rstrip()}…"
    return f"{type(error).__name__}: {compact}"


class MessageType(str, Enum):
    """Types of messages that can be queued."""
    COMMAND_REPLY = "command_reply"
    STATUS_UPDATE = "status_update"
    NOTIFICATION = "notification"
    CROSS_CHAT = "cross_chat"
    ERROR = "error"
    DOCUMENT = "document"


class MessagePriority(str, Enum):
    """Message priority levels."""
    URGENT = "urgent"     # Errors, critical notifications
    HIGH = "high"         # Command replies, user-facing updates
    NORMAL = "normal"     # Status updates, progress reports
    LOW = "low"           # Background notifications, cleanup


class QueuedMessage(BaseModel):
    """Schema for messages in the Redis queue."""
    message_id: str
    type: MessageType
    priority: MessagePriority
    chat_id: int
    text: Optional[str] = None
    parse_mode: Optional[str] = None
    document_content_b64: Optional[str] = None
    document_filename: Optional[str] = None
    caption: Optional[str] = None
    reply_to_message_id: Optional[int] = None
    reply_parameters: Optional[Dict[str, Any]] = None
    edit_message_id: Optional[int] = None
    delete_after: Optional[int] = None
    keyboard: Optional[Dict[str, Any]] = None
    disable_web_page_preview: Optional[bool] = None
    retry_count: int = 0
    max_retries: int = 3
    edit_sequence: Optional[int] = None
    created_at: datetime
    scheduled_for: Optional[datetime] = None
    context: Dict[str, Any] = Field(default_factory=dict)

    def __init__(self, **data):
        if "message_id" not in data:
            data["message_id"] = str(uuid.uuid4())
        if "created_at" not in data:
            data["created_at"] = datetime.now(timezone.utc)
        if "parse_mode" not in data or data.get("parse_mode") is None:
            data["parse_mode"] = settings.DEFAULT_PARSE_MODE
        super().__init__(**data)

    @model_validator(mode="after")
    def validate_type_specific_fields(self) -> "QueuedMessage":
        """Enforce required fields for text and document message types."""
        if self.type == MessageType.DOCUMENT:
            if not self.document_content_b64 or not self.document_filename:
                raise ValueError("document messages require document_content_b64 and document_filename")
            return self

        if not self.text:
            raise ValueError(f"{self.type.value} messages require text")
        return self


# Rebuild the model to resolve any forward references
QueuedMessage.model_rebuild()

class MessageQueue:
    """Redis-based message queue for unified Telegram messaging."""

    def __init__(self):
        self._redis: Optional[redis.Redis] = None
        self._consumer_task: Optional[asyncio.Task] = None
        self._running = False
        self._bot: Optional[Bot] = None
        self._owns_bot = False
        self._bot_shutdown_tasks: set[asyncio.Task] = set()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._last_edit_times: Dict[str, datetime] = {}  # Track edit times by message_id

    async def _get_redis(self) -> redis.Redis:
        """Get or create Redis connection."""
        if self._redis is None:
            self._redis = redis.from_url(settings.REDIS_URL, decode_responses=True)
        return self._redis

    def _make_queue_key(self, priority: MessagePriority) -> str:
        """Create Redis key for priority queue."""
        return f"{settings.REDIS_KEY_PREFIX}msg_queue:{priority.value}"

    def _make_status_text_key(self, job_id: str) -> str:
        """Create Redis key for the latest rendered Telegram status text."""
        return f"{settings.REDIS_KEY_PREFIX}job_status_text:{job_id}"

    def _make_status_message_ref_key(self, job_id: str) -> str:
        """Create Redis key for a worker-created status message reference."""
        return f"{settings.REDIS_KEY_PREFIX}job_status_msg_ref:{job_id}"

    def _make_edit_sequence_key(self, chat_id: int, edit_message_id: int) -> str:
        """Make the Redis key that holds the edit counter for one message.

        Args:
            chat_id: The Telegram chat that holds the message.
            edit_message_id: The Telegram message that the bot edits.

        Returns:
            The Redis key of the counter.
        """
        return f"{settings.REDIS_KEY_PREFIX}msg_edit_seq:{chat_id}:{edit_message_id}"

    def _make_edit_applied_key(self, chat_id: int, edit_message_id: int) -> str:
        """Make the Redis key that holds the watermark for one message.

        The watermark is the order number of the last edit that Telegram
        accepted.

        Args:
            chat_id: The Telegram chat that holds the message.
            edit_message_id: The Telegram message that the bot edits.

        Returns:
            The Redis key of the watermark.
        """
        return f"{settings.REDIS_KEY_PREFIX}msg_edit_applied:{chat_id}:{edit_message_id}"

    async def _stamp_edit_sequence(self, message: QueuedMessage) -> None:
        """Give an order number to an edit that does not have one.

        Redis does the increment. Thus each edit gets a different number, even
        if more than one worker sends edits at the same time. A retry of an
        edit that has a number keeps that number. Thus an old edit cannot get
        a new number and move in front of a later edit.

        If Redis lost the counter key but kept the watermark key, the script
        starts the counter at the watermark. Thus the bot cannot discard all
        later edits.

        Args:
            message: The message to change. The function sets the
                edit_sequence field of this message.
        """
        if message.edit_message_id is None or message.edit_sequence is not None:
            return
        redis_client = await self._get_redis()
        message.edit_sequence = int(
            await redis_client.eval(
                lua_scripts.STAMP_EDIT_SEQUENCE,
                2,
                self._make_edit_sequence_key(message.chat_id, message.edit_message_id),
                self._make_edit_applied_key(message.chat_id, message.edit_message_id),
                _EDIT_STATE_TTL_SECONDS,
            )
        )

    async def _is_stale_edit(self, message: QueuedMessage) -> bool:
        """Tell if a later edit replaced this edit.

        Example: step 20 of 25 fails and waits for a retry. Step 21 of 25
        then succeeds. Step 20 is now too old. If the bot sent step 20, the
        display would move to the rear.

        An edit that a version before this one put in the queue has no order
        number. The bot cannot compare such an edit with the watermark. If
        Telegram accepted an edit for the same message, that edit is more
        recent than the edit with no number. Thus the bot discards the edit
        with no number. If Telegram accepted no edit, there is no watermark
        and the bot sends the edit.

        Args:
            message: The message to examine.

        Returns:
            True if a later edit replaced this edit. False if the edit is
            current, or if the message is not an edit.
        """
        if message.edit_message_id is None:
            return False
        if message.edit_sequence is None:
            redis_client = await self._get_redis()
            applied = await redis_client.get(
                self._make_edit_applied_key(message.chat_id, message.edit_message_id)
            )
            return applied is not None
        redis_client = await self._get_redis()
        return bool(
            await redis_client.eval(
                lua_scripts.IS_STALE_EDIT,
                1,
                self._make_edit_applied_key(message.chat_id, message.edit_message_id),
                message.edit_sequence,
            )
        )

    async def _mark_edit_applied(self, message: QueuedMessage) -> None:
        """Move the watermark forward after Telegram accepts an edit.

        The script writes only if the order number is larger than the
        watermark. Thus a slow edit that arrives late cannot move the
        watermark to the rear.

        Args:
            message: The message that Telegram accepted.
        """
        if message.edit_message_id is None or message.edit_sequence is None:
            return
        redis_client = await self._get_redis()
        await redis_client.eval(
            lua_scripts.MARK_EDIT_APPLIED,
            1,
            self._make_edit_applied_key(message.chat_id, message.edit_message_id),
            message.edit_sequence,
            _EDIT_STATE_TTL_SECONDS,
        )

    async def _call_telegram(self, operation: Awaitable[_T], timeout: float) -> _T:
        """Send a request to Telegram with a limit on the total time.

        The read timeout and the write timeout of the HTTP client apply to
        one socket operation only. A slow proxy can send a small quantity of
        data again and again. Each part starts the socket timeout again, thus
        the request can continue for an unlimited time. The consumer sends
        one message at a time. Thus one such request stops all messages.

        This function puts a limit on the total time. If the limit passes,
        the function raises NetworkError. The usual retry code then does the
        retry.

        Args:
            operation: The Telegram request to send.
            timeout: The maximum number of seconds to wait.

        Returns:
            The result of the Telegram request.

        Raises:
            NetworkError: If the request does not complete before the limit.
        """
        try:
            return await asyncio.wait_for(operation, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise NetworkError(
                f"Telegram request exceeded hard deadline of {timeout:.1f}s"
            ) from exc

    async def store_latest_status_text(
        self,
        job_id: str,
        text: str,
        ttl_seconds: int = 15 * 24 * 3600,
        sequence: Optional[float] = None,
        timestamp: Optional[float] = None
    ) -> None:
        """Keep the most recent status text of a job.

        A retry can send text that is too old. The consumer reads this text
        before it sends an edit, thus the display shows the correct step.

        Args:
            job_id: The job that the text belongs to.
            text: The text to keep.
            ttl_seconds: The time to keep the text, in seconds.
            sequence: The order number of the text. The default is 0.
            timestamp: The time of the text, as a UNIX time. The default is
                the time now.
        """
        redis_client = await self._get_redis()
        if sequence is None:
            sequence = 0.0
        if timestamp is None:
            timestamp = datetime.now(timezone.utc).timestamp()

        value = f"v1\n{float(sequence)}\n{float(timestamp)}\n{text}"
        await redis_client.eval(
            lua_scripts.STORE_LATEST_STATUS_TEXT,
            1,
            self._make_status_text_key(job_id),
            float(sequence),
            float(timestamp),
            int(ttl_seconds),
            value,
        )

    async def get_latest_status_text(self, job_id: str) -> Optional[str]:
        """Get the most recent status text of a job.

        Args:
            job_id: The job to get the text for.

        Returns:
            The text, or None if Redis holds no text for the job.
        """
        redis_client = await self._get_redis()
        value = await redis_client.get(self._make_status_text_key(job_id))
        if value is None:
            return None
        value = str(value)
        if value.startswith("v1\n"):
            parts = value.split("\n", 3)
            if len(parts) == 4:
                return parts[3]
        return value

    async def clear_latest_status_text(self, job_id: str) -> None:
        """Forget the stored status text of a job.

        A retry starts again at 0%. Without this, the text of the interrupted
        try (or a terminal text of it) keeps a sequence that no progress text
        of the retry can beat.

        Args:
            job_id: The job to forget the text for.
        """
        redis_client = await self._get_redis()
        await redis_client.delete(self._make_status_text_key(job_id))

    async def store_status_message_ref(
        self,
        job_id: str,
        chat_id: int,
        message_id: int,
        ttl_seconds: int = 15 * 24 * 3600,
    ) -> None:
        """Keep the chat ID and message ID of a status message.

        The /dump handler can fail to send the first status message. The worker
        then makes a new one. Keep its location here. A job retry or a crash
        recovery can then edit the same message. This stops duplicate messages.

        Args:
            job_id: The job that the message belongs to.
            chat_id: The chat that holds the message.
            message_id: The message to edit later.
            ttl_seconds: The time to keep the reference, in seconds.
        """
        redis_client = await self._get_redis()
        await redis_client.set(
            self._make_status_message_ref_key(job_id),
            f"{int(chat_id)}:{int(message_id)}",
            ex=int(ttl_seconds),
        )

    async def get_status_message_ref(self, job_id: str) -> tuple[int, int] | None:
        """Get the stored status message location of a job.

        Args:
            job_id: The job to get the reference for.

        Returns:
            A (chat_id, message_id) pair, or None when Redis holds no reference.
        """
        redis_client = await self._get_redis()
        value = await redis_client.get(self._make_status_message_ref_key(job_id))
        if not value:
            return None
        try:
            chat_part, message_part = str(value).split(":", 1)
            return int(chat_part), int(message_part)
        except (ValueError, TypeError):
            return None

    async def _ensure_bot(self) -> Bot:
        """Return a usable Telegram bot instance, creating one if needed."""
        if self._bot:
            return self._bot

        # Set the HTTP client timeouts for this bot. The default values are too
        # short for a slow proxy. This bot sends the status messages and does
        # the context checks, so it must survive a slow proxy.
        bot_kwargs = {
            "token": settings.TELEGRAM_BOT_TOKEN,
            "request": HTTPXRequest(
                connect_timeout=settings.TELEGRAM_HTTPX_CONNECT_TIMEOUT,
                read_timeout=settings.TELEGRAM_HTTPX_READ_TIMEOUT,
                write_timeout=settings.TELEGRAM_HTTPX_WRITE_TIMEOUT,
                pool_timeout=settings.TELEGRAM_HTTPX_POOL_TIMEOUT,
            ),
        }
        if settings.TELEGRAM_API_BASE_URL:
            base = settings.TELEGRAM_API_BASE_URL.rstrip("/")
            bot_kwargs["base_url"] = f"{base}/bot"
            bot_kwargs["base_file_url"] = f"{base}/file/bot"

        bot = Bot(**bot_kwargs)
        await bot.initialize()
        self._bot = bot
        self._owns_bot = True
        return bot

    async def _shutdown_bot_instance(self, bot: Bot) -> None:
        """Shut down a bot instance and release its underlying HTTP session."""
        try:
            await bot.shutdown()
        except Exception as e:
            console.print(f"[yellow]Failed to shut down owned bot: {e}[/yellow]")

    def _schedule_bot_shutdown(self, bot: Bot) -> None:
        """Schedule owned bot shutdown when synchronous replacement is required."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self._shutdown_bot_instance(bot))
            return

        task = loop.create_task(self._shutdown_bot_instance(bot))
        self._bot_shutdown_tasks.add(task)
        task.add_done_callback(self._bot_shutdown_tasks.discard)

    async def publish(self, message: QueuedMessage) -> str:
        """Publish a message to the appropriate priority queue and return message_id."""
        redis_client = await self._get_redis()
        queue_key = self._make_queue_key(message.priority)

        await self._stamp_edit_sequence(message)

        # Serialize message
        message_json = message.model_dump_json()

        # Add to priority queue (LPUSH for FIFO with RPOP)
        await redis_client.lpush(queue_key, message_json)

        console.print(f"[green]Queued {message.type.value} message for chat {message.chat_id} (priority: {message.priority.value})[/green]")

        # Return the message_id for cases where we need to track it
        return message.message_id

    async def send_reply(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: Optional[int] = None,
        parse_mode: Optional[str] = settings.DEFAULT_PARSE_MODE,
        priority: MessagePriority = MessagePriority.HIGH,
        context: Optional[Dict[str, Any]] = None
    ) -> None:
        """Send a reply message."""
        message = QueuedMessage(
            type=MessageType.COMMAND_REPLY,
            priority=priority,
            chat_id=chat_id,
            text=text,
            parse_mode=parse_mode,
            reply_to_message_id=reply_to_message_id,
            context=context or {}
        )
        await self.publish(message)

    async def send_status_update(
        self,
        chat_id: int,
        text: str,
        edit_message_id: Optional[int] = None,
        parse_mode: Optional[str] = settings.DEFAULT_PARSE_MODE,
        context: Optional[Dict[str, Any]] = None
    ) -> None:
        """Send a status update message."""
        # Ensure parse_mode is always set to a valid value
        if parse_mode is None:
            parse_mode = settings.DEFAULT_PARSE_MODE
        message = QueuedMessage(
            type=MessageType.STATUS_UPDATE,
            priority=MessagePriority.NORMAL,
            chat_id=chat_id,
            text=text,
            parse_mode=parse_mode,
            edit_message_id=edit_message_id,
            disable_web_page_preview=True,
            context=context or {}
        )
        await self.publish(message)

    async def send_cross_chat(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int,
        reply_to_chat_id: int,
        parse_mode: Optional[str] = settings.DEFAULT_PARSE_MODE,
        context: Optional[Dict[str, Any]] = None
    ) -> None:
        """Send a cross-chat message with reply parameters."""
        reply_params = {
            "message_id": reply_to_message_id,
            "chat_id": reply_to_chat_id
        }

        message = QueuedMessage(
            type=MessageType.CROSS_CHAT,
            priority=MessagePriority.HIGH,
            chat_id=chat_id,
            text=text,
            parse_mode=parse_mode,
            reply_parameters=reply_params,
            context=context or {}
        )
        await self.publish(message)

    async def send_notification(
        self,
        chat_id: int,
        text: str,
        priority: MessagePriority = MessagePriority.URGENT,
        parse_mode: Optional[str] = settings.DEFAULT_PARSE_MODE,
        context: Optional[Dict[str, Any]] = None
    ) -> None:
        """Send a notification message."""
        message = QueuedMessage(
            type=MessageType.NOTIFICATION,
            priority=priority,
            chat_id=chat_id,
            text=text,
            parse_mode=parse_mode,
            context=context or {}
        )
        await self.publish(message)

    async def send_error(
        self,
        chat_id: int,
        text: str,
        context: Optional[Dict[str, Any]] = None
    ) -> None:
        """Send an error message with urgent priority."""
        message = QueuedMessage(
            type=MessageType.ERROR,
            priority=MessagePriority.URGENT,
            chat_id=chat_id,
            text=text,
            parse_mode=settings.DEFAULT_PARSE_MODE,
            context=context or {}
        )
        await self.publish(message)

    class MessagePlaceholder:
        """Placeholder object that mimics a Telegram Message for compatibility."""
        def __init__(self, message_id: str, chat_id: int):
            self.message_id = message_id
            self.chat = type('Chat', (), {'id': chat_id})()

    async def publish_and_return_placeholder(
        self,
        message: QueuedMessage
    ) -> "MessageQueue.MessagePlaceholder":
        """Publish message and return a placeholder object for compatibility."""
        message_id = await self.publish(message)
        return self.MessagePlaceholder(message_id, message.chat_id)

    async def send_immediate_message(
        self,
        chat_id: int,
        text: str,
        parse_mode: str = settings.DEFAULT_PARSE_MODE,
        reply_to_message_id: Optional[int] = None,
        disable_web_page_preview: bool = True
    ) -> "telegram.Message":
        """Send message directly via bot and return real Telegram Message object.

        This bypasses the queue entirely and provides immediate access to the real
        Telegram message ID for subsequent editing operations.

        Args:
            chat_id: The Telegram chat ID
            text: The message text
            parse_mode: Telegram parse mode (default: Markdown)
            reply_to_message_id: Optional message ID to reply to

        Returns:
            Real Telegram Message object with integer message_id

        Raises:
            Exception: If bot is not initialized
        """
        bot = await self._ensure_bot()

        console.print(f"[blue]Sending immediate message to chat {chat_id} with parse_mode={parse_mode}[/blue]")

        message = await self._call_telegram(
            bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=parse_mode,
                reply_to_message_id=reply_to_message_id,
                disable_web_page_preview=disable_web_page_preview
            ),
            settings.TELEGRAM_TEXT_REQUEST_TIMEOUT,
        )

        console.print(f"[green]Sent immediate message {message.message_id} to chat {chat_id}[/green]")
        return message

    async def send_immediate_status_update(
        self,
        chat_id: int,
        text: str,
        context: Optional[Dict[str, Any]] = None
    ) -> "MessageQueue.MessagePlaceholder":
        """Send a status update message immediately and return a message placeholder for tracking.

        This method is used when you need to get a message reference immediately
        for later editing or tracking purposes.

        Args:
            chat_id: The Telegram chat ID
            text: The status message text
            context: Optional context for tracking

        Returns:
            MessagePlaceholder object with message_id for tracking
        """
        message = QueuedMessage(
            type=MessageType.STATUS_UPDATE,
            priority=MessagePriority.HIGH,  # Higher priority for immediate messages
            chat_id=chat_id,
            text=text,
            parse_mode=settings.DEFAULT_PARSE_MODE,
            context=context or {}
        )
        return await self.publish_and_return_placeholder(message)

    async def send_document(
        self,
        chat_id: int,
        content: bytes,
        filename: str,
        caption: Optional[str] = None,
        parse_mode: Optional[str] = settings.DEFAULT_PARSE_MODE,
    ) -> None:
        """Queue a document for delivery."""
        message = QueuedMessage(
            type=MessageType.DOCUMENT,
            priority=MessagePriority.URGENT,
            chat_id=chat_id,
            document_content_b64=base64.b64encode(content).decode("ascii"),
            document_filename=filename,
            caption=caption,
            parse_mode=parse_mode,
        )
        await self.publish(message)

    def set_bot(self, bot: Bot) -> None:
        """Set the Telegram bot instance."""
        previous_bot = self._bot
        previous_owns_bot = self._owns_bot
        self._bot = bot
        self._owns_bot = False

        if previous_owns_bot and previous_bot and previous_bot is not bot:
            self._schedule_bot_shutdown(previous_bot)

    async def start_consumer(self) -> None:
        """Start the message consumer background task."""
        if self._consumer_task and not self._consumer_task.done():
            console.print("[yellow]Message consumer is already running[/yellow]")
            return

        self._running = True
        self._consumer_task = asyncio.create_task(self._consume_messages())
        console.print("[green]Message queue consumer started[/green]")

    async def stop_consumer(self) -> None:
        """Stop the message consumer."""
        self._running = False
        if self._consumer_task:
            self._consumer_task.cancel()
            try:
                await self._consumer_task
            except asyncio.CancelledError:
                pass
            finally:
                self._consumer_task = None
        console.print("[yellow]Message queue consumer stopped[/yellow]")

    async def close(self) -> None:
        """Release background tasks and any owned bot instance."""
        await self.stop_consumer()

        bot_to_close: Optional[Bot] = None
        if self._owns_bot and self._bot is not None:
            bot_to_close = self._bot

        self._bot = None
        self._owns_bot = False

        if bot_to_close is not None:
            await self._shutdown_bot_instance(bot_to_close)

        if self._bot_shutdown_tasks:
            await asyncio.gather(*self._bot_shutdown_tasks, return_exceptions=True)

    async def _consume_messages(self) -> None:
        """Main consumer loop that processes messages from Redis queues."""
        redis_client = await self._get_redis()
        delayed_key = f"{settings.REDIS_KEY_PREFIX}delayed_messages"

        # Priority order: URGENT -> HIGH -> NORMAL -> LOW
        priorities = [
            MessagePriority.URGENT,
            MessagePriority.HIGH,
            MessagePriority.NORMAL,
            MessagePriority.LOW
        ]

        last_message_time = datetime.now(timezone.utc)
        rate_limit_delay = 0

        while self._running:
            try:
                message_processed = False

                due_messages = await redis_client.zrangebyscore(
                    delayed_key,
                    min=0,
                    max=datetime.now(timezone.utc).timestamp(),
                    start=0,
                    num=1,
                )
                if due_messages:
                    delayed_message_json = due_messages[0]
                    if await redis_client.zrem(delayed_key, delayed_message_json):
                        try:
                            delayed_message = QueuedMessage.model_validate_json(
                                delayed_message_json
                            )
                        except Exception as e:
                            console.print(
                                f"Dropping unparseable delayed message: {e}",
                                style="red",
                                markup=False,
                            )
                        else:
                            await self.publish(delayed_message)

                # Check each priority queue in order
                for priority in priorities:
                    queue_key = self._make_queue_key(priority)

                    # Try to get a message (non-blocking)
                    message_json = await redis_client.rpop(queue_key)
                    if message_json:
                        try:
                            message = QueuedMessage.model_validate_json(message_json)
                        except Exception as e:
                            console.print(
                                f"Dropping unparseable queued message: {e}",
                                style="red",
                                markup=False,
                            )
                            continue
                        success = await self._process_message(message)

                        if success:
                            message_processed = True

                            # Implement basic rate limiting (30 messages/second max)
                            now = datetime.now(timezone.utc)
                            time_since_last = (now - last_message_time).total_seconds()
                            if time_since_last < 0.033:  # ~30 messages/second
                                rate_limit_delay = 0.033 - time_since_last
                                await asyncio.sleep(rate_limit_delay)
                            last_message_time = datetime.now(timezone.utc)
                        else:
                            # Re-queue failed message with incremented retry count
                            await self._handle_failed_message(message)

                        break  # Process one message at a time

                # If no message was processed, wait a bit before checking again
                if not message_processed:
                    await asyncio.sleep(0.1)

            except asyncio.CancelledError:
                console.print("[yellow]Message consumer cancelled[/yellow]")
                break
            except Exception as e:
                console.print(f"[red]Error in message consumer: {e}[/red]")
                await asyncio.sleep(1)  # Wait before retrying

    async def _process_message(self, message: QueuedMessage) -> bool:
        """Process a single message."""
        if not self._bot:
            console.print("[red]Bot instance not set in MessageQueue[/red]")
            return False

        try:
            parse_mode_info = f" with parse_mode={message.parse_mode}" if message.parse_mode else " with NO parse_mode"
            console.print(f"[blue]Processing {message.type.value} message for chat {message.chat_id}{parse_mode_info}[/blue]")

            if message.type == MessageType.DOCUMENT:
                import io
                from telegram import InputFile

                if not message.document_content_b64 or not message.document_filename:
                    console.print("[red]Document message missing content or filename; dropping malformed message without retry[/red]")
                    return True

                document_bytes = base64.b64decode(message.document_content_b64)
                console.print(
                    f"[blue]Sending document '{message.document_filename}' "
                    f"({len(document_bytes)} bytes) to chat {message.chat_id} "
                    f"via {'custom API base URL' if settings.TELEGRAM_API_BASE_URL else 'default Telegram API'}[/blue]"
                )

                await self._call_telegram(
                    self._bot.send_document(
                        chat_id=message.chat_id,
                        document=InputFile(
                            io.BytesIO(document_bytes),
                            filename=message.document_filename,
                        ),
                        caption=message.caption,
                        parse_mode=message.parse_mode,
                        read_timeout=settings.TELEGRAM_DOCUMENT_READ_TIMEOUT,
                        write_timeout=settings.TELEGRAM_DOCUMENT_WRITE_TIMEOUT,
                    ),
                    settings.TELEGRAM_DOCUMENT_REQUEST_TIMEOUT,
                )
                console.print(f"[green]Successfully processed {message.type.value} message[/green]")
                return True

            # Drop the edit if a later edit replaced it. Do this before the
            # request to Telegram, thus the display cannot move to the rear.
            if await self._is_stale_edit(message):
                console.print(
                    f"[dim]Dropping superseded edit {message.message_id} "
                    f"(sequence {message.edit_sequence})[/dim]"
                )
                return True

            # The text in the queue can be too old when the consumer sends it.
            # The queue is FIFO, and a RetryAfter error puts a message in the
            # queue again. Get the most recent text for the job, thus a late
            # edit cannot show an earlier step. If no text is available, use
            # the text from the queue.
            text = message.text
            if message.edit_message_id:
                job_id = (message.context or {}).get("job_id")
                if job_id:
                    latest = await self.get_latest_status_text(str(job_id))
                    if latest:
                        text = latest

            # Prepare common parameters
            kwargs = {
                "chat_id": message.chat_id,
                "text": text,
                "read_timeout": settings.TELEGRAM_TEXT_READ_TIMEOUT,
                "write_timeout": settings.TELEGRAM_TEXT_WRITE_TIMEOUT,
            }

            if message.parse_mode:
                kwargs["parse_mode"] = message.parse_mode

            if message.disable_web_page_preview is not None:
                kwargs["disable_web_page_preview"] = message.disable_web_page_preview

            if message.keyboard:
                # Handle InlineKeyboardMarkup if provided
                from telegram import InlineKeyboardMarkup
                # Reconstruct InlineKeyboardMarkup from dict
                kwargs["reply_markup"] = InlineKeyboardMarkup.de_json(message.keyboard, bot=self._bot)

            # Handle different message types
            if message.edit_message_id:
                # Edit existing message
                kwargs["message_id"] = message.edit_message_id
                del kwargs["chat_id"]  # edit_message_text uses chat_id differently
                kwargs["chat_id"] = message.chat_id
                await self._call_telegram(
                    self._bot.edit_message_text(**kwargs),
                    settings.TELEGRAM_TEXT_REQUEST_TIMEOUT,
                )
                await self._mark_edit_applied(message)
            else:
                # Send new message
                if message.reply_parameters:
                    # Cross-chat reply
                    from telegram import ReplyParameters
                    kwargs["reply_parameters"] = ReplyParameters(
                        message_id=message.reply_parameters["message_id"],
                        chat_id=message.reply_parameters["chat_id"]
                    )
                elif message.reply_to_message_id:
                    kwargs["reply_to_message_id"] = message.reply_to_message_id

                sent_message = await self._call_telegram(
                    self._bot.send_message(**kwargs),
                    settings.TELEGRAM_TEXT_REQUEST_TIMEOUT,
                )

                # Handle auto-delete if specified
                if message.delete_after:
                    task = asyncio.create_task(
                        self._auto_delete_message(
                            message.chat_id, sent_message.message_id, message.delete_after
                        )
                    )
                    self._bg_tasks.add(task)
                    task.add_done_callback(self._bg_tasks.discard)

            console.print(f"[green]Successfully processed {message.type.value} message[/green]")
            return True

        except RetryAfter as e:
            console.print(f"[yellow]Rate limited by Telegram API. Retry after {e.retry_after} seconds[/yellow]")
            # Re-queue the message with a delay
            message.scheduled_for = datetime.now(timezone.utc) + timedelta(seconds=e.retry_after)
            await self._requeue_message(message)
            return True  # Don't increment retry count for rate limits

        except BadRequest as e:
            error_text = str(e)
            if "message is not modified" in error_text.lower():
                await self._mark_edit_applied(message)
                console.print("[yellow]Skipping no-op edit: message content is unchanged[/yellow]")
                return True

            if message.type == MessageType.DOCUMENT:
                console.print(
                    f"Telegram sendDocument bad request for '{message.document_filename}' "
                    f"to chat {message.chat_id}: {sanitize_telegram_error(e)}",
                    style="red",
                    markup=False,
                )
            console.print(
                f"Telegram bad request processing message: {sanitize_telegram_error(e)}",
                style="red",
                markup=False,
            )
            return False

        except NetworkError as e:
            if message.type == MessageType.DOCUMENT:
                document_size = 0
                if message.document_content_b64:
                    try:
                        document_size = len(base64.b64decode(message.document_content_b64))
                    except Exception:
                        pass
                console.print(
                    f"sendDocument network error for '{message.document_filename}' "
                    f"({document_size} bytes) to chat {message.chat_id} via "
                    f"{'custom API base URL' if settings.TELEGRAM_API_BASE_URL else 'default Telegram API'}: "
                    f"{sanitize_telegram_error(e)}",
                    style="yellow",
                    markup=False,
                )
            console.print(
                f"Network error processing message: {sanitize_telegram_error(e)}",
                style="yellow",
                markup=False,
            )
            message.retry_count += 1
            if message.retry_count <= message.max_retries:
                retry_delay = min(30 * (2 ** (message.retry_count - 1)), 300)
                console.print(
                    f"[yellow]Retrying message {message.message_id} after network error "
                    f"(attempt {message.retry_count}/{message.max_retries}) in {retry_delay}s[/yellow]"
                )
                message.scheduled_for = datetime.now(timezone.utc) + timedelta(seconds=retry_delay)
                await self._requeue_message(message)
            else:
                console.print(
                    f"[red]Message {message.message_id} exceeded max retries after network errors, "
                    f"moving to dead letter queue[/red]"
                )
                await self._move_to_dead_letter_queue(message)
            return True

        except TelegramError as e:
            console.print(
                f"Telegram API error processing message: {sanitize_telegram_error(e)}",
                style="red",
                markup=False,
            )
            return False

        except Exception as e:
            console.print(
                f"Unexpected error processing message: {sanitize_telegram_error(e)}",
                style="red",
                markup=False,
            )
            return False

    async def _handle_failed_message(self, message: QueuedMessage) -> None:
        """Handle a failed message by retrying or moving to dead letter queue."""
        message.retry_count += 1

        if message.retry_count <= message.max_retries:
            console.print(f"[yellow]Retrying message {message.message_id} (attempt {message.retry_count})[/yellow]")
            # Add exponential backoff delay
            delay = min(2 ** message.retry_count, 300)  # Max 5 minutes
            message.scheduled_for = datetime.now(timezone.utc) + timedelta(seconds=delay)
            await self._requeue_message(message)
        else:
            console.print(f"[red]Message {message.message_id} exceeded max retries, moving to dead letter queue[/red]")
            await self._move_to_dead_letter_queue(message)

    async def _requeue_message(self, message: QueuedMessage) -> None:
        """Put a message in the queue again, with a delay if necessary.

        For an edit, compare the order number with the watermark first. If a
        later edit replaced this edit, discard the message. One Lua script
        does the compare and the write, thus no other worker can change the
        watermark between the two steps.

        Args:
            message: The message to put in the queue again. If the
                scheduled_for field is in the future, the message goes to the
                delayed set. If not, the message goes to its priority queue.
        """
        await self._stamp_edit_sequence(message)
        message_json = message.model_dump_json()

        if message.edit_message_id is not None and message.edit_sequence is not None:
            redis_client = await self._get_redis()
            destination_key: str
            destination_type: str
            score: float = 0.0
            if message.scheduled_for and message.scheduled_for > datetime.now(timezone.utc):
                destination_key = f"{settings.REDIS_KEY_PREFIX}delayed_messages"
                destination_type = "zset"
                score = message.scheduled_for.timestamp()
            else:
                destination_key = self._make_queue_key(message.priority)
                destination_type = "list"

            queued = await redis_client.eval(
                lua_scripts.REQUEUE_EDIT_IF_CURRENT,
                2,
                self._make_edit_applied_key(message.chat_id, message.edit_message_id),
                destination_key,
                message.edit_sequence,
                destination_type,
                score,
                message_json,
            )
            if not queued:
                console.print(
                    f"[dim]Dropping superseded retry {message.message_id} "
                    f"(sequence {message.edit_sequence})[/dim]"
                )
            return

        if message.scheduled_for and message.scheduled_for > datetime.now(timezone.utc):
            # Use Redis to schedule the message
            redis_client = await self._get_redis()
            delay_key = f"{settings.REDIS_KEY_PREFIX}delayed_messages"
            score = message.scheduled_for.timestamp()
            await redis_client.zadd(delay_key, {message_json: score})
        else:
            # Re-queue immediately
            await self.publish(message)

    async def _move_to_dead_letter_queue(self, message: QueuedMessage) -> None:
        """Move a failed message to the dead letter queue for manual review."""
        redis_client = await self._get_redis()
        dlq_key = f"{settings.REDIS_KEY_PREFIX}dead_letter_queue"
        await redis_client.lpush(dlq_key, message.model_dump_json())

        # Log DLQ size for monitoring
        dlq_size = await redis_client.llen(dlq_key)
        console.print(f"[red]Dead letter queue now has {dlq_size} message(s) - check with /status[/red]")

    async def _auto_delete_message(self, chat_id: int, message_id: int, delay: int) -> None:
        """Delete a message after a delay.

        Args:
            chat_id: The Telegram chat that holds the message.
            message_id: The message to delete.
            delay: The number of seconds to wait before the deletion.
        """
        await asyncio.sleep(delay)
        try:
            await self._call_telegram(
                self._bot.delete_message(chat_id=chat_id, message_id=message_id),
                settings.TELEGRAM_TEXT_REQUEST_TIMEOUT,
            )
            console.print(f"[green]Auto-deleted message {message_id} from chat {chat_id}[/green]")
        except Exception as e:
            console.print(
                f"Failed to auto-delete message {message_id}: {sanitize_telegram_error(e)}",
                style="yellow",
                markup=False,
            )

    async def get_queue_stats(self) -> Dict[str, int]:
        """Get statistics about the message queues."""
        redis_client = await self._get_redis()
        stats = {}

        for priority in MessagePriority:
            queue_key = self._make_queue_key(priority)
            count = await redis_client.llen(queue_key)
            stats[priority.value] = count

        # Add dead letter queue stats
        dlq_key = f"{settings.REDIS_KEY_PREFIX}dead_letter_queue"
        stats["dead_letter"] = await redis_client.llen(dlq_key)

        return stats

    # ========== ARQ BRIDGE FUNCTIONALITY ==========
    # This section bridges to ARQ while preserving all Telegram messaging features

    def _should_throttle_edit(self, message_id: str, min_interval: float = 2.0) -> bool:
        """Check if message edit should be throttled based on rate limiting."""
        now = datetime.now(timezone.utc)
        last_edit = self._last_edit_times.get(message_id)

        if last_edit and (now - last_edit).total_seconds() < min_interval:
            return True

        self._last_edit_times[message_id] = now

        # Prune stale entries to prevent memory leak
        if len(self._last_edit_times) > 1000:
            cutoff = now - timedelta(minutes=5)
            self._last_edit_times = {
                k: v for k, v in self._last_edit_times.items()
                if v > cutoff
            }

        return False

    async def send_cross_chat_edit(
        self,
        chat_id: int,
        text: str,
        edit_message_id: int,
        reply_to_message_id: int,
        reply_to_chat_id: int,
        context: Optional[Dict[str, Any]] = None
    ) -> None:
        """Send a cross-chat message edit with reply parameters."""
        reply_params = {
            "message_id": reply_to_message_id,
            "chat_id": reply_to_chat_id
        }

        message = QueuedMessage(
            type=MessageType.CROSS_CHAT,
            priority=MessagePriority.NORMAL,
            chat_id=chat_id,
            text=text,
            parse_mode=settings.DEFAULT_PARSE_MODE,
            edit_message_id=edit_message_id,
            reply_parameters=reply_params,
            disable_web_page_preview=True,
            context=context or {}
        )
        await self.publish(message)

    def _arq_status_to_job_status(self, arq_status: str) -> JobStatus:
        """Convert ARQ status to JobStatus enum."""
        status_mapping = {
            "queued": JobStatus.QUEUED,
            "in_progress": JobStatus.PROCESSING,
            "complete": JobStatus.COMPLETED,
            "completed": JobStatus.COMPLETED,
            "failed": JobStatus.FAILED,
            "cancelled": JobStatus.CANCELLED,
            "not_found": JobStatus.FAILED,
            "deferred": JobStatus.QUEUED
        }
        return status_mapping.get(arq_status, JobStatus.FAILED)

    async def cancel_job(self, job_id: str, requested_by: Optional[str] = None) -> JobCancelResult:
        """Cancel an ARQ job."""
        from dumpyarabot.arq_config import arq_pool

        result = await arq_pool.cancel_job(job_id, requested_by)
        color = "green" if result == JobCancelResult.CANCELLED else "yellow"
        console.print(f"[{color}]Cancel job {job_id}: {result.value}[/{color}]")
        return result

    async def verify_telegram_context(self, job_data: Dict[str, Any]) -> None:
        """Probe Telegram to confirm the bot can still reach the job's initial message.

        Does a direct (non-queued) edit of the initial message to validate access.
        Raises RuntimeError for non-retryable failures (bot blocked, message/chat gone)
        so the caller can abort the job before doing any heavy work.
        """
        from telegram.error import Forbidden, BadRequest

        try:
            bot = await self._ensure_bot()
        except Exception as e:
            raise RuntimeError(f"Telegram bot initialization failed: {e}") from e

        initial_message_id = job_data.get("initial_message_id")
        initial_chat_id = job_data.get("initial_chat_id")

        telegram_context = (job_data.get("metadata") or {}).get("telegram_context") or {}
        target_chat_id = initial_chat_id or telegram_context.get("chat_id")

        job_id = str(job_data.get("job_id", ""))

        # The job data has no status message ID. The first send in the /dump
        # handler can fail. A job retry or a crash recovery can also drop the
        # ID. Look for a status message that the worker made before. Use it
        # again. This stops the worker from making a second message.
        if not initial_message_id:
            ref = await self.get_status_message_ref(job_id)
            if ref:
                initial_chat_id, initial_message_id = ref
                target_chat_id = initial_chat_id
                job_data["initial_message_id"] = initial_message_id
                job_data["initial_chat_id"] = initial_chat_id
                metadata = job_data.setdefault("metadata", {})
                metadata.setdefault("telegram_context", {})["message_id"] = initial_message_id

        if not target_chat_id:
            return  # privdump or missing context; allow job to proceed

        # Prefer the latest rendered status text so retries do not rewind the
        # Telegram message back to its original queued state.
        probe_text = await self.get_latest_status_text(job_id)
        if not probe_text:
            probe_text = job_data.get("_queued_text", f"\u23f3 Job `{job_id}` starting...")

        # The job still has no status message. The first send in the /dump
        # handler failed. Make a new status message now. Store its location so a
        # later retry or recovery edits the same message. Backfill the ID into
        # the job data so this run can edit it too. This keeps the user informed
        # even after the first send fails.
        if not initial_message_id:
            try:
                # Use a time limit. A slow proxy must not hold the worker.
                new_message = await self._call_telegram(
                    bot.send_message(
                        chat_id=target_chat_id,
                        text=probe_text,
                        parse_mode=settings.DEFAULT_PARSE_MODE,
                        disable_web_page_preview=True,
                    ),
                    settings.TELEGRAM_TEXT_REQUEST_TIMEOUT,
                )
            except Forbidden as e:
                raise RuntimeError(f"Telegram context invalid (bot blocked/forbidden): {e}") from e
            except BadRequest as e:
                msg = str(e).lower()
                if "chat not found" in msg or "chat_id is empty" in msg or "bots can't send messages to bots" in msg:
                    raise RuntimeError(f"Telegram context invalid (chat gone): {e}") from e
                # A parse error is not evidence the chat is unreachable. Let the
                # job run with no status message.
                console.print(
                    f"[yellow]Could not create a status message for job {job_id}: {e}[/yellow]"
                )
                return
            except TelegramError as e:
                # A transient error (for example a timeout). Let the job run
                # with no status message.
                console.print(
                    f"[yellow]Could not create a status message for job {job_id}: {e}[/yellow]"
                )
                return
            job_data["initial_message_id"] = new_message.message_id
            job_data["initial_chat_id"] = target_chat_id
            metadata = job_data.setdefault("metadata", {})
            metadata.setdefault("telegram_context", {})["message_id"] = new_message.message_id
            await self.store_status_message_ref(job_id, target_chat_id, new_message.message_id)
            console.print(
                f"[green]Created status message {new_message.message_id} for job {job_id}[/green]"
            )
            return

        try:
            # Use a time limit here too. This code runs in the worker before
            # the dump starts. Without a limit, a slow Telegram API server
            # keeps the worker for as much as job_timeout. The worker can
            # then start no other job. A NetworkError from the limit goes to
            # the TelegramError block below, thus the job continues.
            await self._call_telegram(
                bot.edit_message_text(
                    chat_id=target_chat_id,
                    message_id=initial_message_id,
                    text=probe_text,
                    parse_mode=settings.DEFAULT_PARSE_MODE,
                    disable_web_page_preview=True,
                ),
                settings.TELEGRAM_TEXT_REQUEST_TIMEOUT,
            )
        except Forbidden as e:
            raise RuntimeError(f"Telegram context invalid (bot blocked/forbidden): {e}") from e
        except BadRequest as e:
            msg = str(e).lower()
            if "message to edit not found" in msg or "chat not found" in msg or "message_id_invalid" in msg:
                raise RuntimeError(f"Telegram context invalid (message/chat gone): {e}") from e
            # "message is not modified" or parse errors are not evidence the chat is unreachable.
        except TelegramError as e:
            console.print(f"[yellow]Skipping Telegram context verification after transient API error: {e}[/yellow]")

    async def get_job_queue_stats(self) -> Dict[str, Any]:
        """Get ARQ queue statistics."""
        from dumpyarabot.arq_config import arq_pool

        arq_stats = await arq_pool.get_queue_stats()

        # Convert to format expected by existing status commands
        return {
            "total_jobs": arq_stats.get("queue_length", 0),
            "queued_jobs": arq_stats.get("queue_length", 0),
            "active_workers": arq_stats.get("active_health_checks", 0),
            "status_breakdown": {
                "queued": arq_stats.get("queue_length", 0),
                "processing": 0,  # ARQ doesn't provide this directly
                "completed": 0,   # ARQ doesn't provide this directly
                "failed": 0,      # ARQ doesn't provide this directly
                "cancelled": 0    # ARQ doesn't provide this directly
            },
            "worker_keys": [],
            "arq_stats": arq_stats  # Include raw ARQ stats for debugging
        }

    # ========== METADATA ENHANCED METHODS ==========

    async def queue_dump_job_with_metadata(self, enhanced_job_data: Dict[str, Any]) -> str:
        """Queue a dump job with metadata support."""
        from dumpyarabot.arq_config import arq_pool

        job_data = enhanced_job_data

        # Enqueue to ARQ with metadata.
        # Keep-result settings belong to the worker function/worker config, not enqueue kwargs.
        await arq_pool.enqueue_job(
            "process_firmware_dump",
            job_data,
            job_id=enhanced_job_data["job_id"],
        )

        console.print(f"[green]Queued ARQ dump job {enhanced_job_data['job_id']} with metadata[/green]")
        return enhanced_job_data["job_id"]

    async def get_job_status(self, job_id: str) -> Optional[DumpJob]:
        """Enhanced ARQ status retrieval with rich metadata."""
        from dumpyarabot.arq_config import arq_pool

        arq_status = await arq_pool.get_job_status(job_id)
        if not arq_status:
            return None

        result = arq_status.get("result")
        job_payload = arq_status.get("job_data") or {}
        metadata = {}
        if isinstance(job_payload.get("metadata"), dict):
            metadata = job_payload["metadata"]
        if isinstance(result, dict) and isinstance(result.get("metadata"), dict):
            metadata = result["metadata"]

        dump_args_data = job_payload.get("dump_args") or {}
        telegram_context = metadata.get("telegram_context") or {}
        url = telegram_context.get("url") or dump_args_data.get("url")

        if not url:
            return None

        # Build enhanced DumpJob with metadata
        job_data = {
            "job_id": job_id,
            "status": self._arq_status_to_job_status(arq_status["status"]),
            "dump_args": DumpArguments(
                url=url,
                use_alt_dumper=dump_args_data.get("use_alt_dumper", False),
                force=dump_args_data.get("force", False),
                use_privdump=dump_args_data.get("use_privdump", False),
                initial_message_id=dump_args_data.get("initial_message_id") or telegram_context.get("message_id"),
                initial_chat_id=dump_args_data.get("initial_chat_id") or telegram_context.get("chat_id"),
            ).model_dump(),
            "add_blacklist": False,
            "created_at": arq_status.get("enqueue_time"),
            "started_at": metadata.get("start_time"),
            "completed_at": metadata.get("end_time"),
            "worker_id": "arq_worker",
            "error_details": metadata.get("error_context", {}).get("message") if metadata.get("error_context") else None,
            "result_data": result if isinstance(result, dict) else None,
            "progress": self._extract_current_progress(metadata),
            "metadata": metadata,
            "initial_message_id": job_payload.get("initial_message_id") or dump_args_data.get("initial_message_id"),
            "initial_chat_id": job_payload.get("initial_chat_id") or dump_args_data.get("initial_chat_id"),
        }

        return DumpJob.model_validate(job_data)

    def _extract_current_progress(self, metadata: Dict) -> Optional[Dict]:
        """Extract current progress from metadata history."""
        history = metadata.get("progress_history", [])
        if history:
            latest = history[-1]
            return JobProgress(
                current_step=latest.get("message", "Unknown"),
                total_steps=latest.get("total_steps", 25),
                current_step_number=latest.get("current_step_number", len(history)),
                percentage=latest.get("percentage", 0.0),
                details=str(latest),
                error_message=latest.get("error_message"),
            ).model_dump()
        return None

    async def get_active_jobs_with_metadata(self) -> List[DumpJob]:
        """Get active queued and running jobs with metadata."""
        from dumpyarabot.arq_config import arq_pool

        active_jobs: List[DumpJob] = []
        for job_id in await arq_pool.get_active_job_ids():
            job = await self.get_job_status(job_id)
            if job and job.status in {JobStatus.QUEUED, JobStatus.PROCESSING}:
                active_jobs.append(job)

        active_jobs.sort(key=lambda job: job.created_at)
        return active_jobs

    async def get_recent_jobs_with_metadata(self, limit: int = 10) -> List[DumpJob]:
        """Get recent completed or failed jobs with metadata."""
        from dumpyarabot.arq_config import arq_pool

        recent_jobs: List[DumpJob] = []
        for result in await arq_pool.get_recent_job_results(limit=limit):
            job = await self.get_job_status(result["job_id"])
            if job:
                recent_jobs.append(job)

        recent_jobs.sort(
            key=lambda job: job.completed_at or job.started_at or job.created_at,
            reverse=True,
        )
        return recent_jobs[:limit]

    # Legacy methods (kept for backward compatibility during transition)
    async def get_next_job(self, worker_id: str) -> Optional[DumpJob]:
        """Legacy method - no longer used with ARQ workers."""
        console.print(f"[yellow]get_next_job called but ARQ handles worker management[/yellow]")
        return None

    async def update_job_status(
        self,
        job_id: str,
        status: JobStatus,
        progress: Optional[Dict[str, Any]] = None,
        error_details: Optional[str] = None,
        result_data: Optional[Dict[str, Any]] = None,
        job_data: Optional[DumpJob] = None
    ) -> bool:
        """Legacy method - ARQ handles job status internally."""
        console.print(f"[yellow]update_job_status called but ARQ manages job status internally[/yellow]")
        return True


# Global message queue instance
message_queue = MessageQueue()
