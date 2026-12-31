"""The proxy retry must never leak the proxy credentials."""

from unittest.mock import AsyncMock, patch

import pytest

from dumpyarabot.firmware_downloader import FirmwareDownloader
from dumpyarabot.process_utils import ProcessResult


PROXY = "http://user:s3cret@proxy.invalid:3128"


class _FailingAria2:
    """Stands in for Aria2Manager; fails directly and through the proxy."""

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def download(self, url, **kwargs):
        if False:  # pragma: no cover - makes this an async generator
            yield
        proxy = kwargs.get("proxy")
        if proxy:
            raise RuntimeError(f"aria2 download error (code 1): proxy {proxy} refused")
        raise RuntimeError("aria2 download error (code 2): Timeout.")


async def test_proxy_credentials_never_reach_the_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("dumpyarabot.firmware_downloader.settings.DOWNLOAD_PROXY", PROXY)
    wget_result = ProcessResult(returncode=4, stderr="Unable to establish SSL connection.", command=["wget"])
    with (
        patch("dumpyarabot.firmware_downloader.Aria2Manager", _FailingAria2()),
        patch("dumpyarabot.firmware_downloader.run_download_command", new=AsyncMock(return_value=wget_result)),
        pytest.raises(Exception) as exc_info,
    ):
        await FirmwareDownloader(str(tmp_path))._download_default("https://example.com/fw.zip")

    message = str(exc_info.value)
    logged = capsys.readouterr().out
    assert "aria2 via proxy download failed" in logged
    assert "aria2: aria2 download error (code 2): Timeout." in message
    assert "aria2 via proxy:" in message
    assert "SSL connection" in message
    for leaked in ("s3cret", "proxy.invalid"):
        assert leaked not in message
        assert leaked not in logged
