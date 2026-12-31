import asyncio
import secrets
from typing import Optional

from rich.console import Console
from telegram import Chat, Message, Update
from telegram.error import BadRequest, NetworkError
from telegram.ext import ContextTypes

from dumpyarabot import schemas, utils, url_utils
from dumpyarabot.utils import escape_markdown
from dumpyarabot.config import settings
from dumpyarabot.auth import VERIFICATION_FAILED_MESSAGE, check_admin_permissions
from dumpyarabot.message_queue import message_queue
from dumpyarabot.message_formatting import format_queued_message
from dumpyarabot.schemas import JobCancelResult

console = Console()

# How many times to try to send the first status message before the bot gives
# up and queues the job without it.
INITIAL_MESSAGE_SEND_ATTEMPTS = 3
# How long to wait between two tries (seconds).
INITIAL_MESSAGE_RETRY_DELAY = 2.0


async def _send_initial_message_with_retry(
    chat_id: int,
    text: str,
    reply_to_message_id: int | None,
) -> Message | None:
    """Send the first status message and retry after a network error.

    The bot reaches Telegram through a proxy. The proxy can be slow. A slow
    proxy makes the send time out. This function tries the send again a few
    times.

    Returns the Telegram message when the send works. Returns None when every
    try fails with a network error. The caller must then queue the job without
    the message. A different error goes up to the caller.
    """
    last_error: NetworkError | None = None
    for attempt in range(1, INITIAL_MESSAGE_SEND_ATTEMPTS + 1):
        try:
            return await message_queue.send_immediate_message(
                chat_id=chat_id,
                text=text,
                reply_to_message_id=reply_to_message_id,
            )
        except BadRequest:
            # BadRequest is a NetworkError subclass, but it is not transient.
            # A bad request (for example a Markdown error) fails every time.
            # Do not retry it. Let it go up to the caller.
            raise
        except NetworkError as e:
            last_error = e
            console.print(
                f"[yellow]Initial message send timed out "
                f"(attempt {attempt}/{INITIAL_MESSAGE_SEND_ATTEMPTS}): {e}[/yellow]"
            )
            if attempt < INITIAL_MESSAGE_SEND_ATTEMPTS:
                await asyncio.sleep(INITIAL_MESSAGE_RETRY_DELAY)

    console.print(
        f"[red]Initial message send failed after "
        f"{INITIAL_MESSAGE_SEND_ATTEMPTS} attempts: {last_error}[/red]"
    )
    return None


async def _queue_dump(dump_args: schemas.DumpArguments, chat_id: int, user_id: int) -> str:
    """Send the first status message and queue the dump job.

    Args:
        dump_args: The dump options. The status message replies to
            ``dump_args.initial_message_id``, if set.
        chat_id: The chat that gets the status message.
        user_id: The Telegram user who asked for the dump.

    Returns:
        The ID of the queued job.
    """
    job = schemas.DumpJob(job_id=secrets.token_hex(8), dump_args=dump_args)
    url = str(dump_args.url)

    console.print(f"[blue]Queueing dump job {job.job_id}...[/blue]")

    # Send the first status message directly to get the real Telegram
    # message ID. Retry after a network error. A slow proxy can make this
    # send time out even when the message arrives.
    initial_text = format_queued_message(url, dump_args, job.job_id)
    initial_message = await _send_initial_message_with_retry(
        chat_id=chat_id,
        text=initial_text,
        reply_to_message_id=dump_args.initial_message_id,
    )

    # Keep the message ID when the send works. When every try fails, queue
    # the job anyway. Do not lose the dump. The worker makes the status
    # message when it starts the job. Keep the chat ID so the worker knows
    # where to send that message.
    initial_message_id = initial_message.message_id if initial_message else None
    if initial_message is None:
        console.print(
            f"[yellow]Queueing dump job {job.job_id} without a status message. "
            f"The worker will create one.[/yellow]"
        )
    job.initial_message_id = initial_message_id
    job.initial_chat_id = chat_id

    enhanced_job_data = job.model_dump()
    # Store initial text so the worker can re-edit it during Telegram context verification
    enhanced_job_data["_queued_text"] = initial_text
    enhanced_job_data["metadata"] = {
        "telegram_context": {
            "chat_id": chat_id,
            "message_id": initial_message_id,
            "user_id": user_id,
            "url": url,
        }
    }
    return await message_queue.queue_dump_job_with_metadata(enhanced_job_data)


