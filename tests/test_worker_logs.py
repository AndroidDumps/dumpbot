"""Tests for the admin-only worker log capture and the /logs view.

Covers what the feature can break:

1. Authorization: /logs and its inline buttons are for dump group admins only,
   and a failed admin lookup fails closed instead of looking like a denial.
2. Sanitization: secrets and private-dump URLs never reach the ring buffer.
3. Storage: per-worker and per-job buffers are capped, a finished job does not
   erase "draining", and an empty buffer never sends a 0-byte document.
4. Rendering: log text is HTML-escaped inside <pre>, and a failed subprocess
   leaves its tail in the buffer.
"""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest
from telegram.error import BadRequest, TimedOut

from dumpyarabot import arq_config, handlers, process_utils, worker_logs
from dumpyarabot.config import settings

DUMP_CHAT_ID = -1001412293127


class _FakeArqPool:
    """The subset of arq_pool that worker_logs calls, over fakeredis."""

    def __init__(self, redis_client):
        self.redis = redis_client

    async def get_pool(self):
        return self.redis

    async def get_running_job_owner(self, job_id):
        return await arq_config.ARQPool.get_running_job_owner(
            arq_config.arq_pool, job_id
        )


@pytest.fixture(autouse=True)
def _dump_group(monkeypatch):
    monkeypatch.setattr(settings, "ALLOWED_CHATS", [DUMP_CHAT_ID])


@pytest.fixture
async def fake_redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=False)
    try:
        yield client
    finally:
        await client.flushall()
        await client.aclose()


@pytest.fixture
def pool(monkeypatch, fake_redis):
    fake_pool = _FakeArqPool(fake_redis)
    monkeypatch.setattr(arq_config.arq_pool, "get_pool", fake_pool.get_pool)
    monkeypatch.setattr(
        arq_config.arq_pool, "get_running_job_owner", fake_pool.get_running_job_owner
    )
    return fake_pool


@pytest.fixture
def sent(monkeypatch):
    """Record every queued message instead of touching Redis."""
    queue = MagicMock()
    queue.publish = AsyncMock()
    queue.send_reply = AsyncMock()
    queue.send_error = AsyncMock()
    queue.send_document = AsyncMock()
    monkeypatch.setattr(handlers, "message_queue", queue)
    return queue


@pytest.fixture
def no_worker_log_io(monkeypatch):
    """Fail the test if a denied request reads or sends logs."""

    async def _boom(*args, **kwargs):
        raise AssertionError("logs were read for a denied request")

    monkeypatch.setattr(worker_logs, "get_target_log_lines", _boom)
    monkeypatch.setattr(worker_logs, "format_logs_overview", _boom)


def _command_update(chat_id=DUMP_CHAT_ID, user_id=42):
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=SimpleNamespace(message_id=7),
        effective_user=SimpleNamespace(id=user_id),
    )


def _callback_update(callback_data, chat_id=DUMP_CHAT_ID, user_id=42):
    query = SimpleNamespace(
        data=callback_data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(chat=SimpleNamespace(id=chat_id)),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(id=user_id),
    )


def _context(*, status=None, exc=None, args=None):
    bot = MagicMock()
    if exc is not None:
        bot.get_chat_member = AsyncMock(side_effect=exc)
    else:
        bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status=status))
    return SimpleNamespace(bot=bot, args=args or [])


async def _seed(pool, worker_name="worker_1"):
    await pool.redis.sadd(worker_logs._b("workers"), worker_name)
    await pool.redis.set(worker_logs._b(f"alive:{worker_name}"), "1")


# --- Authorization ---------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["worker_1"],
        ["1"],
        ["abcdef123456"],
        ["worker_1", "file"],
    ],
)
@pytest.mark.parametrize("status", ["administrator", "creator"])
async def test_admin_may_use_every_logs_command_form(pool, sent, args, status):
    await _seed(pool)
    await pool.redis.rpush(
        worker_logs._b("job:abcdef123456"), b"[ts] [worker_1] job line"
    )

    await handlers.worker_logs_command(
        _command_update(), _context(status=status, args=args)
    )

    assert (
        sent.publish.await_count
        + sent.send_document.await_count
        + sent.send_reply.await_count
        + sent.send_error.await_count
    ) == 1


