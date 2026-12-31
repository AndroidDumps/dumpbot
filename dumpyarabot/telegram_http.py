"""HTTP client settings for the Telegram Bot API."""

from typing import Any

import httpx
from telegram.request import HTTPXRequest

from dumpyarabot.config import settings


def _connection_kwargs(max_connections: int) -> dict[str, Any]:
    """Return the HTTPXRequest arguments that control its connections.

    The proxy behind TELEGRAM_API_BASE_URL answers about six requests on a
    connection and then never answers the next one. The request then waits for
    its read timeout (60s) and holds up every message behind it. So do not
    reuse connections to a custom API server. A new connection costs about
    0.5s per request.
    """
    kwargs: dict[str, Any] = {"connection_pool_size": max_connections}
    if settings.TELEGRAM_API_BASE_URL:
        kwargs["httpx_kwargs"] = {
            "limits": httpx.Limits(
                max_connections=max_connections, max_keepalive_connections=0
            )
        }
    return kwargs


def telegram_request() -> HTTPXRequest:
    """Build the client for all Bot API calls except getUpdates.

    The default timeouts are too short for a slow proxy.
    """
    return HTTPXRequest(
        connect_timeout=settings.TELEGRAM_HTTPX_CONNECT_TIMEOUT,
        read_timeout=settings.TELEGRAM_HTTPX_READ_TIMEOUT,
        write_timeout=settings.TELEGRAM_HTTPX_WRITE_TIMEOUT,
        pool_timeout=settings.TELEGRAM_HTTPX_POOL_TIMEOUT,
        **_connection_kwargs(256),
    )


def telegram_polling_request() -> HTTPXRequest:
    """Build the client that polls getUpdates, with the library's timeouts."""
    return HTTPXRequest(**_connection_kwargs(1))
