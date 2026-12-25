"""URL validation and normalization utilities."""

import ipaddress
from typing import Optional, Tuple
from urllib.parse import urlparse

import httpx
from pydantic import AnyHttpUrl, TypeAdapter, ValidationError

HTTP_URL_ADAPTER = TypeAdapter(AnyHttpUrl)

# Hostnames that resolve to this machine without ever touching the network.
_LOCAL_HOSTNAMES = {"localhost", "localhost.localdomain"}


def _ip_is_private(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether an IP literal points at the local network or a reserved range."""
    if address.is_loopback or address.is_private or address.is_link_local:
        return True
    if address.is_reserved or address.is_unspecified:
        return True
    # An IPv4-mapped IPv6 address (::ffff:127.0.0.1) is just the IPv4 address.
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped is not None and _ip_is_private(mapped)


def _is_private_host(url: str) -> bool:
    """Whether the URL points at a local, private or reserved host.

    The bot fetches user-supplied URLs, so an attacker must not be able to make
    it probe the worker's own network (localhost, 127.0.0.1, 10.0.0.0/8, ...).
    Hostnames other than localhost are not resolved: DNS is not a trust
    boundary here and a resolution failure is not a private host.
    """
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError:
        return False

    if not host:
        return False

    host = host.rstrip(".").lower()
    if host in _LOCAL_HOSTNAMES or host.endswith(".localhost"):
        return True

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False

    return _ip_is_private(address)


async def validate_and_normalize_url(url_str: str) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Validate URL and return (is_valid, normalized_url, error_message).

    Args:
        url_str: The URL string to validate

    Returns:
        Tuple of (is_valid, normalized_url, error_message)
        - is_valid: Whether the URL is valid
        - normalized_url: The normalized URL string if valid, None otherwise
        - error_message: Error description if invalid, None otherwise
    """
    try:
        validated_url = HTTP_URL_ADAPTER.validate_python(url_str)
        return True, str(validated_url), None
    except ValidationError as e:
        return False, None, f"Invalid URL: {e}"


async def check_url_accessibility(url: str, timeout: int = 10) -> bool:
    """
    Check if URL is accessible.

    Args:
        url: The URL to check
        timeout: Request timeout in seconds

    Returns:
        True if URL is accessible (status code < 400), False otherwise
    """
    if _is_private_host(url):
        return False

    try:
        async with httpx.AsyncClient() as client:
            response = await client.head(url, timeout=timeout, follow_redirects=False)
            if 300 <= response.status_code < 400:
                # The redirect target is fetched by the download itself, so a
                # redirect into the worker's own network must not pass here.
                location = response.headers.get("location", "")
                return not _is_private_host(location)
            return response.status_code < 400
    except Exception:
        return False


def parse_url_components(url: str) -> Optional[tuple[str, str, str]]:
    """
    Parse URL into its main components.

    Args:
        url: The URL to parse

    Returns:
        Tuple of (scheme, netloc, path) if valid, None otherwise
    """
    try:
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return None
        return parsed.scheme, parsed.netloc, parsed.path
    except Exception:
        return None


async def validate_firmware_url(url_str: str, check_accessibility: bool = True) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Complete firmware URL validation including format and accessibility checks.

    Args:
        url_str: The URL string to validate
        check_accessibility: Whether to also check if URL is accessible

    Returns:
        Tuple of (is_valid, normalized_url, error_message)
    """
    # First validate URL format
    is_valid, normalized_url, error_msg = await validate_and_normalize_url(url_str)

    if not is_valid:
        return False, None, error_msg

    # Optionally check accessibility
    if check_accessibility and normalized_url:
        is_accessible = await check_url_accessibility(normalized_url)
        if not is_accessible:
            return False, normalized_url, "URL is not accessible"

    return True, normalized_url, None