async def test_dump_group_admin_may_use_view_callback(pool, sent):
    from telegram import InlineKeyboardMarkup

    await _seed(pool)
    await pool.redis.rpush(worker_logs._b("worker:worker_1"), b"[ts] [worker_1] hello")
    update = _callback_update("logs:v:w:worker_1")

    await handlers.handle_logs_callback(update, _context(status="administrator"))

    update.callback_query.answer.assert_awaited_once()
    update.callback_query.edit_message_text.assert_awaited_once()
    call_kwargs = update.callback_query.edit_message_text.await_args.kwargs
    assert isinstance(call_kwargs["reply_markup"], InlineKeyboardMarkup)


async def test_dump_group_creator_may_use_overview_callback(pool, sent):
    from telegram import InlineKeyboardMarkup

    await _seed(pool)
    update = _callback_update("logs:ov")

    await handlers.handle_logs_callback(update, _context(status="creator"))

    update.callback_query.answer.assert_awaited_once()
    update.callback_query.edit_message_text.assert_awaited_once()
    call_kwargs = update.callback_query.edit_message_text.await_args.kwargs
    assert isinstance(call_kwargs["reply_markup"], InlineKeyboardMarkup)


async def test_admin_may_use_file_callback(pool, sent):
    await _seed(pool)
    await pool.redis.rpush(worker_logs._b("worker:worker_1"), b"[ts] [worker_1] hello")
    update = _callback_update("logs:f:w:worker_1")

    await handlers.handle_logs_callback(update, _context(status="administrator"))

    update.callback_query.answer.assert_awaited_once_with("Sending log file...")
    sent.send_document.assert_awaited_once()


async def test_enhanced_callback_query_dispatches_logs_callbacks(pool, sent):
    from dumpyarabot.mockup_handlers import handle_enhanced_callback_query

    await _seed(pool)
    await pool.redis.rpush(worker_logs._b("worker:worker_1"), b"[ts] [worker_1] hello")

    for callback_data in ("logs:ov", "logs:v:w:worker_1"):
        update = _callback_update(callback_data)
        await handle_enhanced_callback_query(update, _context(status="administrator"))
        update.callback_query.answer.assert_awaited_once()

    update = _callback_update("logs:f:w:worker_1")
    await handle_enhanced_callback_query(update, _context(status="administrator"))
    update.callback_query.answer.assert_awaited_once_with("Sending log file...")


async def test_enhanced_callback_query_answers_once_when_file_is_empty(pool, sent):
    from dumpyarabot.mockup_handlers import handle_enhanced_callback_query

    await _seed(pool)
    update = _callback_update("logs:f:w:worker_1")

    await handle_enhanced_callback_query(update, _context(status="administrator"))

    update.callback_query.answer.assert_awaited_once_with(
        "No logs recorded yet for worker_1.", show_alert=True
    )
    sent.send_document.assert_not_called()


async def test_non_admin_command_is_denied_without_reading_logs(
    pool, sent, no_worker_log_io
):
    await _seed(pool)

    await handlers.worker_logs_command(
        _command_update(), _context(status="member", args=["worker_1"])
    )

    sent.send_error.assert_awaited_once()
    assert sent.send_error.await_args.kwargs["text"] == handlers.LOG_DENIED_MESSAGE
    sent.send_document.assert_not_called()
    sent.publish.assert_not_called()


