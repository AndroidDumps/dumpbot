"""Message formatting utilities for consistent Telegram messaging."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, Any, Optional, List, TYPE_CHECKING

from dumpyarabot.utils import escape_markdown

if TYPE_CHECKING:
    from dumpyarabot.aria2_manager import DownloadProgress
    from dumpyarabot.schemas import DumpArguments


async def get_arq_start_time(arq_job_id: str) -> Optional[str]:
    """
    Fetch ARQ job start time from ARQ metadata.

    Args:
        arq_job_id: ARQ job ID to fetch metadata for

    Returns:
        ISO format start time string or None if not available
    """
    try:
        from dumpyarabot.arq_config import arq_pool

        arq_status = await arq_pool.get_job_status(arq_job_id)
        if arq_status and arq_status.get("start_time"):
            return arq_status["start_time"]
    except Exception:
        # If ARQ is not available or job not found, return None
        pass

    return None


def generate_progress_bar(
    progress: Optional[Dict[str, Any]],
    width: int = 10,
    style: str = "unicode"
) -> str:
    """
    Generate a visual progress bar from progress data with enhanced styling options.

    Args:
        progress: Progress dictionary with percentage, current_step_number, total_steps
        width: Width of the progress bar in characters (default: 10)
        style: Style of progress bar - "unicode", "ascii", or "blocks" (default: "unicode")

    Returns:
        Formatted progress bar string with emoji, percentage, and step info

    Examples:
        >>> generate_progress_bar({"percentage": 45, "current_step_number": 4, "total_steps": 8})
        " *Progress:* [████▌     ] 45% (Step 4/8)"

        >>> generate_progress_bar({"percentage": 100}, style="ascii")
        " *Progress:* [==========] 100% (Step 0/10)"
    """
    if not progress:
        empty_bar = _create_empty_bar(width, style)
        return f" *Progress:* [{empty_bar}] 0% (Step 0/10)"

    # Extract and validate progress data
    percentage = max(0, min(100, progress.get("percentage", 0)))  # Clamp 0-100
    current_step = max(0, progress.get("current_step_number", 0))
    total_steps = max(1, progress.get("total_steps", 10))  # Avoid division by zero

    # Generate the visual progress bar
    bar = _create_progress_bar(percentage, width, style)

    return f" *Progress:* [{bar}] {percentage:.0f}% (Step {current_step}/{total_steps})"


def format_download_progress(progress: "DownloadProgress", bar_width: int = 10) -> str:
    """
    Format an aria2 download progress snapshot for Telegram display.

    Returns a multi-line string like:
        📥 *Downloading firmware...*
        [██████▌   ] 65% (1.2 GB / 1.8 GB)
        ⚡ 45.3 MB/s | ⏳ ETA: 14s | 🔗 16 connections
    """
    bar = _create_unicode_bar(progress.percentage, bar_width)
    size_done = progress.format_size(progress.completed_bytes)
    size_total = progress.format_size(progress.total_bytes) if progress.total_bytes > 0 else "?"

    lines = [f"[{bar}] {progress.percentage:.0f}% ({size_done} / {size_total})"]

    parts = []
    parts.append(f" {progress.speed_mbps:.1f} MB/s")
    parts.append(f" ETA: {progress.format_eta()}")
    if progress.connections > 0:
        parts.append(f" {progress.connections} conn")
    lines.append(" | ".join(parts))

    return "\n".join(lines)


def _create_progress_bar(percentage: float, width: int, style: str) -> str:
    """Create the visual progress bar based on percentage and style."""
    if style == "unicode":
        return _create_unicode_bar(percentage, width)
    elif style == "blocks":
        return _create_block_bar(percentage, width)
    else:  # ascii
        return _create_ascii_bar(percentage, width)


def _create_unicode_bar(percentage: float, width: int) -> str:
    """Create a Unicode progress bar with smooth sub-block precision."""
    # Unicode block characters for smooth progress (index 0 = empty)
    blocks = [" ", "▏", "▎", "▍", "▌", "▋", "▊", "▉", "█"]

    # Calculate progress
    progress_chars = (percentage / 100) * width
    full_blocks = int(progress_chars)
    remainder = progress_chars - full_blocks

    # Build the bar tracking character count separately
    bar = "█" * full_blocks
    chars_used = full_blocks

    # Add partial block if there's remainder and space
    if chars_used < width and remainder > 0:
        partial_index = min(8, int(remainder * 8))
        bar += blocks[partial_index]
        chars_used += 1

    # Fill remaining space
    bar += " " * (width - chars_used)

    return bar


def _create_block_bar(percentage: float, width: int) -> str:
    """Create a block-style progress bar using solid blocks."""
    filled_blocks = round((percentage / 100) * width)
    return "█" * filled_blocks + "░" * (width - filled_blocks)


def _create_ascii_bar(percentage: float, width: int) -> str:
    """Create an ASCII progress bar using = and - characters."""
    filled_blocks = round((percentage / 100) * width)
    return "=" * filled_blocks + "-" * (width - filled_blocks)


def _create_empty_bar(width: int, style: str) -> str:
    """Create an empty progress bar."""
    if style == "unicode":
        return " " * width
    elif style == "blocks":
        return "░" * width
    else:  # ascii
        return "-" * width


def calculate_elapsed_time(
    started_at_str: Optional[str],
    fallback_started_at: Optional[str] = None
) -> str:
    """
    Calculate elapsed time since a job started with fallback support.

    Args:
        started_at_str: Primary start time as ISO format string or None
        fallback_started_at: Fallback start time (e.g., from ARQ job metadata)

    Returns:
        Human-readable elapsed time string

    Examples:
        >>> calculate_elapsed_time("2024-01-01T12:00:00Z")
        "2h 5m"

        >>> calculate_elapsed_time("2024-01-01T12:00:00+00:00")
        "45m 20s"

        >>> calculate_elapsed_time(None, "2024-01-01T12:00:00Z")
        "2h 5m"

        >>> calculate_elapsed_time(None)
        "0s"
    """
    # Use fallback if primary is not available
    time_str = started_at_str or fallback_started_at
    if not time_str:
        return "0s"

    try:
        # Simple ISO format parsing - handles most common cases
        started_at = datetime.fromisoformat(time_str.replace('Z', '+00:00'))
        elapsed = datetime.now(timezone.utc) - started_at
        total_seconds = max(0, int(elapsed.total_seconds()))

        # Simple, consistent time formatting
        if total_seconds < 60:
            return f"{total_seconds}s"
        elif total_seconds < 3600:
            minutes = total_seconds // 60
            seconds = total_seconds % 60
            return f"{minutes}m {seconds}s"
        else:
            hours = total_seconds // 3600
            minutes = (total_seconds % 3600) // 60
            return f"{hours}h {minutes}m"
    except (ValueError, AttributeError):
        return "0s"


def format_url_display(url: str, max_length: int = 60) -> str:
    """
    Format URL for display, truncating if too long.

    Args:
        url: URL to format
        max_length: Maximum length before truncation

    Returns:
        Formatted URL string
    """
    url_str = str(url)
    if len(url_str) > max_length:
        return url_str[:max_length - 3] + "..."
    return url_str


def format_dump_options(dump_args: Dict[str, Any], add_blacklist: bool = False) -> List[str]:
    """
    Format dump options for display.

    Args:
        dump_args: Dump arguments dictionary
        add_blacklist: Whether to add blacklist option

    Returns:
        List of option strings
    """
    options = []

    if dump_args.get("use_alt_dumper"):
        options.append("Alt Dumper")
    if dump_args.get("force"):
        options.append("Force")
    if add_blacklist:
        options.append("Blacklist")
    if dump_args.get("use_privdump"):
        options.append("Private")

    return options


def format_queued_message(url: str, dump_args: DumpArguments, job_id: str) -> str:
    """Build the first status message of a queued dump job.

    Args:
        url: The firmware URL to show. A private dump does not show it.
        dump_args: The dump options.
        job_id: The job ID.

    Returns:
        The message text.
    """
    if dump_args.use_privdump:
        initial_text = " *Private Dump Job Queued*\n\n"
    else:
        initial_text = f" *Firmware Dump Queued*\n\n *URL:* `{url}`\n"

    initial_text += f"*Job ID:* `{job_id}`\n"

    options_list = []
    if dump_args.use_alt_dumper:
        options_list.append("Alt Dumper")
    if dump_args.force:
        options_list.append("Force")
    if dump_args.use_privdump:
        options_list.append("Private")
    if options_list:
        initial_text += f" *Options:* {', '.join(options_list)}\n"

    initial_text += f"\n{generate_progress_bar(None)}\n"
    initial_text += " Queued for processing...\n\n"
    initial_text += "*Elapsed:* 0s\n"
    initial_text += " *Worker:* Waiting for assignment...\n"
    return initial_text


async def format_comprehensive_progress_message(
    job_data: Dict[str, Any],
    current_step: str,
    progress: Optional[Dict[str, Any]] = None,
    metadata: Optional[Dict[str, Any]] = None
) -> str:
    """
    Format a comprehensive progress message with all status information.

    Args:
        job_data: Complete job data dictionary
        current_step: Current step description
        progress: Progress information
        metadata: Optional metadata dictionary with device info, repository, etc.

    Returns:
        Formatted progress message
    """
    # Generate progress bar
    progress_bar = generate_progress_bar(progress)

    # Calculate elapsed time with metadata fallback
    start_time = None
    if metadata and metadata.get("start_time"):
        start_time = metadata["start_time"]
    elif job_data.get("started_at"):
        start_time = job_data["started_at"]
    else:
        # Fallback to ARQ job start time
        arq_job_id = job_data.get("arq_job_id")
        if arq_job_id:
            start_time = await get_arq_start_time(arq_job_id)

    elapsed = calculate_elapsed_time(start_time)

    # Determine status. A cancellation, a timeout or a failure is terminal, so
    # it outranks the percentage check below (it can land on a 100% step).
    if progress and progress.get("current_step") == "Cancelled":
        status_text = "Firmware Dump Cancelled"
    elif progress and progress.get("current_step") == "Timed out":
        status_text = "Firmware Dump Timed Out"
    elif progress and progress.get("current_step") == "Failed":
        status_text = "Firmware Dump Failed"
    elif progress and progress.get("percentage", 0) >= 100:
        status_text = "Firmware Dump Completed"
    else:
        status_text = "Firmware Dump in Progress"

    # Format basic info
    job_id_display = job_data["job_id"]
    worker_id_display = job_data.get("worker_id") or "arq_worker"

    # Build message
    message = f" *{status_text}*\n\n"
    if job_data["dump_args"].get("use_privdump"):
        message += " *URL:* `[hidden for private dump]`\n"
    else:
        url_display = format_url_display(job_data["dump_args"]["url"])
        message += f" *URL:* `{url_display}`\n"
    message += f"*Job ID:* `{job_id_display}`\n"

    # Format options
    options = format_dump_options(
        job_data["dump_args"],
        job_data.get("add_blacklist", False)
    )

    if options:
        message += f" *Options:* {', '.join(options)}\n"

    message += f"\n{progress_bar}\n"
    message += f"{current_step}\n\n"
    message += f"⏱ *Elapsed:* {elapsed}\n"
    message += f" *Worker:* `{worker_id_display}`\n"

    # Add device information when available
    if metadata and metadata.get("device_info"):
        device_info = metadata["device_info"]
        # Device fields render as plain text (no surrounding backticks), so they
        # must be escaped or an underscore in a codename breaks the edit.
        brand = escape_markdown(device_info.get("brand", "Unknown"))
        codename = escape_markdown(device_info.get("codename", "Unknown"))
        message += f"\n *Device:* {brand} {codename}"
        if android_version := device_info.get("android_version"):
            message += f" (Android {escape_markdown(str(android_version))})"
        message += "\n"

    if metadata and metadata.get("repository"):
        repo = metadata["repository"]
        # Bare URL (not backticked), so escape it — branch paths contain
        # underscores (e.g. .../tree/lagos_g-user-...) that would otherwise
        # open an italic entity Telegram can't close.
        message += f"\n *Repository:* {escape_markdown(repo['url'])}\n"

        # Add device fingerprint for completed dumps
        if (
            progress
            and progress.get("percentage", 0) >= 100
            and metadata.get("device_info")
        ):
            device = metadata["device_info"]
            if device.get("fingerprint"):
                fingerprint = device["fingerprint"]
                if len(fingerprint) > 50:
                    fingerprint = fingerprint[:47] + "..."
                message += f" *Fingerprint:* `{fingerprint}`\n"

    # Full traceback still only goes to the attached log file, but the reason
    # (e.g. "Download timed out after 3600s") is short enough to show inline.
    if progress and progress.get("error_message") and metadata and metadata.get("error_context"):
        error_ctx = metadata["error_context"]
        message += f"\n *Failed at:* {escape_markdown(error_ctx.get('current_step', 'Unknown step'))}\n"
        if error_ctx.get("last_successful_step"):
            message += f" *Last successful:* {escape_markdown(error_ctx['last_successful_step'])}\n"
        if reason := error_ctx.get("message"):
            if len(reason) > 300:
                reason = reason[:297] + "..."
            message += f" *Reason:* {escape_markdown(reason)}\n"

    return message


def format_build_summary_info(
    job_name: str,
    build_number: int,
    result: Optional[str],
    timestamp_str: Optional[str] = None
) -> str:
    """
    Format build summary information for display.

    Args:
        job_name: Job name
        build_number: Build number
        result: Build result (SUCCESS, FAILURE, etc.)
        timestamp_str: Build timestamp string

    Returns:
        Formatted build summary
    """

    # Build summary parts
    escaped_job_name = escape_markdown(job_name)
    escaped_build_number = str(build_number)

    summary_parts = [
        f"*Job:* `{escaped_job_name}`",
        f"*Build:* `#{escaped_build_number}`",
        f"*Result:* {result or 'Unknown'}"
    ]

    if timestamp_str:
        summary_parts.append(f"*Date:* {timestamp_str}")

    return "\n".join(summary_parts)


def format_device_properties_message(device_props: Dict[str, Any]) -> str:
    """
    Format device properties for display.

    Args:
        device_props: Device properties dictionary

    Returns:
        Formatted device properties message
    """
    # Values are rendered inside `code spans` below, where Telegram treats every
    # character literally. Escaping here would leak a visible backslash into
    # channel posts (e.g. `lagos\_g`), so pass the raw values through.
    brand = device_props.get("brand", "Unknown")
    codename = device_props.get("codename", "Unknown")
    release = device_props.get("release", "Unknown")
    fingerprint = device_props.get("fingerprint", "Unknown")
    platform = device_props.get("platform", "Unknown")

    return f"""*Brand*: `{brand}`
