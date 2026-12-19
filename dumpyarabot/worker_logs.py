"""Worker-side log capture and per-worker status for the /logs worker logs view.

A ``WorkerLogCapture`` tees the worker process' stdout/stderr into Redis ring
buffers (one per worker, one per job). The bot reads those keys to render the
admin worker-log view. All Redis work here is best-effort: a failure is
swallowed, because printing an error from inside the capture would recurse
into itself.
"""

import asyncio
import collections
import contextvars
import html
import json
import os
import re
import sys
import threading
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from dumpyarabot.config import settings

MAX_WORKER_LOG_LINES = 1000
MAX_JOB_LOG_LINES = 1500
MAX_LOG_LINE_CHARS = 1000
WORKER_KEY_TTL = 7 * 86400
JOB_KEY_TTL = 3 * 86400
ALIVE_TTL_S = 90
HEARTBEAT_INTERVAL_S = 20

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
# The capture side never imports arq_jobs (it pulls in the whole job stack, and
# the caller may be arq_jobs itself); this mirrors its URL redaction.
_SECRET_PATTERNS = [
    (re.compile(r"(Bearer\s+)\S+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(Authorization:\s*)\S+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(token[=:]\s*)\S+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(password[=:]\s*)\S+", re.IGNORECASE), r"\1[REDACTED]"),
]

# Context for the job the current task is running (set in process_firmware_dump).
_active_job_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "worker_log_active_job_id", default=None
)
_active_private_urls_var: contextvars.ContextVar[tuple[str, ...]] = (
    contextvars.ContextVar("worker_log_active_private_urls", default=())
)
_current_worker_name: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "worker_log_current_worker_name", default=None
)

# Process-level view of in-flight private jobs: subprocess callbacks and
# background threads on the same worker loop do not inherit ContextVars, but
# they must still redact the private URL of the job that is running.
_process_private_urls: dict[str, set[str]] = {}
_context_lock = threading.Lock()


def _b(key: str) -> str:
    return f"{settings.REDIS_KEY_PREFIX}worker_logs:{key}"


def _sanitize_url(url: str) -> str:
    """Strip userinfo to ``[REDACTED]@host`` and drop query/fragment."""
    try:
        parts = urlsplit(url)
        hostname = parts.hostname or ""
        port = parts.port
    except ValueError:
        return url
    netloc = hostname
    if port:
        netloc = f"{netloc}:{port}"
    if parts.username:
        netloc = f"[REDACTED]@{netloc}"
    sanitized = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    return sanitized or url


def _url_forms(url: str) -> set[str]:
    """The exact URL plus the logged (sanitized) form, for redaction."""
    return {url, _sanitize_url(url)}


def _get_active_private_urls() -> set[str]:
    urls = set(_active_private_urls_var.get())
    with _context_lock:
        for job_urls in _process_private_urls.values():
            urls.update(job_urls)
    return urls


def sanitize_worker_log_line(line: str, private_urls: Iterable[str] = ()) -> str:
    """Strip ANSI, redact secrets and private URLs, truncate to one line."""
    text = _ANSI_RE.sub("", line).replace("\r", "")

    token = settings.TELEGRAM_BOT_TOKEN
    if token:
        text = text.replace(token, "[REDACTED]")

    for url in private_urls:
        for form in _url_forms(url):
            if form:
                text = text.replace(form, "[PRIVATE_URL]")

    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)

    text = _URL_RE.sub(lambda m: _sanitize_url(m.group(0)), text)

    if len(text) > MAX_LOG_LINE_CHARS:
        text = text[:MAX_LOG_LINE_CHARS] + "..."
    return text


def set_active_job_log_context(
    job_id: str | None,
    privdump: bool = False,
    private_url: str | None = None,
    worker_name: str | None = None,
) -> None:
    """Mark the current task (and worker loop, for private URLs) as running a job."""
    _active_job_id.set(job_id)
    if worker_name is not None:
        _current_worker_name.set(worker_name)
    urls = tuple(_url_forms(private_url)) if (privdump and private_url) else ()
    _active_private_urls_var.set(urls)
    if job_id and urls:
        with _context_lock:
            _process_private_urls.setdefault(job_id, set()).update(urls)