@pytest.mark.parametrize(
    "callback_data", ["logs:ov", "logs:v:w:worker_1", "logs:f:w:worker_1"]
)
async def test_non_admin_callback_is_denied_without_reading_logs(
    pool, sent, no_worker_log_io, callback_data
):
    await _seed(pool)
    update = _callback_update(callback_data)

    await handlers.handle_logs_callback(update, _context(status="member"))

    update.callback_query.answer.assert_awaited_once_with(
        handlers.LOG_CALLBACK_DENIED_MESSAGE, show_alert=True
    )
    update.callback_query.edit_message_text.assert_not_called()
    sent.send_document.assert_not_called()


@pytest.mark.parametrize(
    "chat_id", [settings.REVIEW_CHAT_ID, settings.REQUEST_CHAT_ID, -777]
)
async def test_logs_command_outside_allowed_chats_is_ignored(sent, chat_id):
    ctx = _context(status="creator", args=["worker_1"])

    await handlers.worker_logs_command(_command_update(chat_id=chat_id), ctx)

    ctx.bot.get_chat_member.assert_not_awaited()
    sent.send_error.assert_not_called()
    sent.publish.assert_not_called()
    sent.send_document.assert_not_called()


@pytest.mark.parametrize(
    "chat_id", [settings.REVIEW_CHAT_ID, settings.REQUEST_CHAT_ID, -777]
)
async def test_logs_callback_outside_allowed_chats_is_denied_without_telegram(
    sent, chat_id
):
    update = _callback_update("logs:v:w:worker_1", chat_id=chat_id)
    ctx = _context(status="creator")

    await handlers.handle_logs_callback(update, ctx)

    ctx.bot.get_chat_member.assert_not_awaited()
    update.callback_query.answer.assert_awaited_once_with(
        "Unauthorized chat.", show_alert=True
    )
    update.callback_query.edit_message_text.assert_not_called()
    sent.send_document.assert_not_called()


async def test_timeout_during_admin_check_fails_closed_on_command(
    sent, no_worker_log_io
):
    ctx = _context(exc=TimedOut(), args=["worker_1"])

    await handlers.worker_logs_command(_command_update(), ctx)

    sent.send_error.assert_awaited_once()
    assert (
        sent.send_error.await_args.kwargs["text"]
        == handlers.VERIFICATION_FAILED_MESSAGE
    )
    sent.send_document.assert_not_called()


async def test_timeout_during_admin_check_fails_closed_on_callback(
    sent, no_worker_log_io
):
    update = _callback_update("logs:v:w:worker_1")

    await handlers.handle_logs_callback(update, _context(exc=TimedOut()))

    update.callback_query.answer.assert_awaited_once_with(
        handlers.VERIFICATION_FAILED_MESSAGE, show_alert=True
    )
    update.callback_query.edit_message_text.assert_not_called()
    sent.send_document.assert_not_called()


# --- Capture & sanitization ------------------------------------------------


def test_sanitize_strips_ansi_and_redacts_secrets():
    line = (
        "\x1b[31mboom\x1b[0m "
        "Authorization: Bearer abc.def.ghi "
        "url=https://user:hunter2@example.com/path?token=s3cret#frag "
        "password=hunter2"
    )

    cleaned = worker_logs.sanitize_worker_log_line(line)

    assert "\x1b" not in cleaned
    assert "abc.def.ghi" not in cleaned
    assert "s3cret" not in cleaned
    assert "hunter2" not in cleaned
    assert "[REDACTED]" in cleaned
    assert "[REDACTED]@example.com" in cleaned


def test_sanitize_redacts_the_bot_token_everywhere():
    token = settings.TELEGRAM_BOT_TOKEN

    cleaned = worker_logs.sanitize_worker_log_line(
        f"GET https://api.telegram.org/bot{token}/sendMessage"
    )

    assert token not in cleaned
    assert "https://api.telegram.org" in cleaned


