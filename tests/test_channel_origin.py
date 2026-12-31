"""Origin links in channel posts: whitelist parsing and otachecker redirects."""

import re

import httpx
import pytest

from dumpyarabot import repo_manager
from dumpyarabot.config import settings
from dumpyarabot.message_formatting import format_channel_notification_message
from dumpyarabot.repo_manager import (
    RepoManager,
    _channel_origin_link,
    _parse_whitelist,
    _resolve_redirect,
)

OTA_URL = "https://otachecker.com/download/11452/CHiQ-samseong-RTO2.250508.001-13470691-full_OTA.zip"
GOOGLE_URL = "https://android.googleapis.com/packages/ota-api/package/44c94b62a248a5c3a428eb4a26fff2b2b68a4fda.zip"
PROPS = {
    "brand": "CHiQ",
    "codename": "samseong",
    "release": "11",
    "fingerprint": "CHiQ/DVB93CQ/samseong:11/RTO2.250508.001/13470691:user/release-keys",
    "platform": "m7322",
}


def test_parse_whitelist_accepts_trailing_slash_scheme_and_comments():
    text = "lolinet.com/\nhttps://D.MIUI.com/path\n\n# note\npixeldrain.com # mirror\n"
    assert _parse_whitelist(text) == ["lolinet.com", "d.miui.com", "pixeldrain.com"]


async def test_check_whitelist_matches_entries_with_trailing_slash(tmp_path, monkeypatch):
    """Prod whitelist.txt lines end in "/"; they used to match nothing."""
    (tmp_path / "whitelist.txt").write_text("d.miui.com/\n")
    monkeypatch.setattr(settings, "WHITELIST_FILE", str(tmp_path / "whitelist.txt"))
    rm = RepoManager(str(tmp_path))

    assert await rm.check_whitelist("https://cdnorg.d.miui.com/OS3/x.zip")
    assert not await rm.check_whitelist("https://evil-d.miui.com.example/x.zip")


def _patch_transport(monkeypatch, handler):
    real = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(repo_manager.httpx, "AsyncClient", client)


async def test_resolve_redirect_returns_location_without_following(monkeypatch):
    seen = []

    def handler(request):
        seen.append((request.method, str(request.url)))
        return httpx.Response(302, headers={"location": GOOGLE_URL})

    _patch_transport(monkeypatch, handler)

    assert await _resolve_redirect(OTA_URL) == GOOGLE_URL
    assert seen == [("HEAD", OTA_URL)]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>"),
        httpx.Response(302, headers={"location": "/relative.zip"}),
        httpx.Response(302, headers={"location": "javascript:alert(1)"}),
    ],
)
async def test_resolve_redirect_rejects_non_redirects(monkeypatch, response):
    _patch_transport(monkeypatch, lambda request: response)
    assert await _resolve_redirect(OTA_URL) is None


async def test_resolve_redirect_swallows_network_errors(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("down")

    _patch_transport(monkeypatch, handler)
    assert await _resolve_redirect(OTA_URL) is None


async def _fake_resolve(url):
    return GOOGLE_URL


@pytest.mark.parametrize(
    "url,whitelisted,blacklist,resolver,expected",
    [
        (OTA_URL, False, False, _fake_resolve, (GOOGLE_URL, "@otachecker_updates")),
        (OTA_URL, True, True, _fake_resolve, (None, None)),
        ("https://otachecker.com/ota/3004/page", False, False, None, (None, None)),
        ("https://lolinet.com/x.zip", True, False, None, ("https://lolinet.com/x.zip", None)),
        ("https://lolinet.com/x.zip", True, True, None, (None, None)),
        ("https://example.com/x.zip", False, False, None, (None, None)),
    ],
)
async def test_channel_origin_link(monkeypatch, url, whitelisted, blacklist, resolver, expected):
    async def no_redirect(u):
        return None

    monkeypatch.setattr(repo_manager, "_resolve_redirect", resolver or no_redirect)
    assert await _channel_origin_link(url, whitelisted, blacklist) == expected


def _live_markup(text):
    text = re.sub(r"\\.", "", text)
    text = re.sub(r"`[^`]*`", "", text)
    text = re.sub(r"\]\([^)]*\)", "]", text)  # link targets are literal
    return text


def test_channel_message_credits_otachecker():
    msg = format_channel_notification_message(
        PROPS, "https://dumps.example/repo", GOOGLE_URL, "@otachecker_updates"
    )
    last = msg.splitlines()[-1]
    assert last == (
        f"[[repo](https://dumps.example/repo)] [[origin]({GOOGLE_URL}) via @otachecker\\_updates]"
    )
    assert "_" not in _live_markup(msg)


def test_channel_message_without_origin():
    msg = format_channel_notification_message(PROPS, "https://dumps.example/repo")
    assert msg.splitlines()[-1] == "[[repo](https://dumps.example/repo)]"


def test_channel_message_plain_origin():
    msg = format_channel_notification_message(
        PROPS, "https://dumps.example/repo", "https://lolinet.com/x.zip"
    )
    assert msg.splitlines()[-1] == (
        "[[repo](https://dumps.example/repo)] [[origin](https://lolinet.com/x.zip)]"
    )