def clear_active_job_log_context(job_id: str | None = None) -> None:
    """Undo set_active_job_log_context for a job."""
    _active_job_id.set(None)
    _active_private_urls_var.set(())
    clear_job_id = job_id or ""
    with _context_lock:
        _process_private_urls.pop(clear_job_id, None)


def get_current_worker_name() -> str | None:
    return _current_worker_name.get()


def set_current_worker_name(worker_name: str | None) -> None:
    _current_worker_name.set(worker_name)


def _current_job_id() -> str | None:
    job_id = _active_job_id.get()
    if job_id:
        return job_id
    # Fallback: process_utils sets this for subprocess registration and some
    # call sites only set it.
    try:
        from dumpyarabot import process_utils

        return process_utils._current_job_id.get()
    except Exception:
        return None


class _TeeStream:
    """Write-through wrapper around a text stream that also records lines."""

    def __init__(self, stream: Any, capture: "WorkerLogCapture") -> None:
        self._stream = stream
        self._capture = capture

    def write(self, text: str) -> int:
        written = self._stream.write(text)
        try:
            self._capture._feed(text)
        except Exception:
            pass
        return written

    def writelines(self, lines: Iterable[str]) -> None:
        lines = list(lines)
        self._stream.writelines(lines)
        for line in lines:
            try:
                self._capture._feed(line)
            except Exception:
                pass

    def flush(self) -> None:
        self._stream.flush()

    def isatty(self) -> bool:
        return self._stream.isatty()

    def fileno(self) -> int:
        return self._stream.fileno()

    @property
    def encoding(self) -> Any:
        return getattr(self._stream, "encoding", None)

    @property
    def errors(self) -> Any:
        return getattr(self._stream, "errors", None)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class WorkerLogCapture:
    """Installs worker stdout/stderr tees and flushes captured lines to Redis."""

    def __init__(self, worker_name: str) -> None:
        self.worker_name = worker_name
        self._pending: collections.deque[tuple[str, str | None]] = collections.deque(
            maxlen=2000
        )
        self._event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._tee_local = threading.local()
        self._lock = threading.Lock()
        self._real_stdout: Any = None
        self._real_stderr: Any = None
        self._status = "idle"
        self._current_job_id: str | None = None
        self._started_at = datetime.now(timezone.utc).isoformat()
        self._last_heartbeat = 0.0

    # --- std stream capture -------------------------------------------------

    def install(self) -> None:
        """Replace sys.stdout/stderr with tees (idempotent)."""
        if self._real_stdout is not None:
            return
        self._real_stdout, self._real_stderr = sys.stdout, sys.stderr
        sys.stdout = _TeeStream(self._real_stdout, self)
        sys.stderr = _TeeStream(self._real_stderr, self)

    def uninstall(self) -> None:
        if self._real_stdout is not None:
            sys.stdout, sys.stderr = self._real_stdout, self._real_stderr
        self._real_stdout = self._real_stderr = None

    def _feed(self, text: str) -> None:
        """Split ``text`` into lines and enqueue completed ones."""
        # Any console output produced while recording must not be captured
        # again: it would grow the buffer without bound.
        if getattr(self._tee_local, "active", False):
            return
        self._tee_local.active = True
        try:
            buffer = getattr(self._tee_local, "buffer", "") + text
            lines = buffer.splitlines(keepends=True)
            remainder = ""
            if lines and not lines[-1].endswith(("\n", "\r")):
                remainder = lines.pop()
            if len(remainder) > MAX_LOG_LINE_CHARS:
                lines.append(remainder)
                remainder = ""
            self._tee_local.buffer = remainder
            for line in lines:
                cleaned = line.rstrip("\r\n")
                if cleaned.strip():
                    self._enqueue(cleaned)
        finally:
            self._tee_local.active = False

    def _format(self, job_id: str | None) -> str:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        job_tag = f" [job:{job_id[:8]}]" if job_id else ""
        return f"[{stamp}] [{self.worker_name}]{job_tag} "

    def _enqueue(self, line: str, job_id: str | None = None) -> None:
        if job_id is None:
            job_id = _current_job_id()
        sanitized = sanitize_worker_log_line(line, _get_active_private_urls())
        formatted = self._format(job_id) + sanitized
        with self._lock:
            self._pending.append((formatted, job_id))
        self._wake()

    def _wake(self) -> None:
        loop, event = self._loop, self._event
        if loop is not None and event is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass

    def record_line(self, text: str, job_id: str | None = None) -> None:
        """Enqueue already-captured text (e.g. a command's stderr tail)."""
        if getattr(self._tee_local, "active", False):
            return
        self._tee_local.active = True
        try:
            for line in text.splitlines():
                if line.strip():
                    self._enqueue(line, job_id)
        finally:
            self._tee_local.active = False

    # --- background loop ----------------------------------------------------

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._event = asyncio.Event()
        self.install()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        await self.flush()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self.uninstall()
        await self._write_status("stopped", delete_alive=True)

    async def flush(self) -> None:
        """Push all pending lines to Redis now (best-effort)."""
        with self._lock:
            items = list(self._pending)
            self._pending.clear()
        if not items:
            return
        try:
            from dumpyarabot.arq_config import arq_pool

            pool = await arq_pool.get_pool()
            async with pool.pipeline(transaction=False) as tr:
                worker_key = _b(f"worker:{self.worker_name}")
                for line, job_id in items:
                    tr.rpush(worker_key, line)
                    if job_id:
                        job_key = _b(f"job:{job_id}")
                        tr.rpush(job_key, line)
                        tr.ltrim(job_key, -MAX_JOB_LOG_LINES, -1)
                        tr.expire(job_key, JOB_KEY_TTL)
                tr.ltrim(worker_key, -MAX_WORKER_LOG_LINES, -1)
                tr.expire(worker_key, WORKER_KEY_TTL)
                await tr.execute()
        except Exception:
            pass

    async def set_worker_status(
        self, status: str, current_job_id: str | None = None
    ) -> None:
        # A job finishing must not erase the fact that the worker is draining.
        if self._status == "draining" and status == "idle":
            status = "draining"
            current_job_id = None
        self._status = status
        self._current_job_id = current_job_id
        await self._write_status(status)

    async def _write_status(self, status: str, delete_alive: bool = False) -> None:
        try:
            from dumpyarabot.arq_config import arq_pool

            pool = await arq_pool.get_pool()
            meta = {
                "worker_name": self.worker_name,
                "pid": os.getpid(),
                "started_at": self._started_at,
                "last_seen": datetime.now(timezone.utc).isoformat(),
                "status": status,
                "current_job_id": self._current_job_id,
            }
            meta_key = _b(f"meta:{self.worker_name}")
            alive_key = _b(f"alive:{self.worker_name}")
            await pool.sadd(_b("workers"), self.worker_name)
            await pool.set(meta_key, json.dumps(meta), ex=WORKER_KEY_TTL)
            if delete_alive:
                await pool.delete(alive_key)
            else:
                await pool.set(alive_key, "1", ex=ALIVE_TTL_S)
            self._last_heartbeat = time.monotonic()
        except Exception:
            pass

    async def _run(self) -> None:
        assert self._event is not None
        while True:
            try:
                await asyncio.wait_for(self._event.wait(), timeout=1.0)
                self._event.clear()
            except asyncio.TimeoutError:
                pass
            await self.flush()
            if time.monotonic() - self._last_heartbeat >= HEARTBEAT_INTERVAL_S:
                await self._write_status(self._status)


