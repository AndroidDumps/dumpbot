"""ARQ job functions for firmware dump processing.

This module contains ARQ job functions that replace the custom worker system
while preserving all Telegram messaging features and cross-chat functionality.
"""

import asyncio
import contextlib
import re
import tempfile
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Optional
from urllib.parse import urlsplit, urlunsplit

from rich.console import Console

from dumpyarabot.aria2_manager import DownloadProgress
from dumpyarabot.config import settings
from dumpyarabot.firmware_downloader import FirmwareDownloader
from dumpyarabot.firmware_extractor import FirmwareExtractor
from dumpyarabot.message_formatting import (
    format_comprehensive_progress_message,
    format_download_progress,
)
from dumpyarabot.message_queue import message_queue
from dumpyarabot.process_utils import (
    reset_current_job_id,
    run_to_completion,
    set_current_job_id,
)
from dumpyarabot.property_extractor import PropertyExtractor
from dumpyarabot.repo_manager import BranchAlreadyExistsError, RepoManager
from dumpyarabot.schemas import DumpJob

console = Console()

# Ordering keys for the stored status text (STORE_LATEST_STATUS_TEXT keeps the
# text with the highest sequence). Progress texts use their percentage, clamped
# to 0-100. A terminal text (completed, failed, cancelled, timed out) uses a
# value above that range, thus no progress text that is still in flight (the
# aria2 callback, PeriodicTimerUpdate, edits already queued for the consumer)
# can replace it. Two terminal texts tie on the sequence, and the later
# timestamp wins.
_MAX_PROGRESS_SEQUENCE: float = 100.0
_TERMINAL_STATUS_SEQUENCE: float = 101.0

# Progress "current_step" values that mark a terminal status.
_TERMINAL_STEPS = frozenset({"Cancelled", "Failed", "Timed out"})

# arq's job_timeout cancels the job task the same way a user abort or a worker
# shutdown does (CancelledError). A cancel that lands this close to the time
# limit, with no user cancel flag, is treated as the timeout.
_TIMEOUT_DETECTION_SLACK_S: float = 30.0

# Patterns to sanitize from tracebacks to prevent credential exposure
_SENSITIVE_PATTERNS = [
    re.compile(r'(Bearer\s+)\S+', re.IGNORECASE),
    re.compile(r'(Authorization:\s*)\S+', re.IGNORECASE),
    re.compile(r'(token[=:]\s*)\S+', re.IGNORECASE),
    re.compile(r'(password[=:]\s*)\S+', re.IGNORECASE),
]
_URL_PATTERN = re.compile(r'https?://[^\s<>"\']+', re.IGNORECASE)


def _sanitize_traceback(tb_str: str) -> str:
    """Remove sensitive tokens and credentials from traceback strings."""
    for pattern in _SENSITIVE_PATTERNS:
        tb_str = pattern.sub(r'\1[REDACTED]', tb_str)
    return _URL_PATTERN.sub(
        lambda match: _sanitize_url_for_log(match.group(0).rstrip(".,;:!?)\"]}'")),
        tb_str,
    )


def _sanitize_text(value: Any) -> str:
    """Sanitize arbitrary log text."""
    return _sanitize_traceback(str(value))


def _derive_last_successful_step(progress_history: list[Dict[str, Any]], failed_step: Optional[str] = None) -> Optional[str]:
    """Return the most recent successful step before a failed step, if known."""
    if not progress_history:
        return None

    if failed_step:
        for entry in reversed(progress_history):
            message = entry.get("message")
            if message and message != failed_step:
                return message
        return None

    latest = progress_history[-1].get("message")
    return latest if latest else None


def _sanitize_url_for_log(url_value: Any) -> str:
    """Redact credentials and query parameters from logged URLs."""
    url = str(url_value or "unknown")
    try:
        parts = urlsplit(url)
    except ValueError:
        return url

    try:
        hostname = parts.hostname or ""
        port = parts.port
        username = parts.username
    except ValueError:
        return url

    netloc = hostname
    if port:
        netloc = f"{netloc}:{port}"
    if username:
        netloc = f"[REDACTED]@{netloc}"

    sanitized = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    return sanitized or url


class PeriodicTimerUpdate:
    """Context manager for periodic elapsed time updates during long operations."""

    def __init__(self, job_data: Dict[str, Any], message: str, progress: Dict[str, Any], interval: int = 30):
        self.job_data = job_data
        self.message = message
        self.progress = progress
        self.interval = interval
        self.task = None
        self.running = False

    async def __aenter__(self):
        self.running = True
        self.task = asyncio.create_task(self._periodic_update())
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.running = False
        if self.task and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

    async def _periodic_update(self):
        """Send periodic updates with refreshed elapsed time."""
        try:
            while self.running:
                await asyncio.sleep(self.interval)
                if self.running:  # Check again after sleep
                    if not self._has_recent_status_activity():
                        await _send_status_update(
                            self.job_data,
                            self.message,
                            self.progress,
                            self.job_data.get("metadata"),
                            record_activity=False,
                        )
        except asyncio.CancelledError:
            pass

    def _has_recent_status_activity(self) -> bool:
        """Return whether a non-periodic status update was sent within this interval."""
        last_activity = self.job_data.get("_last_status_activity_at")
        if last_activity is None:
            return False
        try:
            elapsed = datetime.now(timezone.utc).timestamp() - float(last_activity)
        except (TypeError, ValueError):
            return False
        return elapsed < self.interval