async def dump(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handler for the /dump command."""
    chat: Optional[Chat] = update.effective_chat
    message: Optional[Message] = update.effective_message

    if not chat or not message:
        console.print("[red]Chat or message object is None[/red]")
        return

    # Ensure it can only be used in the correct group
    if chat.id not in settings.ALLOWED_CHATS:
        # Do nothing
        return

    # Ensure that we had some arguments passed
    if not context.args:
        console.print("[yellow]No arguments provided for dump command[/yellow]")
        usage = "Usage: `/dump [URL] [a|f|p]`\nURL: required, a: alt dumper, f: force, p: use privdump"
        await message_queue.send_reply(
            chat_id=chat.id,
            text=usage,
            reply_to_message_id=message.message_id,
            context={"command": "dump", "error": "missing_args"}
        )
        return

    url = context.args[0]
    options = "".join("".join(context.args[1:]).split())

    use_alt_dumper = "a" in options
    force = "f" in options
    use_privdump = "p" in options

    console.print("[green]Dump request:[/green]")
    console.print(f"  URL: {url}")
    console.print(f"  Alt dumper: {use_alt_dumper}")
    console.print(f"  Force: {force}")
    console.print(f"  Privdump: {use_privdump}")

    # Delete the user's message immediately if privdump is used
    if use_privdump:
        console.print(
            f"[blue]Privdump requested - deleting message {message.message_id}[/blue]"
        )
        try:
            await context.bot.delete_message(
                chat_id=chat.id, message_id=message.message_id
            )
            console.print(
                "[green]Successfully deleted original message for privdump[/green]"
            )
        except Exception as e:
            console.print(f"[red]Failed to delete message for privdump: {e}[/red]")

    # Try to validate args and queue dump job
    try:
        # Validate URL using new utility
        is_valid, normalized_url, error_msg = await url_utils.validate_and_normalize_url(url)
        if not is_valid:
            raise ValueError(error_msg)

        dump_args = schemas.DumpArguments(
            url=normalized_url,
            use_alt_dumper=use_alt_dumper,
            force=force,
            use_privdump=use_privdump,
            initial_message_id=None if use_privdump else message.message_id,
            initial_chat_id=chat.id
        )

        # The same firmware already waits or runs: do not dump it twice.
        from dumpyarabot.arq_config import arq_pool
        existing_job_id = await arq_pool.find_active_job_for_url(str(dump_args.url))
        if existing_job_id:
            await message_queue.send_reply(
                chat_id=chat.id,
                text=(
                    f" *Already in progress*\n\nThis URL is already queued or being dumped "
                    f"as job `{escape_markdown(existing_job_id)}`."
                ),
                reply_to_message_id=None if use_privdump else message.message_id,
                context={"command": "dump", "error": "duplicate", "job_id": existing_job_id}
            )
            return

        job_id = await _queue_dump(
            dump_args, chat.id, message.from_user.id if message.from_user else 0
        )

        console.print(f"[green]Dump job {job_id} queued with enhanced metadata[/green]")

    except ValueError as e:
        console.print(f"[red]Invalid URL provided: {url} - {e}[/red]")
        response_text = f" *Invalid URL:* {url}\n\nPlease provide a valid firmware download URL."

        # Send error message as reply
        await message_queue.send_reply(
            chat_id=chat.id,
            text=response_text,
            reply_to_message_id=None if use_privdump else message.message_id,
            context={"command": "dump", "url": url, "error": "validation_error"}
        )

    except Exception as e:
        console.print(f"[red]Unexpected error occurred: {e}[/red]")
        console.print_exception()
        escaped_error = escape_markdown(str(e))
        response_text = f" *Error occurred:* {escaped_error}\n\nPlease try again or contact an administrator."

        # Send error message as reply
        await message_queue.send_reply(
            chat_id=chat.id,
            text=response_text,
            reply_to_message_id=None if use_privdump else message.message_id,
            context={"command": "dump", "url": url, "error": "unexpected_error"}
        )


async def retry_dump(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler for the /retry command: queue a failed or cancelled dump again.

    The new job keeps the URL and the options of the old one.
    """
    chat: Optional[Chat] = update.effective_chat
    message: Optional[Message] = update.effective_message

    if not chat or not message:
        console.print("[red]Chat or message object is None[/red]")
        return

    # Ensure it can only be used in the correct group
    if chat.id not in settings.ALLOWED_CHATS:
        return

    if context.args:
        user_id = message.from_user.id if message.from_user else 0
        text = await _retry_job(context.args[0], chat.id, message.message_id, user_id)
    else:
        text = " *Usage:* `/retry <job_id>`"

    if text:
        await message_queue.send_reply(
            chat_id=chat.id,
            text=text,
            reply_to_message_id=message.message_id,
            context={"command": "retry"},
        )


async def _retry_job(job_id: str, chat_id: int, message_id: int, user_id: int) -> Optional[str]:
    """Queue the dump of a finished job again.

    Args:
        job_id: The job that failed or was cancelled.
        chat_id: The chat of the /retry command.
        message_id: The message of the /retry command.
        user_id: The user who sent it.

    Returns:
        The reason why nothing was queued, or None when the dump is queued.
    """
    from dumpyarabot.arq_config import arq_pool

    shown_id = escape_markdown(job_id)
    old_job = await arq_pool.get_job_status(job_id)
    if not old_job or not old_job["job_data"]:
        return (
            f" *Job not found:* `{shown_id}`\n\n"
            "Finished jobs are kept for 3 days, or until a full restart. Use /dump with the URL instead."
        )
    if old_job["status"] not in ("failed", "cancelled"):
        return (
            f" *Cannot retry* `{shown_id}`\n\nIts status is {escape_markdown(old_job['status'])}. "
            "Only a failed or cancelled job can be retried."
        )

    result = old_job["result"]
    if isinstance(result, dict) and result.get("error_type") == "branch_already_exists":
        return (
            f" *Already dumped*\n\n{escape_markdown(result['repository_url'])}\n\n"
            "Use /dump with the `f` option to dump it again."
        )

    try:
        old_args = schemas.DumpArguments(**old_job["job_data"]["dump_args"])
        active_job_id = await arq_pool.find_active_job_for_url(str(old_args.url))
        if active_job_id:
            return f" *Already in progress* as job `{escape_markdown(active_job_id)}`"

        # A moderated request becomes a direct dump of this chat: its status
        # message replies to /retry, not to the original request.
        dump_args = old_args.model_copy(
            update={"initial_message_id": message_id, "initial_chat_id": chat_id}
        )
        new_job_id = await _queue_dump(dump_args, chat_id, user_id)
    except Exception as e:
        console.print(f"[red]Could not retry job {job_id}: {e}[/red]")
        console.print_exception()
        return f" *Could not retry* `{shown_id}`\n\n{escape_markdown(str(e))}"

    console.print(f"[green]Job {job_id} queued again as {new_job_id}[/green]")
    return None


async def cancel_dump(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler for the /cancel command."""
    chat: Optional[Chat] = update.effective_chat
    message: Optional[Message] = update.effective_message
    user = update.effective_user

    if not chat or not message or not user:
        console.print("[red]Chat, message or user object is None[/red]")
        return

    # Ensure it can only be used in the correct group
    if chat.id not in settings.ALLOWED_CHATS:
        # Do nothing
        return

    # Check if the user is an admin
    permission = await check_admin_permissions(update, context, require_admin=True)
    if not permission.allowed:
        if permission.verification_failed:
            console.print(
                f"[red]Cancel command: could not verify admin for user {user.id}: {permission.error}[/red]"
            )
            deny_text = VERIFICATION_FAILED_MESSAGE
            error_kind = "verification_failed"
        else:
            console.print(
                f"[yellow]Non-admin user {user.id} tried to use cancel command: {permission.error}[/yellow]"
            )
            deny_text = "You don't have permission to use this command"
            error_kind = "permission_denied"
        await message_queue.send_error(
            chat_id=chat.id,
            text=deny_text,
            context={"command": "cancel", "user_id": user.id, "error": error_kind}
        )
        return

    # Ensure that we had some arguments passed
    if not context.args:
        console.print("[yellow]No job_id provided for cancel command[/yellow]")
        usage = (
            "Usage: `/cancel [job_id] [p]`\njob\\_id: required, p: cancel privdump job"
        )
        await message_queue.send_reply(
            chat_id=chat.id,
            text=usage,
            reply_to_message_id=message.message_id,
            context={"command": "cancel", "error": "missing_args"}
        )
        return

    job_id = context.args[0]
    use_privdump = "p" in context.args[1:] if len(context.args) > 1 else False

    console.print("[blue]Cancel request:[/blue]")
    console.print(f"  Job ID: {job_id}")
    console.print(f"  Privdump: {use_privdump}")
    console.print(f"  Requested by: {user.username} (ID: {user.id})")

    requested_by = f"@{user.username}" if user.username else user.full_name

    try:
        result = await message_queue.cancel_job(job_id, requested_by=requested_by)
        eid = escape_markdown(job_id)
        if result == JobCancelResult.CANCELLED:
            response_message = f" *Job cancelled*\n\n`{eid}`\n\nCleanly aborted."
            console.print(f"[green]Successfully cancelled job {job_id}[/green]")
        elif result == JobCancelResult.FORCE_KILLED:
            response_message = (
                f" *Job force-killed*\n\n`{eid}`\n\n"
                f"Job did not respond to soft abort within 30s. "
                f"Terminated the job's tracked subprocesses and cleared its running state."
            )
            console.print(f"[yellow]Force-killed job {job_id}[/yellow]")
        elif result == JobCancelResult.CANCELLING:
            response_message = (
                f" *Cancellation requested*\n\n`{eid}`\n\n"
                f"The abort was sent and the job is stopping; its status message "
                f"will show the result. It is force-killed if it has not stopped within 30s."
            )
            console.print(f"[yellow]Cooperative cancellation pending for job {job_id}[/yellow]")
        elif result == JobCancelResult.TIMED_OUT:
            response_message = (
                f" *Cancel timed out*\n\n`{eid}`\n\n"
                f"The worker did not respond within 30s and no worker PID was found. "
                f"The job will be killed when it hits its 2h timeout."
            )
            console.print(f"[yellow]Cancellation timed out for job {job_id}[/yellow]")
        elif result == JobCancelResult.NOT_FOUND:
            response_message = f" *Job not found*\n\n`{eid}`\n\nMay have already completed."
        else:
            response_message = f" *Could not cancel*\n\n`{eid}`\n\nJob exists but could not be stopped."
    except Exception as e:
        console.print(f"[red]Error processing cancel request: {e}[/red]")
        console.print_exception()
        escaped_job_id = escape_markdown(job_id)
        escaped_error = escape_markdown(str(e))
        response_message = f" *Error cancelling job*\n\n*Job ID:* `{escaped_job_id}`\n\nError: {escaped_error}"

    await message_queue.send_reply(
        chat_id=chat.id,
        text=response_message,
        reply_to_message_id=message.message_id,
        context={"command": "cancel", "job_id": job_id}
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Enhanced status command with ARQ metadata."""
    chat: Optional[Chat] = update.effective_chat
    message: Optional[Message] = update.effective_message
    user = update.effective_user

    if not chat or not message or not user:
        console.print("[red]Chat, message or user object is None[/red]")
        return

    # Ensure it can only be used in the correct group
    if chat.id not in settings.ALLOWED_CHATS:
        return

    try:
        if context.args and context.args[0]:
            # Specific job details
            job_id = context.args[0]
            job = await message_queue.get_job_status(job_id)

            if job:
                from dumpyarabot.message_formatting import format_enhanced_job_status
                status_text = await format_enhanced_job_status(job)
            else:
                status_text = f" *Job not found:* `{escape_markdown(job_id)}`"
        else:
            # Active and recent jobs overview
            active_jobs = await message_queue.get_active_jobs_with_metadata()
            recent_jobs = await message_queue.get_recent_jobs_with_metadata(limit=8)
            queue_stats = await message_queue.get_queue_stats()
            dlq_count = queue_stats.get("dead_letter", 0)

            from dumpyarabot.message_formatting import format_jobs_overview
            status_text = await format_jobs_overview(active_jobs, recent_jobs, dlq_count=dlq_count)

    except Exception as e:
        console.print(f"[red]Error getting status: {e}[/red]")
        status_text = f" *Error:* {escape_markdown(str(e))}"

    await message_queue.send_reply(
        chat_id=chat.id,
        text=status_text,
        reply_to_message_id=message.message_id,
        context={"command": "status"}
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler for the /help command."""
    chat: Optional[Chat] = update.effective_chat
    message: Optional[Message] = update.effective_message
    user = update.effective_user

    if not chat or not message or not user:
        return

    # Ensure it can only be used in the correct group
    if chat.id not in settings.ALLOWED_CHATS:
        # Do nothing
        return

    # Check if user is admin to show admin commands
    # For the help listing we only need a best-effort admin flag; a transient
    # verification failure just hides the admin commands, which is harmless.
    is_admin = (await check_admin_permissions(update, context, require_admin=True)).allowed

    help_text = " *DumpyaraBot Command Help*\n\n"

    # User commands
    help_text += "* User Commands:*\n"
    from dumpyarabot.config import USER_COMMANDS
    for cmd, desc in USER_COMMANDS:
        escaped_desc = escape_markdown(desc)
        help_text += f"/{cmd} - {escaped_desc}\n"

    # Internal commands
    help_text += "\n* Internal Commands:*\n"
    from dumpyarabot.config import INTERNAL_COMMANDS
    for cmd, desc in INTERNAL_COMMANDS:
        escaped_desc = escape_markdown(desc)
        help_text += f"/{cmd} - {escaped_desc}\n"

    # Admin commands (only show to admins)
    if is_admin:
        help_text += "\n* Admin Commands:*\n"
        from dumpyarabot.config import ADMIN_COMMANDS
        for cmd, desc in ADMIN_COMMANDS:
            escaped_desc = escape_markdown(desc)
            help_text += f"/{cmd} - {escaped_desc}\n"

    help_text += "\n*Usage Examples:*\n"
    help_text += "• `/dump https://example.com/firmware.zip` - Basic dump\n"
    help_text += "• `/dump https://example.com/firmware.zip af` - Alt dumper + force\n"
    help_text += "• `/dump https://example.com/firmware.zip p` - Private dump\n"
    help_text += "• `/retry <job_id>` - Dump a failed or cancelled job again\n"
    help_text += "\n*Option Flags:*\n"
    help_text += "• `a` - Use alternative dumper for rare firmware types unsupported by primary dumper\n"
    help_text += "• `f` - Force re-dump (skip existing dump/branch check)\n"
    help_text += "• `p` - Use private dump (Deletes message, processes in background, Firmware URL = Not visible, Finished dump in the dumps repo = Visible.)\n"

    await message_queue.send_reply(
        chat_id=chat.id,
        text=help_text,
        reply_to_message_id=message.message_id,
        context={"command": "help", "is_admin": is_admin}
    )


async def restart(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler for the /restart command with confirmation dialog."""
    chat: Optional[Chat] = update.effective_chat
    message: Optional[Message] = update.effective_message
    user = update.effective_user

    if not chat or not message or not user:
        return

    # Ensure it can only be used in the correct group
    if chat.id not in settings.ALLOWED_CHATS:
        # Do nothing
        return

    # Check if the user is a Telegram admin in this chat
    permission = await check_admin_permissions(update, context, require_admin=True)
    if not permission.allowed:
        console.print(f"[red]Restart admin check failed: {permission.error}[/red]")
        if permission.verification_failed:
            text = f" {VERIFICATION_FAILED_MESSAGE}"
            error_kind = "verification_failed"
        else:
            text = " You don't have permission to restart the bot. Only chat administrators can use this command."
            error_kind = "permission_denied"
        await message_queue.send_error(
            chat_id=chat.id,
            text=text,
            context={"command": "restart", "user_id": user.id, "error": error_kind}
        )
        return

    # Create confirmation keyboard
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from dumpyarabot.config import CALLBACK_RESTART_CONFIRM, CALLBACK_RESTART_CANCEL

    keyboard = [
        [
            InlineKeyboardButton(
                " Yes, Restart Bot",
                callback_data=f"{CALLBACK_RESTART_CONFIRM}{user.id}"
            ),
            InlineKeyboardButton(
                " Cancel",
                callback_data=f"{CALLBACK_RESTART_CANCEL}{user.id}"
            ),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    confirmation_text = (
        " *Bot Restart Confirmation*\n\n"
        f" *Requested by:* {user.mention_markdown()}\n"
        f" *Action:* Restart dumpyarabot\n\n"
        " This will:\n"
        "• Stop all current operations\n"
        "• Reload configuration and code\n"
        "• Clear in-memory state\n"
        "• Restart with latest changes\n\n"
        "*This confirmation will expire in 30 seconds*"
    )

    # Convert keyboard to dict for queue serialization
    keyboard_dict = {
        "inline_keyboard": [[
            {"text": " Yes, Restart Bot", "callback_data": f"{CALLBACK_RESTART_CONFIRM}{user.id}"},
            {"text": " Cancel", "callback_data": f"{CALLBACK_RESTART_CANCEL}{user.id}"}
        ]]
    }

    # Create a custom queued message for restart confirmation
    from dumpyarabot.message_queue import QueuedMessage, MessageType, MessagePriority
    restart_message = QueuedMessage(
        type=MessageType.NOTIFICATION,
        priority=MessagePriority.URGENT,
        chat_id=chat.id,
        text=confirmation_text,
        parse_mode=settings.DEFAULT_PARSE_MODE,
        reply_to_message_id=message.message_id,
        keyboard=keyboard_dict,
        context={"command": "restart", "user_id": user.id, "confirmation": True}
    )
    await message_queue.publish(restart_message)


async def clear_queue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler for the /clearqueue command — flushes all pending (not yet started) jobs."""
    chat = update.effective_chat
    message = update.effective_message
    user = update.effective_user

    if not chat or not message or not user:
        return

    if chat.id not in settings.ALLOWED_CHATS:
        return

    permission = await check_admin_permissions(update, context, require_admin=True)
    if not permission.allowed:
        if permission.verification_failed:
            console.print(f"[red]Clearqueue admin check failed: {permission.error}[/red]")
            text = VERIFICATION_FAILED_MESSAGE
            error_kind = "verification_failed"
        else:
            text = "You don't have permission to use this command"
            error_kind = "permission_denied"
        await message_queue.send_error(
            chat_id=chat.id,
            text=text,
            context={"command": "clearqueue", "user_id": user.id, "error": error_kind}
        )
        return

    try:
        from dumpyarabot.arq_config import arq_pool
        requested_by = f"@{user.username}" if user.username else user.full_name
        removed_ids = await arq_pool.clear_queued_jobs(requested_by=requested_by)
        if removed_ids:
            display_limit = 20
            shown_ids = removed_ids[:display_limit]
            ids_display = ", ".join(f"`{escape_markdown(jid)}`" for jid in shown_ids)
            response = f" *Cleared {len(removed_ids)} queued job(s)*\n\nRemoved: {ids_display}"
            if len(removed_ids) > display_limit:
                remaining = len(removed_ids) - display_limit
                response += f"\n\n...and {remaining} more job(s)."
        else:
            response = " *No queued jobs to clear*"
    except Exception as e:
        response = f" *Error clearing queue:* {escape_markdown(str(e))}"

    await message_queue.send_reply(
        chat_id=chat.id,
        text=response,
        reply_to_message_id=message.message_id,
        context={"command": "clearqueue"}
    )


async def handle_restart_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle restart confirmation/cancellation callbacks."""
    query = update.callback_query
    user = update.effective_user

    if not query or not user:
        return

    await query.answer()

    from dumpyarabot.config import CALLBACK_RESTART_CONFIRM, CALLBACK_RESTART_CANCEL

    if query.data.startswith(CALLBACK_RESTART_CONFIRM):
        # Extract user ID from callback data
        requesting_user_id = int(query.data.replace(CALLBACK_RESTART_CONFIRM, ""))

        # Verify the user clicking is the same one who requested
        if user.id != requesting_user_id:
            await query.edit_message_text(
                " Only the user who requested the restart can confirm it."
            )
            return

        # Verify user is still a chat admin
        permission = await check_admin_permissions(update, context, require_admin=True)
        if not permission.allowed:
            console.print(f"[red]Restart-confirm admin check failed: {permission.error}[/red]")
            if permission.verification_failed:
                await query.edit_message_text(f" {VERIFICATION_FAILED_MESSAGE}")
            else:
                await query.edit_message_text(
                    " Permission denied. You are no longer a chat administrator."
                )
            return

        # Confirm restart
        await query.edit_message_text(
            f" *Restart Confirmed*\n\n"
            f" *Confirmed by:* {user.mention_markdown()}\n"
            f" *Status:* Bot is restarting now...\n\n"
            f" The bot should be back online in a few seconds.",
            parse_mode=settings.DEFAULT_PARSE_MODE
        )

        # Store restart context for post-restart message update in Redis
        from dumpyarabot.redis_storage import RedisStorage
        await RedisStorage.store_restart_message_info(
            chat_id=query.message.chat.id,
            message_id=query.message.message_id,
            user_mention=user.mention_markdown()
        )

        # Trigger restart
        console.print("[yellow]Bot restart requested by admin - shutting down...[/yellow]")
        context.application.stop_running()
        context.bot_data["restart"] = True

    elif query.data.startswith(CALLBACK_RESTART_CANCEL):
        # Extract user ID from callback data
        requesting_user_id = int(query.data.replace(CALLBACK_RESTART_CANCEL, ""))

        # Verify the user clicking is the same one who requested
        if user.id != requesting_user_id:
            await query.edit_message_text(
                " Only the user who requested the restart can cancel it."
            )
            return

        # Cancel restart
        await query.edit_message_text(
            f" *Restart Cancelled*\n\n"
            f" *Cancelled by:* {user.mention_markdown()}\n"
            f" *Status:* Bot restart was cancelled. Bot continues running normally.",
            parse_mode=settings.DEFAULT_PARSE_MODE
        )