def test_sanitize_redacts_active_private_dump_url():
    private_url = "https://priv.example.com/firmware.zip"
    worker_logs.set_active_job_log_context(
        "job-private", privdump=True, private_url=private_url
    )
    try:
        cleaned = worker_logs.sanitize_worker_log_line(
            f"downloading {private_url} (mirror {private_url})",
            worker_logs._get_active_private_urls(),
        )
    finally:
        worker_logs.clear_active_job_log_context("job-private")

    assert "[PRIVATE_URL]" in cleaned
    assert "priv.example.com" not in cleaned


def test_sanitize_drops_query_string_from_public_urls():
    cleaned = worker_logs.sanitize_worker_log_line(
        "fetch https://example.com/a.zip?token=abc&sig=def"
    )

    assert cleaned == "fetch https://example.com/a.zip"
    assert "abc" not in cleaned
    assert "sig" not in cleaned


def test_tee_stream_records_lines_and_preserves_writes():
    capture = worker_logs.WorkerLogCapture("worker_1")
    inner = SimpleNamespace(
        write=lambda text: len(text),
        flush=lambda: None,
        isatty=lambda: False,
    )
    stream = worker_logs._TeeStream(inner, capture)

    written = stream.write("hello\r\nworld\n")
    stream.flush()

    assert written == len("hello\r\nworld\n")
    assert len(capture._pending) == 2
    assert capture._pending[0][0].endswith("hello")
    assert capture._pending[1][0].endswith("world")


# --- Redis storage and edge cases ------------------------------------------


async def test_worker_and_job_buffers_are_capped(pool):
    capture = worker_logs.WorkerLogCapture("worker_1")
    for index in range(worker_logs.MAX_WORKER_LOG_LINES + 5):
        capture._enqueue(f"worker line {index}")
    await capture.flush()

    worker_lines = await worker_logs.get_worker_log_lines("worker_1", limit=None)
    assert len(worker_lines) == worker_logs.MAX_WORKER_LOG_LINES
    assert worker_lines[-1].endswith(
        f"worker line {worker_logs.MAX_WORKER_LOG_LINES + 4}"
    )

    for index in range(worker_logs.MAX_JOB_LOG_LINES + 5):
        capture._enqueue(f"job line {index}", job_id="job1")
    await capture.flush()

    worker_lines = await worker_logs.get_worker_log_lines("worker_1", limit=None)
    job_lines = await worker_logs.get_job_log_lines("job1", limit=None)
    assert len(worker_lines) == worker_logs.MAX_WORKER_LOG_LINES
    assert len(job_lines) == worker_logs.MAX_JOB_LOG_LINES
    # get_worker_log_lines() defaults to a tail of 40; limit=None is the file.
    assert worker_lines[-1].endswith(f"job line {worker_logs.MAX_JOB_LOG_LINES + 4}")
    assert job_lines[-1].endswith(f"job line {worker_logs.MAX_JOB_LOG_LINES + 4}")


async def test_live_worker_job_reconciles_by_worker_name(pool):
    await _seed(pool, "worker_1")
    arq_config.set_worker_name("worker_1")
    try:
        await arq_config.arq_pool.register_running_job("job123456", "arq@legacy")
    finally:
        arq_config.set_worker_name(None)

    statuses = await worker_logs.list_workers_status()

    assert statuses[0]["current_job_id"] == "job123456"


async def test_job_completion_keeps_draining_status(pool):
    capture = worker_logs.WorkerLogCapture("worker_1")
    await capture.set_worker_status("draining")
    await capture.set_worker_status("idle")

    statuses = await worker_logs.list_workers_status()

    assert [s["status"] for s in statuses] == ["draining"]


@pytest.mark.parametrize("bad", ["0", "-5"])
async def test_logs_command_rejects_non_positive_line_counts(pool, sent, bad):
    await _seed(pool, "worker_1")

    await handlers.worker_logs_command(
        _command_update(), _context(status="administrator", args=["worker_1", bad])
    )

    sent.send_reply.assert_awaited_once()
    assert sent.send_reply.await_args.kwargs["text"] == handlers.LOG_USAGE
    sent.send_document.assert_not_called()


