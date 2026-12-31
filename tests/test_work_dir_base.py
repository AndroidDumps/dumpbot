"""WORK_DIR_BASE candidates: pick the first disk with enough free space."""

from collections import namedtuple

import pytest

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


def test_falls_back_when_first_base_is_low(two_bases, monkeypatch):
    first, second = two_bases
    _free_space(monkeypatch, {first: 40 * GiB, second: 9000 * GiB})
    assert settings.pick_work_dir_base() == second


def test_fails_before_download_when_every_base_is_low(two_bases, monkeypatch):
    first, second = two_bases
    _free_space(monkeypatch, {first: 40 * GiB, second: 99 * GiB})
    with pytest.raises(RuntimeError, match="No work dir has 100 GiB free"):
        settings.pick_work_dir_base()
