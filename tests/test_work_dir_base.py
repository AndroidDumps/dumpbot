"""WORK_DIR_BASE candidates: pick the first disk with enough free space."""

from collections import namedtuple
from unittest.mock import AsyncMock

import pytest

from dumpyarabot import arq_config
from dumpyarabot.config import settings

Usage = namedtuple("Usage", "total used free")
GiB = 1024**3


@pytest.fixture
def two_bases(tmp_path, monkeypatch):
    first, second = tmp_path / "dumps2", tmp_path / "dumps3"
    first.mkdir()
    second.mkdir()
    monkeypatch.setattr(settings, "WORK_DIR_BASE", f"{first}, {second}")
    monkeypatch.setattr(settings, "WORK_DIR_MIN_FREE_GB", 100)
    return first, second


def _free_space(monkeypatch, free_by_base):
    monkeypatch.setattr(
        "dumpyarabot.config.shutil.disk_usage",
        lambda path: Usage(0, 0, free_by_base[path]),
    )


def test_picks_first_base_with_enough_space(two_bases, monkeypatch):
    first, second = two_bases
    _free_space(monkeypatch, {first: 500 * GiB, second: 9000 * GiB})
    assert settings.pick_work_dir_base() == first


def test_falls_back_when_first_base_is_low(two_bases, monkeypatch):
    first, second = two_bases
    _free_space(monkeypatch, {first: 40 * GiB, second: 9000 * GiB})
    assert settings.pick_work_dir_base() == second


def test_fails_before_download_when_every_base_is_low(two_bases, monkeypatch):
    first, second = two_bases
    _free_space(monkeypatch, {first: 40 * GiB, second: 99 * GiB})
    with pytest.raises(RuntimeError, match="No work dir has 100 GiB free"):
        settings.pick_work_dir_base()


def test_unset_means_system_tempdir(monkeypatch):
    for value in (None, "", " , "):
        monkeypatch.setattr(settings, "WORK_DIR_BASE", value)
        assert settings.pick_work_dir_base() is None


def test_invalid_candidates_raise(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "WORK_DIR_BASE", "relative/dir")
    with pytest.raises(RuntimeError, match="absolute path"):
        settings.work_dir_bases()
    monkeypatch.setattr(settings, "WORK_DIR_BASE", f"{tmp_path},{tmp_path / 'missing'}")
    with pytest.raises(RuntimeError, match="does not exist"):
        settings.work_dir_bases()


async def test_sweep_covers_every_base(two_bases, mocker, fake_redis):
    mocker.patch.object(arq_config.arq_pool, "get_pool", AsyncMock(return_value=fake_redis))
    orphans = [base / "dump_0a1b2c_x_y" for base in two_bases]
    for orphan in orphans:
        orphan.mkdir()

    await arq_config._sweep_stale_work_dirs()

    assert not any(orphan.exists() for orphan in orphans)
