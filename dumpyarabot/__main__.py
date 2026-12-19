import os
import sys
import logging

from telegram.error import TelegramError
from telegram.ext import (ApplicationBuilder, CallbackQueryHandler,
                          CommandHandler, ContextTypes, MessageHandler,
                          filters, JobQueue)

from dumpyarabot.handlers import (cancel_dump, clear_queue, dump, help_command,
                                  restart, status, worker_logs_command)
from dumpyarabot.message_queue import message_queue, sanitize_telegram_error
from dumpyarabot.mockup_handlers import (handle_enhanced_callback_query,
                                         mockup_command)
from dumpyarabot.moderated_handlers import (accept_command,
                                            handle_request_message,
                                            reject_command)

from .config import settings


async def handle_post_restart_update(context):
    """Update the original restart message to confirm successful restart."""
    from dumpyarabot.redis_storage import RedisStorage
    from rich.console import Console
    console = Console()

    restart_info = await RedisStorage.get_restart_message_info()

    if restart_info:
        console.print(f"[blue]Found restart message info: {restart_info}[/blue]")

        try:
            # Edit the existing confirmation message after startup.
            await message_queue.send_status_update(
                chat_id=restart_info["chat_id"],
                text=f" *Restart Complete*\n\n"
                     f" *Requested by:* {restart_info['user_mention']}\n"
                     f" *Status:* Bot successfully restarted and is now online!\n\n"
                     f"All operations are ready to resume.",
                edit_message_id=restart_info["message_id"],
                parse_mode=settings.DEFAULT_PARSE_MODE,
                context={"restart_completion": True}
            )

            console.print("[green]Queued restart confirmation edit[/green]")

        except Exception as e:
            console.print(f"[yellow]Could not queue restart confirmation edit: {e}[/yellow]")

        finally:
            # Clean up restart context
            await RedisStorage.clear_restart_message_info()
    else:
        console.print("[yellow]No restart message info found in Redis[/yellow]")


async def initialize_message_queue(context):
    """Initialize the message queue system."""
    from rich.console import Console
    console = Console()

    try:
        # Set the bot instance for the message queue
        message_queue.set_bot(context.bot)

        # Start the message consumer
        await message_queue.start_consumer()

        console.print("[green]Message queue system initialized successfully[/green]")
    except Exception as e:
        console.print(f"[red]Failed to initialize message queue: {e}[/red]")


async def initialize_arq(context):
    """Initialize the ARQ system."""
    from dumpyarabot.arq_config import init_arq
    from rich.console import Console
    console = Console()

    try:
        await init_arq()
        console.print("[green]ARQ system initialized successfully[/green]")
    except Exception as e:
        console.print(f"[red]Failed to initialize ARQ: {e}[/red]")


async def _startup_init(application):
    """Initialize runtime services before polling starts."""
    from types import SimpleNamespace

    startup_context = SimpleNamespace(bot=application.bot, application=application)
    await initialize_arq(startup_context)
    await initialize_message_queue(startup_context)
    await register_bot_commands(application)
    await handle_post_restart_update(startup_context)


async def _shutdown_runtime(application):
    """Release runtime services after polling stops."""
    try:
        await message_queue.close()
    except Exception:
        pass
    try:
        from dumpyarabot.arq_config import shutdown_arq
        await shutdown_arq()
    except Exception:
        pass


async def _handle_application_error(
    update: object, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Write a short line for a failure in the poll loop or in a handler.

    Without this handler, the library writes the full body of the error. A
    proxy can send an HTML error page that is more than 700 lines long.

    Args:
        update: The update that caused the failure. The update can be None if
            the failure occurred in the poll loop.
        context: The context that holds the error in its error field.
    """
    from rich.console import Console

    if isinstance(context.error, TelegramError):
        Console().print(
            f"Telegram application error: {sanitize_telegram_error(context.error)}",
            style="red",
            markup=False,
        )
        return

    logging.getLogger(__name__).error(
        "Unhandled application error",
        exc_info=(
            type(context.error),
            context.error,
            context.error.__traceback__,
        ),
    )


async def register_bot_commands(application):
    """Register bot commands with Telegram for the menu interface."""
    from dumpyarabot.config import USER_COMMANDS
    from telegram import BotCommand

    # Register user commands (visible to all users)
    commands = [BotCommand(cmd, desc) for cmd, desc in USER_COMMANDS]
    await application.bot.delete_my_commands()
    await application.bot.set_my_commands(commands)


async def register_bot_commands_job(context):
    """JobQueue adapter for bot command registration."""
    await register_bot_commands(context.application)

if __name__ == "__main__":
    builder = ApplicationBuilder().token(settings.TELEGRAM_BOT_TOKEN).job_queue(JobQueue())
    # Set the HTTP client timeouts for the main bot request. The default values
    # are too short for a slow proxy. These methods change only the main bot
    # request. They do not change the get_updates request that the poller uses.
    builder = (
        builder.connect_timeout(settings.TELEGRAM_HTTPX_CONNECT_TIMEOUT)
        .read_timeout(settings.TELEGRAM_HTTPX_READ_TIMEOUT)
        .write_timeout(settings.TELEGRAM_HTTPX_WRITE_TIMEOUT)
        .pool_timeout(settings.TELEGRAM_HTTPX_POOL_TIMEOUT)
    )
    if settings.TELEGRAM_API_BASE_URL:
        base = settings.TELEGRAM_API_BASE_URL.rstrip("/")
        builder = builder.base_url(f"{base}/bot").base_file_url(f"{base}/file/bot")
    application = builder.build()
    application.bot_data["restart"] = False

    # Existing handlers
    dump_handler = CommandHandler("dump", dump)
    cancel_dump_handler = CommandHandler("cancel", cancel_dump)
    status_handler = CommandHandler("status", status)
    help_handler = CommandHandler("help", help_command)

    # Mockup handler for testing UI flow
    mockup_handler = CommandHandler("mockup", mockup_command)

    # Moderated request system handlers
    accept_handler = CommandHandler("accept", accept_command)
    reject_handler = CommandHandler("reject", reject_command)
    request_message_handler = MessageHandler(
        filters.TEXT & filters.Regex(r"#request"), handle_request_message
    )
    # Use enhanced callback handler that supports both production and mockup callbacks
    callback_handler = CallbackQueryHandler(handle_enhanced_callback_query)

    # Restart handler - now fully implemented
    restart_handler = CommandHandler("restart", restart)

    clearqueue_handler = CommandHandler("clearqueue", clear_queue)

    # Worker logs (dump group admins only)
    logs_handler = CommandHandler("logs", worker_logs_command)

    # Add all handlers
    application.add_handler(dump_handler)
    application.add_handler(cancel_dump_handler)
    application.add_handler(status_handler)
    application.add_handler(help_handler)
    application.add_handler(mockup_handler)
    application.add_handler(accept_handler)
    application.add_handler(reject_handler)
    application.add_handler(request_message_handler)
    application.add_handler(callback_handler)
    application.add_handler(restart_handler)
    application.add_handler(clearqueue_handler)
    application.add_handler(logs_handler)
    application.add_error_handler(_handle_application_error)

    application.post_init = _startup_init
    application.post_shutdown = _shutdown_runtime

    application.run_polling()

    if application.bot_data["restart"]:
        # Graceful cleanup before restart
        import asyncio
        async def _shutdown():
            try:
                await message_queue.close()
            except Exception:
                pass
            try:
                from dumpyarabot.arq_config import shutdown_arq
                await shutdown_arq()
            except Exception:
                pass
        asyncio.run(_shutdown())
        os.execl(sys.executable, sys.executable, "-m", "dumpyarabot")