async def test_logs_command_sends_tail_document_when_lines_exceed_inline_cap(
    pool, sent
):
    await _seed(pool, "worker_1")
    for i in range(120):
        await pool.redis.rpush(worker_logs._b("worker:worker_1"), f"line {i}".encode())

    await handlers.worker_logs_command(
        _command_update(), _context(status="administrator", args=["worker_1", "100"])
    )

    sent.send_document.assert_awaited_once()
    content = sent.send_document.await_args.kwargs["content"].decode()
    lines = content.splitlines()
    assert len(lines) == 100
    assert "line 119" in lines[-1]
    assert "line 19" not in content


async def test_logs_command_file_sends_entire_buffer(pool, sent):
    await _seed(pool, "worker_1")
    for i in range(80):
        await pool.redis.rpush(worker_logs._b("worker:worker_1"), f"line {i}".encode())

    await handlers.worker_logs_command(
        _command_update(), _context(status="administrator", args=["worker_1", "file"])
    )

    sent.send_document.assert_awaited_once()
    lines = sent.send_document.await_args.kwargs["content"].decode().splitlines()
    assert len(lines) == 80
    assert lines[0] == "line 0"
    assert lines[-1] == "line 79"


async def test_empty_log_file_request_does_not_send_a_document(pool, sent):
    await _seed(pool)

    await handlers.worker_logs_command(
        _command_update(), _context(status="administrator", args=["worker_1", "file"])
    )

    sent.send_document.assert_not_called()
    sent.send_reply.assert_awaited_once()
    assert "No logs recorded yet" in sent.send_reply.await_args.kwargs["text"]


async def test_log_view_escapes_html_inside_pre():
    raw = [
        "<script>alert(1)</script>",
        "a & b",
        "`backtick` *star* _under_",
        "<tag>&",
    ]

    text = worker_logs.log_view_text("worker", "worker_1", raw, len(raw))

    assert "<script>" not in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text
    assert "a &amp; b" in text
    assert "&lt;tag&gt;&amp;" in text
    # Backticks and markdown characters pass through HTML escaping untouched.
    assert "`backtick` *star* _under_" in text
    assert "<pre>" in text and "</pre>" in text


def test_log_view_respects_show_lines():
    raw = [f"line {i}" for i in range(20)]

    text = worker_logs.log_view_text("worker", "worker_1", raw, 5)

    assert "line 19" in text
    assert "line 15" in text
    assert "line 14" not in text
    assert text.count("line ") == 5


def test_log_view_clipping_keeps_html_entities_intact():
    raw = ["<><><><><><><><><><><><><><><><><><><><><><><><><><><><><><>" * 30]

    text = worker_logs.log_view_text("worker", "worker_1", raw, 1)

    pre = text.split("<pre>", 1)[1].split("</pre>", 1)[0]
    assert pre.endswith("...")
    assert "&lt;" in pre
    # Every ampersand starts a complete entity, i.e. no broken "&lt" tail.
    assert re.findall(r"&(?!(?:lt|gt|amp|quot|#x27);)", pre) == []


def test_log_view_truncated_shows_integer_line_count():
    raw = ["x" * 100 for _ in range(200)]

    text = worker_logs.log_view_text("worker", "worker_1", raw, len(raw))

    assert re.search(r"Showing last \d+ lines inline", text)
    assert "last K lines" not in text


async def test_log_view_reports_no_logs():
    text = worker_logs.log_view_text("worker", "worker_1", [], 40)

    assert "No logs recorded yet" in text


async def test_log_overview_escapes_worker_names(pool):
    await pool.redis.sadd(worker_logs._b("workers"), "<worker&>")
    await pool.redis.set(worker_logs._b("alive:<worker&>"), "1")

    text, keyboard = await worker_logs.format_logs_overview()

    assert "<worker&>" not in text
    assert "&lt;worker&amp;&gt;" in text


