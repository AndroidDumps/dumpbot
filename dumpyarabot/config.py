"""Settings, Telegram callback prefixes and bot command definitions."""

import shutil
from pathlib import Path
from typing import List, Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Bot and worker settings from the environment and ``.env``."""

    TELEGRAM_BOT_TOKEN: str

    SUDO_USERS: list[int] = []

    ALLOWED_CHATS: list[int] = []

    # Moderated request system configuration
    REQUEST_CHAT_ID: int = -1001234567890  # Configure actual chat ID
    REVIEW_CHAT_ID: int = -1001234567891  # Configure actual chat ID

    # Redis configuration for persistent storage
    REDIS_URL: str = "redis://localhost:6379/0"
    REDIS_KEY_PREFIX: str = "dumpyarabot:"
    ARQ_MAX_JOBS: int = 1

    # Base directory for per-job scratch space (downloads, extraction, dump
    # staging). Must exist and be a directory. Leave unset to use the
    # system tempdir. May list several comma-separated directories: each job
    # uses the first one with at least WORK_DIR_MIN_FREE_GB free, so scratch
    # can live on a disk other than the repositories and fall back when that
    # disk runs low.
    WORK_DIR_BASE: Optional[str] = None
    WORK_DIR_MIN_FREE_GB: int = 100

    # HTTP(S) proxy (http://user:pass@host:port) to retry a download through
    # when the direct download fails. Set it only in the deployment's .env.
    DOWNLOAD_PROXY: Optional[str] = None

    # Hosts whose firmware URLs may be credited in channel posts. Leave unset
    # to read the whitelist.txt in the checkout.
    WHITELIST_FILE: Optional[str] = None

    # Telegram formatting configuration
    DEFAULT_PARSE_MODE: str = "Markdown"
    TELEGRAM_TEXT_READ_TIMEOUT: float = 60.0
    TELEGRAM_TEXT_WRITE_TIMEOUT: float = 60.0
    TELEGRAM_TEXT_REQUEST_TIMEOUT: float = 135.0
    TELEGRAM_DOCUMENT_READ_TIMEOUT: float = 120.0
    TELEGRAM_DOCUMENT_WRITE_TIMEOUT: float = 120.0
    TELEGRAM_DOCUMENT_REQUEST_TIMEOUT: float = 255.0

    # Timeouts for the HTTP client that talks to Telegram (seconds).
    # These set the httpx socket timeouts. They are not the same as the
    # TELEGRAM_*_REQUEST_TIMEOUT values above. Those values set a hard deadline
    # for the whole call. The default httpx timeouts of python-telegram-bot are
    # 5s to connect, 5s to read, 5s to write, and 1s for the pool. These
    # defaults are too short when the bot reaches Telegram through a slow proxy
    # (TELEGRAM_API_BASE_URL). Larger values stop a slow proxy from making a
    # call fail too early.
    TELEGRAM_HTTPX_CONNECT_TIMEOUT: float = 20.0
    TELEGRAM_HTTPX_READ_TIMEOUT: float = 60.0
    TELEGRAM_HTTPX_WRITE_TIMEOUT: float = 60.0
    TELEGRAM_HTTPX_POOL_TIMEOUT: float = 20.0

    # Optional custom base URL for Telegram Bot API (e.g. nginx reverse proxy)
    # Default: https://api.telegram.org/bot
    TELEGRAM_API_BASE_URL: Optional[str] = None

    # Bare dump repos (served by cgit) live at <REPO_ROOT>/dumps/<subgroup>/<repo>.git.
    REPO_ROOT: str
    # Parallel git fast-import processes that hash and compress a dump.
    REPO_IMPORT_JOBS: int = 16
    # Regenerates the cgit repo list after a repo is created; empty disables it.
    CGIT_REPOLIST_COMMAND: str = ""
    # Public cgit base URL for links to published branches.
    REPO_PUBLIC_BASE_URL: str = "https://dumps.tadiphone.dev"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    def work_dir_bases(self) -> List[Path]:
        """The configured work-dir base candidates, in order (empty if unset).

        Raises RuntimeError if one is not an absolute path to a directory:
        silently falling back to the system tempdir is exactly the disk-space
        surprise WORK_DIR_BASE exists to prevent.
        """
        bases = []
        for entry in (self.WORK_DIR_BASE or "").split(","):
            entry = entry.strip()
            if not entry:
                continue
            base = Path(entry)
            if not base.is_absolute():
                raise RuntimeError(f"WORK_DIR_BASE {entry!r} must be an absolute path")
            if not base.is_dir():
                raise RuntimeError(f"WORK_DIR_BASE {base} does not exist or is not a directory")
            bases.append(base)
        return bases

    def pick_work_dir_base(self) -> Optional[Path]:
        """The first work-dir base with at least WORK_DIR_MIN_FREE_GB free.

        Returns None when WORK_DIR_BASE is unset (use the system tempdir).
        Raises RuntimeError when no candidate has enough free space, so the job
        fails before downloading instead of filling a disk mid-extraction.
        """
        bases = self.work_dir_bases()
        if not bases:
            return None
        min_free = self.WORK_DIR_MIN_FREE_GB * 1024**3
        free = {base: shutil.disk_usage(base).free for base in bases}
        for base in bases:
            if free[base] >= min_free:
                return base
        summary = ", ".join(f"{base}: {size // 1024**3} GiB" for base, size in free.items())
        raise RuntimeError(
            f"No work dir has {self.WORK_DIR_MIN_FREE_GB} GiB free ({summary})"
        )


settings = Settings()


# Callback data prefixes
CALLBACK_ACCEPT = "accept_"
CALLBACK_REJECT = "reject_"
CALLBACK_TOGGLE_ALT = "toggle_alt_"
CALLBACK_TOGGLE_FORCE = "toggle_force_"
CALLBACK_TOGGLE_PRIVDUMP = "toggle_privdump_"
CALLBACK_SUBMIT_ACCEPTANCE = "submit_accept_"
CALLBACK_CANCEL_REQUEST = "cancel_req_"

# Bot command definitions for Telegram menu
USER_COMMANDS = [
    ("dump", "Start a firmware dump with URL and options"),
    ("help", "Show available commands and usage"),
]

INTERNAL_COMMANDS = [
    ("cancel", "Cancel a running dump job"),
    ("retry", "Queue a failed or cancelled dump job again"),
    ("accept", "Accept a pending dump request"),
    ("reject", "Reject a pending dump request"),
    ("mockup", "Test the moderated request flow"),
]

ADMIN_COMMANDS = [
    ("restart", "Restart the bot"),
    ("clearqueue", "Flush all queued (not yet running) jobs"),
]

EMPTY_COMMANDS = []

# All commands combined
ALL_COMMANDS = USER_COMMANDS + INTERNAL_COMMANDS + ADMIN_COMMANDS

# Restart command configuration
RESTART_CONFIRMATION_TIMEOUT = 30  # seconds
CALLBACK_RESTART_CONFIRM = "restart_confirm_"
CALLBACK_RESTART_CANCEL = "restart_cancel_"
