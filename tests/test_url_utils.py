"""Tests for URL host checks.

The bot fetches URLs that users submit. It must never be pointed at the
worker's own network: a URL on localhost or a private range is rejected before
any request goes out.
"""

import pytest

from dumpyarabot.url_utils import _is_private_host, check_url_accessibility


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/test",
        "http://LOCALHOST:8080/test",
        "http://localhost./test",
        "http://127.0.0.1:34790/",
        "http://10.0.0.5/internal",
        "http://192.168.1.10/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/test",
        "http://[::ffff:127.0.0.1]/test",
        "http://0.0.0.0/",
    ],
)
def test_private_hosts_are_detected(url):
    assert _is_private_host(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/firmware.zip",
        "https://8.8.8.8/dump.zip",
        "https://sourceforge.net/projects/example/files/",
    ],
)
def test_public_hosts_are_allowed(url):
    assert _is_private_host(url) is False


async def test_check_url_accessibility_rejects_loopback_without_a_request():
    assert await check_url_accessibility("http://127.0.0.1:34790/") is False
    assert await check_url_accessibility("http://localhost/test") is False