def test_log_view_keyboard_callback_data_fits_64_bytes():
    keyboard = worker_logs.log_view_keyboard("worker", "w" * 60)

    buttons = [b for row in keyboard["inline_keyboard"] for b in row]
    assert buttons
    for button in buttons:
        assert len(button["callback_data"].encode("utf-8")) <= 64


async def test_resolve_log_target_accepts_worker_and_job_forms(pool, sent):
    await _seed(pool, "worker_1")
    await pool.redis.rpush(worker_logs._b("job:abcdef123456"), b"job log line")

    assert await worker_logs.resolve_log_target("worker_1") == ("worker", "worker_1")
    assert await worker_logs.resolve_log_target("1") == ("worker", "worker_1")
    assert await worker_logs.resolve_log_target("worker1") == ("worker", "worker_1")
    assert await worker_logs.resolve_log_target("abcdef123456") == (
        "job",
        "abcdef123456",
    )
    assert await worker_logs.resolve_log_target("abcd") == ("job", "abcdef123456")
    assert await worker_logs.resolve_log_target("nope") == (None, None)

    await handlers.worker_logs_command(
        _command_update(), _context(status="administrator", args=["abcd"])
    )
    sent.publish.assert_awaited_once()
    assert "job log line" in sent.publish.await_args.args[0].text


async def test_failed_command_tail_is_captured(monkeypatch):
    recorded: list[str] = []
    monkeypatch.setattr(
        worker_logs,
        "record_worker_log_line",
        lambda text, job_id=None: recorded.append(text),
    )
    monkeypatch.setattr(process_utils, "_register_process_for_current_job", AsyncMock())
    monkeypatch.setattr(
        process_utils, "_unregister_process_for_current_job", AsyncMock()
    )

    async def _fake_exec(*args, **kwargs):
        return SimpleNamespace(
            pid=1234,
            returncode=2,
            communicate=AsyncMock(
                return_value=(b"", b"first line\nlast line: corrupt")
            ),
        )

    monkeypatch.setattr(process_utils.asyncio, "create_subprocess_exec", _fake_exec)

    result = await process_utils.run_command("7z", "x", "fw.zip", quiet=True)

    assert result.success is False
    assert recorded
    assert "7z x fw.zip" in recorded[0]
    assert "last line: corrupt" in recorded[0]


async def test_help_lists_logs_only_for_admins(monkeypatch):
    admin_text = await _help_text(monkeypatch, status="administrator")
    member_text = await _help_text(monkeypatch, status="member")

    assert "/logs" in admin_text
    assert "/logs" not in member_text


async def _help_text(monkeypatch, *, status):
    sent = MagicMock()
    sent.send_reply = AsyncMock()
    monkeypatch.setattr(handlers, "message_queue", sent)

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=DUMP_CHAT_ID),
        effective_message=SimpleNamespace(message_id=7),
        effective_user=SimpleNamespace(id=42),
    )
    await handlers.help_command(update, _context(status=status))
    return sent.send_reply.await_args.kwargs["text"]


async def test_file_callback_sends_document_and_does_not_edit(pool, sent):
    await _seed(pool, "worker_1")
    await pool.redis.rpush(worker_logs._b("worker:worker_1"), b"line one\nline two")
    update = _callback_update("logs:f:w:worker_1")

    await handlers.handle_logs_callback(update, _context(status="administrator"))

    update.callback_query.edit_message_text.assert_not_called()
    sent.send_document.assert_awaited_once()
    assert sent.send_document.await_args.kwargs["filename"] == "worker_worker_1.txt"


async def test_message_not_modified_is_swallowed(pool, sent):
    await _seed(pool, "worker_1")
    update = _callback_update("logs:ov")
    update.callback_query.edit_message_text = AsyncMock(
        side_effect=BadRequest("Message is not modified")
    )

    await handlers.handle_logs_callback(update, _context(status="administrator"))

    update.callback_query.edit_message_text.assert_awaited_once()
    sent.publish.assert_not_called()
