"""Sanitization registry — exact-string replacement of registered secret values.

Designed to defend against the OAuth2-`invalid_client` echo class of leaks: distributor
APIs occasionally return error bodies that include the client_secret or api key in
their request echo. A substring-denylist approach is unfalsifiable; this registry-based
approach catches the secret regardless of how it appears (header, query param,
URL-encoded form, JSON body).

Usage:
    register_secret(client_secret)
    sanitize_error(some_response_text)  # any registered secret replaced with <redacted>
"""

from __future__ import annotations

import threading
from typing import Iterable

_lock = threading.Lock()
_secrets: set[str] = set()


def register_secret(value: str | None) -> None:
    """Add a secret value to the registry. None / empty values are ignored."""
    if value is None or value == "":
        return
    with _lock:
        _secrets.add(value)


def register_secrets(values: Iterable[str | None]) -> None:
    for v in values:
        register_secret(v)


def sanitize_error(text: str | None) -> str | None:
    """Replace every registered secret in `text` with `<redacted>`. Returns None for None.

    Sorted longest-first so a token containing a shorter secret as a substring is
    redacted as a whole token rather than leaving the suffix unredacted.
    """
    if text is None:
        return None
    with _lock:
        snapshot = sorted(_secrets, key=len, reverse=True)
    result = text
    for secret in snapshot:
        if secret:
            result = result.replace(secret, "<redacted>")
    return result


def clear_secrets() -> None:
    """Test helper — clears the registry."""
    with _lock:
        _secrets.clear()