_capture: WorkerLogCapture | None = None


def install_worker_log_capture(worker_name: str) -> WorkerLogCapture:
    """Install the process-wide capture (idempotent)."""
    global _capture
    if _capture is None:
        _capture = WorkerLogCapture(worker_name)
    return _capture


def get_worker_log_capture() -> WorkerLogCapture | None:
    return _capture


def record_worker_log_line(text: str, job_id: str | None = None) -> None:
    """Capture a line from a command's output into the worker/job buffers."""
    capture = _capture
    if capture is None:
        return
    capture.record_line(text, job_id)


async def set_worker_status(status: str, current_job_id: str | None = None) -> None:
    """Update this worker's status (if a capture is installed)."""
    capture = _capture
    if capture is not None:
        await capture.set_worker_status(status, current_job_id)


# --- bot-side query helpers -------------------------------------------------


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


async def _get_pool() -> Any:
    from dumpyarabot.arq_config import arq_pool

    return await arq_pool.get_pool()


async def _live_worker_jobs() -> dict[str, str]:
    """worker name/id -> job id, from the running_job:* owner records."""
    jobs: dict[str, str] = {}
    try:
        from dumpyarabot.arq_config import arq_pool

        pool = await arq_pool.get_pool()
        prefix = f"{settings.REDIS_KEY_PREFIX}running_job:"
        cursor = 0
        job_ids: list[str] = []
        while True:
            cursor, keys = await pool.scan(cursor=cursor, match=f"{prefix}*", count=100)
            for key in keys:
                decoded = _decode(key)
                if decoded.startswith(prefix) and len(decoded) > len(prefix):
                    job_ids.append(decoded[len(prefix) :])
            if cursor == 0:
                break
        for job_id in job_ids:
            owner = await arq_pool.get_running_job_owner(job_id)
            if owner:
                worker_key = owner.get("worker_name") or owner.get("worker_id")
                if worker_key:
                    jobs[str(worker_key)] = job_id
    except Exception:
        pass
    return jobs


