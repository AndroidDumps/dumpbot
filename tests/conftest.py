"""Shared pytest fixtures and test-time environment setup."""

import os
import tempfile

import pytest

# dumpyarabot.config.settings is a pydantic Settings instance that requires
# TELEGRAM_BOT_TOKEN and REPO_ROOT at import time. The test suite does not
# need real credentials or storage — set placeholders before any dumpyarabot
# import that transitively loads config. setdefault preserves any real env
# vars the user has set locally.
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("REPO_ROOT", os.path.join(tempfile.gettempdir(), "dumpbot-test-repos"))


@pytest.fixture
async def fake_redis():
    """A clean fakeredis instance for each test."""
    import fakeredis.aioredis

    client = fakeredis.aioredis.FakeRedis(decode_responses=False)
    try:
        yield client
    finally:
        await client.flushall()
        await client.aclose()


@pytest.fixture(autouse=True)
def isolated_work_dir_base(tmp_path_factory, monkeypatch):
    """Point WORK_DIR_BASE at a per-test directory.

    The startup work-dir sweep falls back to the system tempdir when
    WORK_DIR_BASE is unset; a test must never sweep the real one.
    """
    from dumpyarabot.config import settings

    base = tmp_path_factory.mktemp("work_dir_base")
    monkeypatch.setattr(settings, "WORK_DIR_BASE", str(base))
    # Tests must not depend on how much space the machine running them has.
    monkeypatch.setattr(settings, "WORK_DIR_MIN_FREE_GB", 0)
    return base