def _status_update_sequence(progress: Optional[Dict[str, Any]]) -> float:
    """Return the monotonic ordering key for the latest rendered job status.

    A terminal status (a step in _TERMINAL_STEPS, or the 100% success step)
    gets _TERMINAL_STATUS_SEQUENCE. Any other status gets its percentage,
    clamped to the 0-100 progress range.
    """
    if progress:
        if progress.get("current_step") in _TERMINAL_STEPS:
            return _TERMINAL_STATUS_SEQUENCE
        try:
            percentage = float(progress.get("percentage", 0.0))
        except (TypeError, ValueError):
            return 0.0
        if percentage >= _MAX_PROGRESS_SEQUENCE:
            return _TERMINAL_STATUS_SEQUENCE
        return max(0.0, percentage)
    return 0.0


async def _send_status_update(
    job_data: Dict[str, Any],
    message: str,
    progress: Optional[Dict[str, Any]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    record_activity: bool = True
) -> None:
    """Send a status update message using the existing message queue - PRESERVING ALL TELEGRAM FEATURES."""

    status_timestamp = datetime.now(timezone.utc).timestamp()
    status_sequence = _status_update_sequence(progress)

    # Format the comprehensive progress message with metadata support
    formatted_message = await format_comprehensive_progress_message(job_data, message, progress, metadata)
    await message_queue.store_latest_status_text(
        job_data["job_id"],
        formatted_message,
        sequence=status_sequence,
        timestamp=status_timestamp,
    )

    # PRESERVE: Check for required message context (from original logic)
    initial_message_id = job_data.get("initial_message_id")
    initial_chat_id = job_data.get("initial_chat_id")

    # A retry or a crash recovery can reload the job without the status message
    # reference. Look for a message that the worker made before.
    if not initial_message_id or not initial_chat_id:
        ref = await message_queue.get_status_message_ref(str(job_data.get("job_id", "")))
        if ref:
            initial_chat_id, initial_message_id = ref
            job_data["initial_message_id"] = initial_message_id
            job_data["initial_chat_id"] = initial_chat_id

    if not initial_message_id or not initial_chat_id:
        console.print(f"[red]ERROR: Job {job_data['job_id']} missing initial message reference! Cannot send updates.[/red]")
        return

    chat_id = initial_chat_id

    # Use cross-chat edits only for moderated requests that created a bot-owned status
    # message in the primary allowed chat. Direct dumps should always edit in-place.
    dump_args_initial_message_id = job_data["dump_args"].get("initial_message_id")
    is_moderated_request = bool(job_data.get("metadata", {}).get("telegram_context", {}).get("moderated_request"))
    original_chat_id = (job_data.get("metadata", {}).get("telegram_context", {}) or {}).get("chat_id", initial_chat_id)

    primary_allowed_chat = settings.ALLOWED_CHATS[0] if settings.ALLOWED_CHATS else None

    if is_moderated_request and dump_args_initial_message_id and primary_allowed_chat is not None:
        # Cross-chat update for moderated system - edit with cross-chat reply
        await message_queue.send_cross_chat_edit(
            chat_id=primary_allowed_chat,
            text=formatted_message,
            edit_message_id=initial_message_id,
            reply_to_message_id=dump_args_initial_message_id,
            reply_to_chat_id=original_chat_id,
            context={
                "job_id": job_data["job_id"],
                "worker_id": "arq_worker",
                "progress": progress
            }
        )
        if record_activity:
            job_data["_last_status_activity_at"] = status_timestamp
    else:
        # Same-chat update - edit the initial message
        await message_queue.send_status_update(
            chat_id=chat_id,
            text=formatted_message,
            edit_message_id=initial_message_id,
            parse_mode=settings.DEFAULT_PARSE_MODE,
            context={
                "job_id": job_data["job_id"],
                "worker_id": "arq_worker",
                "progress": progress
            }
        )
        if record_activity:
            job_data["_last_status_activity_at"] = status_timestamp


def _build_failure_log_text(job_data: Dict[str, Any]) -> str:
    """Assemble a plain-text failure log from job metadata."""
    lines = ["=== DUMPYARABOT JOB FAILURE LOG ==="]

    lines.append(f"Job ID:   {job_data.get('job_id', 'unknown')}")
    lines.append(f"Worker:   {job_data.get('worker_id', 'unknown')}")
    url = (job_data.get("dump_args") or {}).get("url", "unknown")
    lines.append(f"URL:      {_sanitize_url_for_log(url)}")

    metadata = job_data.get("metadata") or {}
    lines.append(f"Started:  {metadata.get('start_time', 'unknown')}")
    lines.append(f"Failed:   {metadata.get('end_time', 'unknown')}")

    lines.append("\n=== PROGRESS HISTORY ===")
    for entry in metadata.get("progress_history") or []:
        ts = entry.get("timestamp", "")
        msg = entry.get("message", "")
        try:
            pct_display = f"{float(entry.get('percentage', 0) or 0):.0f}%"
        except (TypeError, ValueError):
            pct_display = "?%"
        lines.append(f"[{ts}] ({pct_display}) {_sanitize_text(msg)}")

    error_ctx = metadata.get("error_context") or {}
    if error_ctx:
        lines.append("\n=== ERROR CONTEXT ===")
        lines.append(f"Failed at:       {_sanitize_text(error_ctx.get('current_step', 'unknown'))}")
        if error_ctx.get('last_successful_step'):
            lines.append(f"Last successful: {_sanitize_text(error_ctx['last_successful_step'])}")
        lines.append(f"Error message:   {_sanitize_text(error_ctx.get('message', 'unknown'))}")
        tb = error_ctx.get("traceback")
        if tb:
            lines.append("\n=== TRACEBACK (sanitized) ===")
            lines.append(_sanitize_traceback(tb))

    return "\n".join(lines)


async def _send_failure_notification(
    job_data: Dict[str, Any],
    error_details: str,
    send_log: bool = True,
    terminal_step: str = "Failed",
) -> None:
    """Send a failure notification using existing message queue - PRESERVING ALL TELEGRAM FEATURES.

    Args:
        job_data: The job.
        error_details: The reason, shown in the message.
        send_log: Whether to also send the failure log file.
        terminal_step: The terminal state to render: "Failed" or "Timed out".
    """

    try:
        # Recover last known progress from metadata history
        metadata = job_data.get("metadata") or {}
        progress_history = metadata.get("progress_history") or []
        last_progress = progress_history[-1] if progress_history else {}
        error_ctx = metadata.get("error_context") or {}
        last_step = error_ctx.get("current_step") or last_progress.get("message", "Unknown step")
        last_pct = last_progress.get("percentage", 0.0)

        failure_progress = {
            "current_step": terminal_step,
            "total_steps": 25,
            "current_step_number": len(progress_history),
            "percentage": last_pct,
            "error_message": error_details
        }

        formatted_message = await format_comprehensive_progress_message(
            job_data,
            f" {terminal_step} at: {last_step}",
            failure_progress,
            metadata,
        )
        status_timestamp = datetime.now(timezone.utc).timestamp()
        await message_queue.store_latest_status_text(
            job_data.get("job_id", "unknown"),
            formatted_message,
            sequence=_status_update_sequence(failure_progress),
            timestamp=status_timestamp,
        )

        # PRESERVE: Check for required message context
        initial_message_id = job_data.get("initial_message_id")
        initial_chat_id = job_data.get("initial_chat_id")

        # A retry or a crash recovery can reload the job without the status
        # message reference. Look for a message that the worker made before.
        if not initial_message_id or not initial_chat_id:
            ref = await message_queue.get_status_message_ref(str(job_data.get("job_id", "unknown")))
            if ref:
                initial_chat_id, initial_message_id = ref
                job_data["initial_message_id"] = initial_message_id
                job_data["initial_chat_id"] = initial_chat_id

        if not initial_message_id or not initial_chat_id:
            console.print(f"[red]ERROR: Job {job_data.get('job_id', 'unknown')} missing initial message reference! Cannot send failure update.[/red]")
            console.print(f"[red]Job data keys: {list(job_data.keys())}[/red]")
            return

        chat_id = initial_chat_id

        # Use cross-chat edits only for moderated requests that created a bot-owned
        # status message in the primary allowed chat.
        dump_args_initial_message_id = job_data.get("dump_args", {}).get("initial_message_id")
        is_moderated_request = bool(job_data.get("metadata", {}).get("telegram_context", {}).get("moderated_request"))
        original_chat_id = (job_data.get("metadata", {}).get("telegram_context", {}) or {}).get("chat_id", initial_chat_id)

        primary_allowed_chat = settings.ALLOWED_CHATS[0] if settings.ALLOWED_CHATS else None

        if is_moderated_request and dump_args_initial_message_id and primary_allowed_chat is not None:
            # Cross-chat failure update for moderated system - edit with cross-chat reply
            await message_queue.send_cross_chat_edit(
                chat_id=primary_allowed_chat,
                text=formatted_message,
                edit_message_id=initial_message_id,
                reply_to_message_id=dump_args_initial_message_id,
                reply_to_chat_id=original_chat_id,
                context={"job_id": job_data.get("job_id", "unknown"), "type": "failure"}
            )
        else:
            # Same-chat failure update - edit the initial message
            await message_queue.send_status_update(
                chat_id=chat_id,
                text=formatted_message,
                edit_message_id=initial_message_id,
                parse_mode=settings.DEFAULT_PARSE_MODE,
                context={"job_id": job_data.get("job_id", "unknown"), "type": "failure"}
            )

        console.print(f"[green]Sent failure notification for job {job_data.get('job_id', 'unknown')}[/green]")

        if send_log:
            # Send failure log as a text file for debugging
            try:
                log_text = _build_failure_log_text(job_data)
                log_bytes = log_text.encode("utf-8")
                job_id_short = str(job_data.get("job_id", "unknown"))[:8]
                filename = f"dump_failure_{job_id_short}.txt"
                target_chat = primary_allowed_chat if is_moderated_request and primary_allowed_chat is not None else chat_id
                await message_queue.send_document(
                    chat_id=target_chat,
                    content=log_bytes,
                    filename=filename,
                    caption="Failure log",
                )
            except Exception as log_err:
                console.print(f"[yellow]Could not queue failure log file: {log_err}[/yellow]")

    except Exception as e:
        console.print(f"[red]Failed to send failure notification: {e}[/red]")
        console.print_exception()


async def _send_cancelled_notification(job_data: Dict[str, Any]) -> None:
    """Turn the job's progress message into a terminal cancelled state.

    A cancel lands while progress updates are still in flight (the aria2
    callback, PeriodicTimerUpdate, edits already queued for the consumer).
    Those would put the old text back, because the consumer re-reads the
    stored status text of the job before every edit (_process_message).
    _status_update_sequence gives a cancelled update the terminal sequence,
    above the 0-100 progress range, thus STORE_LATEST_STATUS_TEXT discards any later
    progress text and every queued edit renders this message instead.

    No failure log file here: the user asked for the stop, there is nothing
    to debug.
    """
    from dumpyarabot.arq_config import arq_pool
    from dumpyarabot.utils import escape_markdown

    try:
        metadata = job_data.get("metadata") or {}
        progress_history = metadata.get("progress_history") or []
        last_progress = progress_history[-1] if progress_history else {}
        last_step = last_progress.get("message", "Unknown step")

        # Who asked is a nicety; the terminal message is not. A Redis blip
        # here must not take the whole cancellation notice down with it.
        try:
            requester = await arq_pool.get_job_cancel_requester(job_data.get("job_id", ""))
        except Exception:
            requester = None
        # Rendered as plain text, so an underscore in a username would
        # otherwise break the Markdown edit.
        by_whom = f" as requested by {escape_markdown(requester)}" if requester else ""

        cancel_progress = {
            "current_step": "Cancelled",
            "total_steps": 25,
            "current_step_number": len(progress_history),
            "percentage": last_progress.get("percentage", 0.0),
        }

        await _send_status_update(
            job_data,
            f" Cancelled{by_whom} at: {last_step}",
            cancel_progress,
            metadata,
        )
        console.print(
            f"[yellow]Sent cancellation notice for job {job_data.get('job_id', 'unknown')}[/yellow]"
        )
    except Exception as e:
        console.print(f"[red]Failed to send cancellation notice: {e}[/red]")


async def _send_dequeued_notification(job_data: Dict[str, Any], requested_by: Optional[str] = None) -> None:
    """Turn the status message of a job that never started into a terminal state.

    Used when /cancel or /clearqueue takes a job out of the queue before a
    worker picked it, thus no worker will ever edit its "Queued" message.

    Args:
        job_data: The job, as enqueued.
        requested_by: Who removed it, if known.
    """
    from dumpyarabot.utils import escape_markdown

    try:
        by_whom = f" by {escape_markdown(requested_by)}" if requested_by else ""
        cancel_progress = {
            "current_step": "Cancelled",
            "total_steps": 25,
            "current_step_number": 0,
            "percentage": 0.0,
        }
        await _send_status_update(
            job_data,
            f" Removed from the queue{by_whom} before it started",
            cancel_progress,
            job_data.get("metadata") or {},
        )
    except Exception as e:
        console.print(
            f"[red]Failed to send dequeue notice for job {job_data.get('job_id', 'unknown')}: {e}[/red]"
        )


@contextlib.asynccontextmanager
async def _job_work_dir(prefix: str, base: Optional[str]) -> AsyncIterator[str]:
    """Create the per-job work directory and remove it off the event loop.

    A work dir holds many GB. A synchronous rmtree on the event loop blocks
    every other job of this worker, and after a timeout it delays the end of
    the job past arq's in-progress key TTL, which lets another worker start
    the same job.

    Args:
        prefix: Directory name prefix (``dump_<job_id>_``).
        base: Parent directory, or None for the system tempdir.

    Yields:
        The path of the directory.
    """
    tmp = tempfile.TemporaryDirectory(prefix=prefix, dir=base)
    try:
        yield tmp.name
    finally:
        try:
            # TemporaryDirectory.cleanup also fixes read-only entries.
            await asyncio.to_thread(tmp.cleanup)
        except Exception as e:
            # The startup sweep removes what is left.
            console.print(f"[red]Could not remove work dir {tmp.name}: {e}[/red]")


def _validate_repo_root() -> None:
    """Fail before downloading if ``<REPO_ROOT>/dumps`` is missing.

    Raises:
        Exception: If it is not a directory.
    """
    org_dir = Path(settings.REPO_ROOT) / "dumps"
    if not org_dir.is_dir():
        raise Exception(f"Dump repository root is not a directory: {org_dir}")


async def update_progress_with_metadata(
    job_data: Dict[str, Any],
    step: str,
    percentage: float,
    extra_info: Optional[Dict[str, Any]] = None,
    check_cancel: bool = True,
) -> None:
    """Helper function for progress updates with metadata tracking.

    ``check_cancel=False`` skips the cooperative cancel checkpoint, for the
    steps after the dump is published.
    """
    metadata = job_data["metadata"]

    progress_update = {
        "message": step,
        "percentage": percentage,
        "timestamp": datetime.now(timezone.utc).isoformat()
    }

    if extra_info:
        progress_update.update(extra_info)

    metadata["progress_history"].append(progress_update)

    progress_data = {
        "current_step": step,
        "percentage": percentage,
        "current_step_number": len(metadata["progress_history"]),
        "total_steps": 25
    }

    if check_cancel:
        await _raise_if_job_cancel_requested(job_data["job_id"])
    await _send_status_update(job_data, step, progress_data, metadata)


async def process_firmware_dump(ctx, job_data: Dict[str, Any]) -> Dict[str, Any]:
    """Download, extract and publish one firmware dump (ARQ job).

    Args:
        ctx: ARQ job context.
        job_data: Serialized job.

    Returns:
        The job result, with ``success`` and ``metadata``.
    """
    job_id = job_data["job_id"]
    console.print(f"[blue]ARQ processing job {job_id}[/blue]")
    job_token = None
    started_at = time.monotonic()
    from dumpyarabot.arq_config import arq_pool

    try:
        # Initialize metadata
        job_data["metadata"] = job_data.get("metadata", {})
        job_data["metadata"].update({
            "start_time": datetime.now(timezone.utc).isoformat(),
            "progress_history": [],
            "status": "running"
        })

        # Add ARQ job metadata for tracking
        job_data["arq_job_id"] = ctx.get('job_id')
        job_data["worker_id"] = f"arq@{job_data['arq_job_id'][:8]}" if job_data["arq_job_id"] else "arq_worker"

        # Ownership registration happens in the ARQ on_job_start hook
        # (arq_config.on_job_start) before this function runs. The
        # cancel-request clear is also done there.
        job_token = set_current_job_id(job_id)

        # A retry (e.g. after a worker restart) starts again at 0%. Drop the
        # stored text of the earlier try, or its higher sequence would reject
        # every progress text of this one.
        if (ctx.get("job_try") or 1) > 1:
            try:
                await message_queue.clear_latest_status_text(job_id)
            except Exception as e:
                console.print(f"[yellow]Could not reset status text for retried job {job_id}: {e}[/yellow]")

        # Verify Telegram context before doing any heavy work.
        # If the bot can no longer reach the initial message (blocked, deleted, etc.)
        # there is no point running a 2-hour job that nobody can monitor.
        try:
            await message_queue.verify_telegram_context(job_data)
        except Exception as e:
            console.print(f"[red]Job {job_id}: aborting early - {e}[/red]")
            job_data["metadata"].update({
                "status": "failed",
                "end_time": datetime.now(timezone.utc).isoformat(),
                "error_context": {"message": _sanitize_text(str(e)), "current_step": "Telegram verification"},
            })
            # Do not queue a failure notification from this early-return path.
            # Preflight failures can include Telegram reachability problems or
            # transient Redis/bot initialization failures before normal job setup.
            return {"success": False, "error": str(e), "metadata": job_data["metadata"]}

        # Pick the work-dir base (the first configured one with enough free
        # space) before creating the per-job tempdir. Invalid or full bases
        # fail the job here, before anything is downloaded. None means the
        # system tempdir.
        chosen_base = settings.pick_work_dir_base()
        work_dir_base = str(chosen_base) if chosen_base is not None else None

        # Create temporary work directory (rooted under WORK_DIR_BASE if set,
        # otherwise the system tempdir).
        async with _job_work_dir(f"dump_{job_id}_", work_dir_base) as temp_dir:
            work_dir = Path(temp_dir)
            console.print(f"[blue]Working directory: {work_dir}[/blue]")

            try:
                # Initialize components (exact same as original)
                await _raise_if_job_cancel_requested(job_id)
                downloader = FirmwareDownloader(str(work_dir))
                extractor = FirmwareExtractor(str(work_dir))
                prop_extractor = PropertyExtractor(str(work_dir))
                repo_manager = RepoManager(str(work_dir))

                # Step 1: Environment setup and URL validation (4%)
                await update_progress_with_metadata(job_data, " Validating URL and setting up environment...", 4.0)

                # Step 2: Repository storage validation (8%)
                await update_progress_with_metadata(job_data, " Validating repository storage...", 8.0)
                _validate_repo_root()
                is_whitelisted = await repo_manager.check_whitelist(str(job_data["dump_args"]["url"]))

                # Step 3: URL optimization and mirror selection (12%)
                await update_progress_with_metadata(job_data, " Optimizing download URL and selecting mirrors...", 12.0)

                # Step 4: Starting download (15%)
                await update_progress_with_metadata(job_data, " Downloading firmware...", 15.0)

                # Create DumpJob object for components that need it
                dump_job = DumpJob.model_validate(job_data)

                # Download with live progress via aria2 RPC callback.
                # Download progress is mapped into the 15%-50% band of overall job progress.
                async def _on_download_progress(dp: DownloadProgress) -> None:
                    dl_pct = dp.percentage  # 0-100 within download
                    overall_pct = 15.0 + (dl_pct / 100.0) * 35.0  # map to 15%-50%
                    dl_info = format_download_progress(dp)
                    step_msg = f" Downloading firmware...\n{dl_info}"

                    progress_data = {
                        "current_step": step_msg,
                        "percentage": overall_pct,
                        "current_step_number": 4,
                        "total_steps": 25,
                    }
                    await _send_status_update(job_data, step_msg, progress_data, job_data.get("metadata"))

                # Use PeriodicTimerUpdate as a fallback for downloaders without
                # live progress (Google Drive, MediaFire, MEGA, wget fallback).
                # When aria2 RPC is active, the callback above sends updates instead.
                download_progress = {
                    "current_step": "Download",
                    "total_steps": 25,
                    "current_step_number": 4,
                    "percentage": 15.0,
                }
                async with PeriodicTimerUpdate(job_data, " Downloading firmware...", download_progress):
                    firmware_path, firmware_name = await downloader.download_firmware(
                        dump_job, on_progress=_on_download_progress
                    )

                # Step 5: Download completed (50%)
                await update_progress_with_metadata(job_data, " Firmware download completed", 50.0)

                # Step 6: Starting firmware extraction (52%)
                await update_progress_with_metadata(job_data, " Extracting firmware partitions...", 52.0)

                # Use periodic timer for extraction operation
                async with PeriodicTimerUpdate(job_data, " Extracting firmware partitions...", {"current_step": "Extract", "total_steps": 25, "current_step_number": 6, "percentage": 52.0}):
                    await extractor.extract_firmware(dump_job, firmware_path)

                # Step 7: Firmware extraction completed (56%)
                await update_progress_with_metadata(job_data, " Firmware extraction completed", 56.0)

                # Step 8: Process boot images (58%)
                await update_progress_with_metadata(job_data, " Processing boot images...", 58.0)
                await extractor.process_boot_images()

                # Step 9: Generate board-info.txt (60%)
                await update_progress_with_metadata(job_data, " Generating board-info.txt...", 60.0)
                await prop_extractor.generate_board_info()

                # Step 10: Generate all_files.txt (62%)
                await update_progress_with_metadata(job_data, " Generating all_files.txt...", 62.0)
                await prop_extractor.generate_all_files_list()

                # Step 11: Generate device tree (64%)
                await update_progress_with_metadata(job_data, " Generating device tree...", 64.0)
                await prop_extractor.generate_device_tree()

                # Step 12: Extracting device properties (66%)
                await update_progress_with_metadata(job_data, " Extracting device properties...", 66.0)
                device_props = await prop_extractor.extract_properties()
                job_data["metadata"]["device_info"] = device_props
                await update_progress_with_metadata(job_data, " Device analysis completed", 68.0)

                # Step 13: Checking repository (70%)
                await update_progress_with_metadata(job_data, " Checking repository...", 70.0)

                # Step 14: Checking branch (72%)
                await update_progress_with_metadata(job_data, " Checking branch...", 72.0)

                # Step 15: Committing and pushing (74%)
                await update_progress_with_metadata(job_data, " Pushing to repository...", 74.0)

                # Use periodic timer for the push (longest post-download operation)
                push_progress = {
                    "current_step": "Push",
                    "total_steps": 25,
                    "current_step_number": 15,
                    "percentage": 74.0,
                }
                async with PeriodicTimerUpdate(job_data, " Pushing to repository...", push_progress):
                    repo_url, repo_path = await repo_manager.create_and_push_repository(
                        device_props,
                        force=job_data["dump_args"].get("force", False),
                    )

                # The branch is published (update-ref succeeded inside
                # create_and_push_repository). A cancel from here on would
                # mark a published dump as cancelled and skip the channel
                # post, so stop honoring it and finish the job.
                result, cancelled = await run_to_completion(
                    _finish_published_dump(job_data, repo_manager, device_props, repo_url, repo_path, is_whitelisted)
                )
                if cancelled:
                    console.print(
                        f"[yellow]Job {job_id}: cancel arrived after publish; finished the job instead[/yellow]"
                    )
                return result

            except BranchAlreadyExistsError as e:
                console.print(f"[yellow]Job {job_id}: {e}[/yellow]")
                metadata = job_data.get("metadata") or {}
                progress_history = metadata.get("progress_history") or []
                failed_step = (
                    progress_history[-1].get("message")
                    if progress_history
                    else None
                )
                job_data["metadata"].update({
                    "status": "failed",
                    "end_time": datetime.now(timezone.utc).isoformat(),
                    "repository": {"url": e.repo_url, "path": e.repo_path},
                    "error_context": {
                        "message": str(e),
                        "current_step": "Branch already exists",
                        "last_successful_step": _derive_last_successful_step(
                            progress_history,
                            failed_step,
                        ),
                        "failure_time": datetime.now(timezone.utc).isoformat(),
                    },
                })
                await _send_failure_notification(job_data, str(e), send_log=False)
                return {
                    "success": False,
                    "error": str(e),
                    "error_type": "branch_already_exists",
                    "repository_url": e.repo_url,
                    "metadata": job_data["metadata"],
                }
            except JobCancelledError as e:
                job_data["metadata"].update({
                    "status": "cancelled",
                    "end_time": datetime.now(timezone.utc).isoformat(),
                    "error_context": {
                        "message": _sanitize_text(str(e)),
                        "current_step": "Cancellation requested",
                        "failure_time": datetime.now(timezone.utc).isoformat(),
                    }
                })
                await _send_cancelled_notification(job_data)
                return {"success": False, "error": str(e), "metadata": job_data["metadata"]}
            except asyncio.CancelledError:
                # CancelledError is a BaseException, so the handler below
                # never sees it. Three things raise it, and each needs its
                # own terminal state:
                #  - a user abort (Job.abort -> task.cancel): "Cancelled".
                #  - arq's job_timeout (wait_for cancels the task): "Timed out".
                #  - a worker shutdown (SIGTERM/SIGINT): arq puts the job back
                #    in the queue, so post no terminal state that the retry
                #    would then have to fight.
                reason = await _classify_job_cancellation(job_id, started_at)
                if reason == "user":
                    console.print(f"[yellow]Job {job_id} aborted by cancellation request[/yellow]")
                    job_data["metadata"].update({
                        "status": "cancelled",
                        "end_time": datetime.now(timezone.utc).isoformat(),
                        "error_context": {
                            "message": f"Job {job_id} was cancelled",
                            "current_step": "Cancellation requested",
                            "failure_time": datetime.now(timezone.utc).isoformat(),
                        }
                    })
                    await _send_cancelled_notification(job_data)
                elif reason == "timeout":
                    await _handle_job_timeout(job_data)
                else:
                    await _handle_worker_shutdown(ctx, job_data)
                raise
            except Exception as e:
                console.print(f"[red]Error in inner processing for job {job_id}: {e}[/red]")

                # Enhanced error handling
                metadata = job_data.get("metadata") or {}
                progress_history = metadata.get("progress_history") or []

                job_data["metadata"].update({
                    "status": "failed",
                    "end_time": datetime.now(timezone.utc).isoformat(),
                    "error_context": {
                        "message": _sanitize_text(str(e)),
                        "current_step": progress_history[-1].get("message", "Unknown step") if progress_history else "Unknown step",
                        "last_successful_step": _derive_last_successful_step(
                            progress_history,
                            progress_history[-1].get("message") if progress_history else None,
                        ),
                        "failure_time": datetime.now(timezone.utc).isoformat(),
                        "traceback": _sanitize_traceback(traceback.format_exc())
                    }
                })

                # Send failure notification using existing message queue system
                await _send_failure_notification(job_data, str(e))

                return {"success": False, "error": str(e), "metadata": job_data["metadata"]}

    except Exception as e:
        console.print(f"[red]Critical error processing job {job_id}: {e}[/red]")
        console.print_exception()

        # Enhanced error handling for critical errors
        metadata = job_data.get("metadata") or {}
        progress_history = metadata.get("progress_history") or []

        # An exception raised after a cancel was requested is a cancel, not a
        # failure: a cooperative checkpoint can trip over a library that the
        # abort broke on the way out. Only count it when the cancellation is
        # actually in the exception chain; an unrelated failure (OOM, disk
        # full) stays a failure.
        cancellation_in_chain = (
            isinstance(e, JobCancelledError)
            or isinstance(e.__cause__, JobCancelledError)
            or isinstance(e.__context__, JobCancelledError)
        )
        cancel_requested = cancellation_in_chain and await _is_job_cancel_requested(job_id)

        job_data["metadata"].update({
            "status": "cancelled" if cancel_requested else "failed",
            "end_time": datetime.now(timezone.utc).isoformat(),
            "error_context": {
                "message": _sanitize_text(f"Critical error: {str(e)}"),
                "current_step": "Cancelled" if cancel_requested else "Critical failure",
                "last_successful_step": _derive_last_successful_step(progress_history) or "None",
                "failure_time": datetime.now(timezone.utc).isoformat(),
                "traceback": _sanitize_traceback(traceback.format_exc())
            }
        })

        # Send failure notification for any unhandled exceptions
        try:
            if cancel_requested:
                await _send_cancelled_notification(job_data)
            else:
                await _send_failure_notification(job_data, f"Critical error: {str(e)}")
        except Exception as notification_error:
            console.print(f"[red]Failed to send failure notification: {notification_error}[/red]")

        return {"success": False, "error": str(e), "metadata": job_data["metadata"]}
    finally:
        if job_token is not None:
            reset_current_job_id(job_token)
        # Ownership cleanup moved to the after_job_end hook (arq_config.after_job_end)
        # which runs AFTER ARQ's finish_job has deleted arq:in-progress. Clearing
        # running_job here would happen BEFORE finish_job, recreating the very
        # teardown race that prompted moving to a hook in the first place.


async def _finish_published_dump(
    job_data: Dict[str, Any],
    repo_manager: RepoManager,
    device_props: Dict[str, Any],
    repo_url: str,
    repo_path: str,
    is_whitelisted: bool,
) -> Dict[str, Any]:
    """Post the channel notification and mark a published dump completed.

    Runs with no cooperative cancel checkpoints: the dump is already public.
    """
    # Step 16: Preparing channel notification (88%)
    await update_progress_with_metadata(job_data, " Preparing channel notification...", 88.0, check_cancel=False)

    # Step 17: Sending notification (92%)
    await update_progress_with_metadata(job_data, " Sending channel notification...", 92.0, check_cancel=False)

    await repo_manager.send_channel_notification(
        device_props,
        repo_url,
        str(job_data["dump_args"]["url"]),
        is_whitelisted,
        job_data.get("add_blacklist", False),
        settings.TELEGRAM_BOT_TOKEN,
    )

    # On successful completion
    repo_info = {"url": repo_url, "path": repo_path}
    job_data["metadata"]["repository"] = repo_info
    job_data["metadata"]["status"] = "completed"
    job_data["metadata"]["end_time"] = datetime.now(timezone.utc).isoformat()

    await update_progress_with_metadata(job_data, "Repository created successfully", 100.0, check_cancel=False)

    return {
        "success": True,
        "repository_url": repo_url,
        "device_info": device_props,
        "metadata": job_data["metadata"]
    }


async def _classify_job_cancellation(job_id: str, started_at: float) -> str:
    """Tell why the job task got a CancelledError.

    Args:
        job_id: The job.
        started_at: time.monotonic() at the start of the job.

    Returns:
        "user" if someone asked for the cancel (the cancel flag is set before
        the abort), "timeout" if the job ran into job_timeout, else "shutdown".
    """
    from dumpyarabot.arq_config import WorkerSettings, arq_pool

    try:
        if await arq_pool.is_job_cancel_requested(job_id):
            return "user"
    except Exception as e:
        console.print(f"[yellow]Could not read cancel flag for job {job_id}: {e}[/yellow]")

    elapsed = time.monotonic() - started_at
    if elapsed >= WorkerSettings.job_timeout - _TIMEOUT_DETECTION_SLACK_S:
        return "timeout"
    return "shutdown"


async def _handle_job_timeout(job_data: Dict[str, Any]) -> None:
    """Mark the job as timed out and render that terminal state."""
    from dumpyarabot.arq_config import WorkerSettings

    job_id = job_data["job_id"]
    reason = f"Job exceeded the {WorkerSettings.job_timeout}s time limit"
    console.print(f"[red]Job {job_id} timed out: {reason}[/red]")
    metadata = job_data.get("metadata") or {}
    progress_history = metadata.get("progress_history") or []
    last_step = progress_history[-1].get("message") if progress_history else None
    job_data["metadata"].update({
        "status": "failed",
        "end_time": datetime.now(timezone.utc).isoformat(),
        "error_context": {
            "message": reason,
            "current_step": last_step or "Unknown step",
            "last_successful_step": _derive_last_successful_step(progress_history, last_step),
            "failure_time": datetime.now(timezone.utc).isoformat(),
        },
    })
    await _send_failure_notification(job_data, reason, terminal_step="Timed out")


async def _handle_worker_shutdown(ctx: Dict[str, Any], job_data: Dict[str, Any]) -> None:
    """Handle a cancel from a worker shutdown.

    arq puts the job back in the queue, thus the retry takes over the status
    message. Post nothing, unless this was the last try: arq then fails the
    job without running it again, and the message would stay mid-dump.
    """
    from dumpyarabot.arq_config import WorkerSettings

    job_id = job_data["job_id"]
    job_try = ctx.get("job_try") or 1
    if job_try < WorkerSettings.max_tries:
        console.print(
            f"[yellow]Job {job_id} interrupted by worker shutdown (try {job_try}); "
            f"arq will run it again[/yellow]"
        )
        return

    reason = "Worker restarted during the dump and the job is out of retries. Please re-submit."
    console.print(f"[red]Job {job_id} interrupted on its last try ({job_try})[/red]")
    metadata = job_data.get("metadata") or {}
    progress_history = metadata.get("progress_history") or []
    last_step = progress_history[-1].get("message") if progress_history else None
    job_data["metadata"].update({
        "status": "failed",
        "end_time": datetime.now(timezone.utc).isoformat(),
        "error_context": {
            "message": reason,
            "current_step": last_step or "Unknown step",
            "last_successful_step": _derive_last_successful_step(progress_history, last_step),
            "failure_time": datetime.now(timezone.utc).isoformat(),
        },
    })
    await _send_failure_notification(job_data, reason, send_log=False)


class JobCancelledError(Exception):
    """Raised when a cooperative cancellation request is detected."""


async def _raise_if_job_cancel_requested(job_id: str) -> None:
    """Abort the current job if a cooperative cancellation was requested."""
    from dumpyarabot.arq_config import arq_pool

    if await arq_pool.is_job_cancel_requested(job_id):
        raise JobCancelledError(f"Job {job_id} was cancelled")


async def _is_job_cancel_requested(job_id: str) -> bool:
    """Tell whether a cancel was asked for, without raising.

    Args:
        job_id: The job.

    Returns:
        True if someone asked to cancel the job; False on "no" or if the flag
        could not be read.
    """
    from dumpyarabot.arq_config import arq_pool

    try:
        return await arq_pool.is_job_cancel_requested(job_id)
    except Exception as e:
        console.print(f"[yellow]Could not read cancel flag for job {job_id}: {e}[/yellow]")
        return False