async def list_workers_status() -> list[dict[str, Any]]:
    """Return one status dict per registered worker, sorted by name."""
    pool = await _get_pool()
    try:
        names = sorted(_decode(n) for n in await pool.smembers(_b("workers")))
    except Exception:
        return []
    live_jobs = await _live_worker_jobs()
    result: list[dict[str, Any]] = []
    for name in names:
        online = False
        meta: dict[str, Any] = {}
        log_lines = 0
        try:
            online = bool(await pool.get(_b(f"alive:{name}")))
            raw_meta = await pool.get(_b(f"meta:{name}"))
            if raw_meta:
                meta = json.loads(_decode(raw_meta))
            log_lines = await pool.llen(_b(f"worker:{name}"))
        except Exception:
            pass
        current_job_id = meta.get("current_job_id")
        if online and name in live_jobs:
            current_job_id = live_jobs[name]
        result.append(
            {
                "worker_name": name,
                "online": online,
                "status": meta.get("status", "unknown"),
                "pid": meta.get("pid"),
                "current_job_id": current_job_id,
                "last_seen": meta.get("last_seen"),
                "started_at": meta.get("started_at"),
                "log_lines": log_lines,
            }
        )
    return result


async def get_worker_log_lines(worker_name: str, limit: int | None = 40) -> list[str]:
    pool = await _get_pool()
    try:
        lines = await pool.lrange(
            _b(f"worker:{worker_name}"), -limit if limit else 0, -1
        )
    except Exception:
        return []
    return [_decode(line) for line in lines]


async def get_job_log_lines(job_id: str, limit: int | None = 40) -> list[str]:
    pool = await _get_pool()
    try:
        lines = await pool.lrange(_b(f"job:{job_id}"), -limit if limit else 0, -1)
    except Exception:
        return []
    return [_decode(line) for line in lines]


async def _job_exists(target: str) -> bool:
    try:
        from dumpyarabot.message_queue import message_queue

        if await message_queue.get_job_status(target):
            return True
    except Exception:
        pass
    try:
        pool = await _get_pool()
        return bool(await pool.exists(_b(f"job:{target}")))
    except Exception:
        return False


async def resolve_log_target(target: str) -> tuple[str | None, str | None]:
    """Map a /logs command argument to ``("worker", name)`` or ``("job", id)``."""
    wanted = target.strip()
    if not wanted:
        return (None, None)
    pool = await _get_pool()
    try:
        workers = {_decode(n) for n in await pool.smembers(_b("workers"))}
    except Exception:
        workers = set()
    by_lower = {w.lower(): w for w in workers}

    if wanted.lower() in by_lower:
        return ("worker", by_lower[wanted.lower()])

    # Numeric shorthand: "1" / "01" -> worker_1, "worker1" -> worker_1.
    candidates: list[str] = []
    if wanted.isdigit():
        candidates = [f"worker_{wanted}", f"worker_{int(wanted)}"]
    elif re.fullmatch(r"worker\d+", wanted, re.IGNORECASE):
        suffix = wanted[6:]
        candidates = [f"worker_{suffix}", f"worker_{int(suffix)}"]
    for candidate in candidates:
        if candidate in workers:
            return ("worker", candidate)

    if await _job_exists(wanted):
        return ("job", wanted)

    if len(wanted) >= 4 and re.fullmatch(r"[0-9a-fA-F]+", wanted):
        prefix = wanted.lower()
        matches: set[str] = set()
        try:
            prefix_key = _b(f"job:{prefix}")
            for key in await pool.keys(f"{prefix_key}*"):
                matches.add(_decode(key)[len(_b("job:")) :])
            from dumpyarabot.arq_config import arq_pool

            for job_id in await arq_pool.get_active_job_ids():
                if job_id.lower().startswith(prefix):
                    matches.add(job_id)
        except Exception:
            pass
        if len(matches) == 1:
            return ("job", str(matches.pop()))
    return (None, None)