*Device*: `{codename}`
*Version*: `{release}`
*Fingerprint*: `{fingerprint}`
*Platform*: `{platform}`"""


def format_channel_notification_message(
    device_props: Dict[str, Any],
    repo_url: str,
    origin_url: Optional[str] = None,
    origin_via: Optional[str] = None,
) -> str:
    """
    Format a channel notification message.

    Args:
        device_props: Device properties
        repo_url: Repository URL
        origin_url: Optional link to where the firmware came from
        origin_via: Optional Telegram @handle to credit for the origin link

    Returns:
        Formatted notification message
    """
    device_info = format_device_properties_message(device_props)

    links = f"[[repo]({repo_url})]"
    if origin_url:
        # The handle sits outside any entity, so its _ must be escaped for
        # legacy Markdown; Telegram still turns it into a mention.
        via = f" via {escape_markdown(origin_via)}" if origin_via else ""
        links += f" [[origin]({origin_url}){via}]"

    return f"""{device_info}
{links}"""


def format_error_message(
    error_type: str,
    error_details: str,
    job_id: Optional[str] = None,
    context: Optional[Dict[str, Any]] = None
) -> str:
    """
    Format an error message with consistent styling.

    Args:
        error_type: Type of error (e.g., "Network Error", "Extraction Failed")
        error_details: Detailed error message
        job_id: Optional job ID for tracking
        context: Optional context information

    Returns:
        Formatted error message
    """
    message = f" *{error_type}*\n\n"

    if job_id:
        message += f"*Job ID:* `{job_id}`\n\n"

    message += f"*Details:* {error_details}\n"

    if context:
        for key, value in context.items():
            if key not in ["job_id"]:  # Avoid duplicating job_id
                formatted_key = key.replace("_", " ").title()
                message += f"*{formatted_key}:* `{value}`\n"

    return message


def format_success_message(
    title: str,
    details: Optional[str] = None,
    links: Optional[Dict[str, str]] = None
) -> str:
    """
    Format a success message with consistent styling.

    Args:
        title: Success message title
        details: Optional additional details
        links: Optional dictionary of link names to URLs

    Returns:
        Formatted success message
    """
    message = f" *{title}*\n\n"

    if details:
        message += f"{details}\n\n"

    if links:
        for link_name, url in links.items():
            message += f" [{link_name}]({url})\n"

    return message


def format_status_update_message(
    status: str,
    job_id: str,
    details: Optional[str] = None,
    progress_percent: Optional[float] = None
) -> str:
    """
    Format a status update message.

    Args:
        status: Current status
        job_id: Job identifier
        details: Optional status details
        progress_percent: Optional progress percentage

    Returns:
        Formatted status message
    """
    message = f" *Status: {status.title()}*\n\n"
    message += f"*Job ID:* `{job_id}`\n"

    if progress_percent is not None:
        progress_data = {"percentage": progress_percent, "current_step_number": 0, "total_steps": 10}
        progress_bar = generate_progress_bar(progress_data)
        message += f"{progress_bar}\n"

    if details:
        message += f"\n{details}\n"

    return message


async def format_enhanced_job_status(job: "DumpJob") -> str:
    """Format detailed job status using ARQ metadata."""
    metadata = job.metadata.model_dump() if job.metadata else {}

    text = f" *Job Details: {escape_markdown(job.job_id)}*\n\n"
    text += f" *Status:* {job.status.value.title()}\n"

    # Device info if available
    if metadata.get("device_info"):
        device = metadata["device_info"]
        text += f" *Device:* {device.get('brand', 'Unknown')} {device.get('codename', 'Unknown')}\n"
        if device.get('android_version'):
            text += f" *Android:* {device['android_version']}\n"

    # Repository if completed
    if metadata.get("repository"):
        repo = metadata["repository"]
        text += f" *Repository:* {escape_markdown(repo['url'])}\n"

    # Progress info
    if job.progress:
        text += f" *Progress:* {job.progress.percentage:.1f}%\n"
        text += f" *Current Step:* {job.progress.current_step}\n"

    # Error details
    if metadata.get("error_context"):
        error = metadata["error_context"]
        text += f" *Error:* {escape_markdown(error.get('message', 'Unknown error'))}\n"
        text += f" *Failed at:* {error.get('current_step', 'Unknown step')}\n"

    # Timing
    if job.started_at:
        text += f" *Started:* {job.started_at.strftime('%Y-%m-%d %H:%M:%S UTC')}\n"
    if job.completed_at:
        text += f" *Completed:* {job.completed_at.strftime('%Y-%m-%d %H:%M:%S UTC')}\n"

    return text


async def format_jobs_overview(active_jobs: List["DumpJob"], recent_jobs: List["DumpJob"], dlq_count: int = 0) -> str:
    """Format active and recent jobs overview."""
    text = " *Job Status Overview*\n\n"

    if dlq_count > 0:
        text += f" *Dead letter queue:* {dlq_count} failed message(s)\n\n"

    # Active jobs section
    if active_jobs:
        text += f" *Active Jobs ({len(active_jobs)}):*\n"
        for job in active_jobs[:5]:  # Limit display
            metadata = job.metadata.model_dump() if job.metadata else {}
            url = metadata.get("telegram_context", {}).get("url", "Unknown URL")

            status = job.progress.current_step if job.progress else "Initializing"
            percentage = job.progress.percentage if job.progress else 0

            # Truncate URL for display
            short_url = url[:50] + "..." if len(url) > 50 else url
            text += f"• `{job.job_id}` - {escape_markdown(short_url)}\n"
            text += f"  └─ {status} ({percentage:.1f}%)\n"
        text += "\n"
    else:
        text += " *Active Jobs:* None\n\n"

    # Recent jobs section
    if recent_jobs:
        text += f" *Recent Jobs ({len(recent_jobs)}):*\n"
        for job in recent_jobs:
            metadata = job.metadata.model_dump() if job.metadata else {}

            device_name = "Unknown Device"
            if metadata.get("device_info"):
                device = metadata["device_info"]
                device_name = f"{device.get('brand', '')} {device.get('codename', '')}".strip() or "Unknown Device"

            status_emoji = {
                "completed": "",
                "failed": "",
                "cancelled": ""
            }.get(job.status.value, "")

            # Calculate time ago
            end_time = job.completed_at or job.started_at
            time_ago = format_time_ago(end_time) if end_time else "Unknown"

            text += f"• {status_emoji} `{job.job_id}` - {escape_markdown(device_name)} ({time_ago})\n"

    return text


def format_time_ago(timestamp) -> str:
    """Format a timestamp as time ago."""
    if not timestamp:
        return "Unknown"

    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)

    # Handle naive datetimes by assuming UTC
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)

    diff = now - timestamp

    seconds = int(diff.total_seconds())
    if seconds < 60:
        return f"{seconds}s ago"
    elif seconds < 3600:
        return f"{seconds // 60}m ago"
    elif seconds < 86400:
        return f"{seconds // 3600}h ago"
    else:
        return f"{seconds // 86400}d ago"