# --- bot-side rendering helpers ---------------------------------------------

# Telegram rejects a text message over 4096 chars; leave room for the header.
MAX_INLINE_LOG_CHARS = 3800
DEFAULT_LOG_TAIL_LINES = 40
MAX_LOG_TAIL_LINES = 50
MAX_OVERVIEW_JOBS = 5
MAX_OVERVIEW_JOB_BUTTONS = 4


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=False)


def _status_badge(worker: dict[str, Any]) -> str:
    if not worker.get("online"):
        return "🔴 Offline"
    job_id = worker.get("current_job_id")
    if job_id:
        return f"🟢 Online (busy: <code>{_esc(job_id)}</code>)"
    status = worker.get("status")
    if status == "draining":
        return "🟡 Draining"
    return "🟢 Online (idle)"


def _callback_fits(data: str) -> bool:
    return len(data.encode("utf-8")) <= 64


def keyboard_to_dict(markup: Any) -> dict[str, Any]:
    """Serialize an InlineKeyboardMarkup to the dict QueuedMessage stores."""
    return {
        "inline_keyboard": [
            [
                {"text": button.text, "callback_data": button.callback_data}
                for button in row
            ]
            for row in markup.inline_keyboard
        ]
    }


def keyboard_dict_to_markup(keyboard_dict: dict[str, Any]) -> Any:
    """Rebuild an InlineKeyboardMarkup from the dict QueuedMessage stores."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text=button["text"], callback_data=button["callback_data"]
                )
                for button in row
            ]
            for row in keyboard_dict.get("inline_keyboard", [])
        ]
    )


async def format_logs_overview() -> tuple[str, dict[str, Any]]:
    """Build the overview HTML text and its inline keyboard."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    from dumpyarabot.config import (CALLBACK_LOGS_FILE, CALLBACK_LOGS_OVERVIEW,
                                    CALLBACK_LOGS_VIEW)
    from dumpyarabot.message_queue import message_queue

    workers = await list_workers_status()
    lines = ["<b>Worker Logs</b>", ""]
    if not workers:
        lines.append("No workers have reported logs yet.")
    for worker in workers:
        name = worker["worker_name"]
        seen = worker.get("last_seen") or "unknown"
        lines.append(
            f"• <code>{_esc(name)}</code> — {_status_badge(worker)} · "
            f"PID {_esc(worker.get('pid') or '?')} · last seen {_esc(seen)} · "
            f"{worker.get('log_lines', 0)} lines buffered"
        )

    jobs: list[Any] = []
    try:
        jobs = list(await message_queue.get_active_jobs_with_metadata())
        jobs += list(
            await message_queue.get_recent_jobs_with_metadata(limit=MAX_OVERVIEW_JOBS)
        )
    except Exception:
        pass
    jobs = jobs[:MAX_OVERVIEW_JOBS]

    lines += ["", "<b>Active &amp; recent jobs</b>"]
    if not jobs:
        lines.append("No active or recent jobs.")
    rows: list[list[Any]] = []
    for worker in workers:
        name = worker["worker_name"]
        view = f"{CALLBACK_LOGS_VIEW}w:{name}"
        file_cb = f"{CALLBACK_LOGS_FILE}w:{name}"
        if not (_callback_fits(view) and _callback_fits(file_cb)):
            continue
        rows.append(
            [
                InlineKeyboardButton(f"📋 {name}", callback_data=view),
                InlineKeyboardButton("📄 .txt", callback_data=file_cb),
            ]
        )
    for index, job in enumerate(jobs):
        job_id = str(job.job_id)
        worker_name = getattr(job, "worker_id", None) or "—"
        lines.append(
            f"• <code>{_esc(job_id[:8])}</code> · {_esc(getattr(job.status, 'value', job.status))}"
            f" · {_esc(worker_name)}"
        )
        if index >= MAX_OVERVIEW_JOB_BUTTONS:
            continue
        view = f"{CALLBACK_LOGS_VIEW}j:{job_id}"
        file_cb = f"{CALLBACK_LOGS_FILE}j:{job_id}"
        if not (_callback_fits(view) and _callback_fits(file_cb)):
            continue
        rows.append(
            [
                InlineKeyboardButton(f"🔎 Job {job_id[:8]}", callback_data=view),
                InlineKeyboardButton("📄 .txt", callback_data=file_cb),
            ]
        )
    rows.append(
        [InlineKeyboardButton("🔄 Refresh", callback_data=CALLBACK_LOGS_OVERVIEW)]
    )

    lines += ["", "Usage: <code>/logs &lt;worker|job_id&gt; [lines|file]</code>"]
    return "\n".join(lines), keyboard_to_dict(InlineKeyboardMarkup(rows))


def _clip_to_chars(lines: list[str], max_chars: int) -> tuple[str, int]:
    """Join lines (escaped with ``html.escape``) into a string of at most
    ``max_chars``, dropping the oldest lines first. Returns the text and the
    number of lines that were kept."""
    escaped = [html.escape(line, quote=False) for line in lines]
    while True:
        text = "\n".join(escaped)
        if len(text) <= max_chars or len(escaped) == 1:
            break
        escaped = escaped[1:]
    if len(text) <= max_chars:
        return text, len(escaped)
    # Never slice escaped HTML: find the longest raw prefix whose escaped form
    # (plus "...") fits, so entities stay intact.
    raw = lines[-1].encode("utf-8")[: max_chars * 4]
    while raw:
        try:
            candidate = raw.decode("utf-8")
        except UnicodeDecodeError:
            raw = raw[:-1]
            continue
        if len(html.escape(candidate + "...", quote=False)) <= max_chars:
            break
        raw = raw[:-1]
    return html.escape(candidate + "...", quote=False), len(escaped)


def log_view_text(kind: str, target: str, raw: list[str], show_lines: int) -> str:
    """Render the HTML preview for a tail of ``raw`` lines."""
    if kind == "worker":
        title = f"Worker Logs: <code>{html.escape(target, quote=False)}</code>"
    else:
        title = f"Job Logs: <code>{html.escape(target[:8], quote=False)}</code>"
    if not raw:
        return f"<b>{title}</b>\n\nNo logs recorded yet for <code>{html.escape(target, quote=False)}</code>."
    if show_lines > 0:
        raw = raw[-show_lines:]
    header = f"<b>{title}</b> (last {len(raw)} lines)"
    pre, shown = _clip_to_chars(raw, MAX_INLINE_LOG_CHARS - 300)
    if shown < len(raw):
        header += f"\nShowing last {shown} lines inline; tap Full .txt for all."
    return f"{header}\n\n<pre>{pre}</pre>"


def log_view_keyboard(kind: str, target: str) -> dict[str, Any]:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    from dumpyarabot.config import (CALLBACK_LOGS_FILE, CALLBACK_LOGS_OVERVIEW,
                                    CALLBACK_LOGS_VIEW)

    marker = kind[0]
    view_cb = f"{CALLBACK_LOGS_VIEW}{marker}:{target}"
    file_cb = f"{CALLBACK_LOGS_FILE}{marker}:{target}"
    rows = []
    row = []
    if _callback_fits(view_cb):
        row.append(InlineKeyboardButton("🔄 Refresh", callback_data=view_cb))
    if _callback_fits(file_cb):
        row.append(InlineKeyboardButton("📄 Full .txt", callback_data=file_cb))
    if row:
        rows.append(row)
    rows.append(
        [InlineKeyboardButton("⬅️ Overview", callback_data=CALLBACK_LOGS_OVERVIEW)]
    )
    return keyboard_to_dict(InlineKeyboardMarkup(rows))


async def get_target_log_lines(kind: str, target: str) -> list[str]:
    if kind == "worker":
        return await get_worker_log_lines(target, limit=None)
    return await get_job_log_lines(target, limit=None)


def log_filename(kind: str, target: str) -> str:
    short = target[:8] if kind == "job" else target
    return f"{kind}_{short}.txt"


def render_document(content_lines: list[str]) -> bytes:
    return "\n".join(content_lines).encode("utf-8", "replace")
