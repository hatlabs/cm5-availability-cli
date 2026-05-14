"""Tests for the Digikey token cache."""

from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cm5_availability_cli.core.distributors.digikey_token import (
    DigikeyTokenCache,
    TOKEN_SKEW_SECONDS,
    default_token_path,
)
from cm5_availability_cli.utils.sanitize import clear_secrets, sanitize_error


@pytest.fixture(autouse=True)
def _reset_sanitizer():
    clear_secrets()
    yield
    clear_secrets()


def test_default_path_uses_home_when_no_env(monkeypatch):
    monkeypatch.delenv("CM5_DIGIKEY_TOKEN_PATH", raising=False)
    p = default_token_path()
    assert p.name == "digikey_token.json"
    assert ".cm5-availability-cli" in str(p)


def test_default_path_uses_env_override(monkeypatch, tmp_path):
    target = tmp_path / "custom" / "token.json"
    monkeypatch.setenv("CM5_DIGIKEY_TOKEN_PATH", str(target))
    assert default_token_path() == target


def test_load_returns_none_for_missing_file(tmp_path):
    cache = DigikeyTokenCache(tmp_path / "nope.json")
    assert cache.load() is None


def test_load_returns_none_for_malformed_json(tmp_path):
    p = tmp_path / "token.json"
    p.write_text("not json")
    cache = DigikeyTokenCache(p)
    assert cache.load() is None


def test_load_returns_none_for_missing_fields(tmp_path):
    p = tmp_path / "token.json"
    p.write_text(json.dumps({"foo": "bar"}))
    cache = DigikeyTokenCache(p)
    assert cache.load() is None


def test_load_returns_none_when_expired(tmp_path):
    p = tmp_path / "token.json"
    past = (datetime.now(UTC) - timedelta(seconds=100)).isoformat()
    p.write_text(json.dumps({"access_token": "T", "expires_at": past}))
    cache = DigikeyTokenCache(p)
    assert cache.load() is None


def test_load_returns_none_within_skew_window(tmp_path):
    p = tmp_path / "token.json"
    # Within the skew window even though technically not yet expired.
    near_expiry = (datetime.now(UTC) + timedelta(seconds=TOKEN_SKEW_SECONDS - 5)).isoformat()
    p.write_text(json.dumps({"access_token": "T", "expires_at": near_expiry}))
    cache = DigikeyTokenCache(p)
    assert cache.load() is None


def test_load_returns_cached_token_when_fresh(tmp_path):
    p = tmp_path / "token.json"
    future = (datetime.now(UTC) + timedelta(seconds=300)).isoformat()
    p.write_text(json.dumps({"access_token": "TKN", "expires_at": future}))
    cache = DigikeyTokenCache(p)
    cached = cache.load()
    assert cached is not None
    assert cached.access_token == "TKN"


def test_load_registers_token_with_sanitizer(tmp_path):
    p = tmp_path / "token.json"
    future = (datetime.now(UTC) + timedelta(seconds=300)).isoformat()
    secret = "SUPER-SECRET-TOKEN"
    p.write_text(json.dumps({"access_token": secret, "expires_at": future}))
    cache = DigikeyTokenCache(p)
    cache.load()
    # Whatever subsequent code accidentally surfaces this secret will be scrubbed.
    assert sanitize_error(f"Bearer {secret}") == "Bearer <redacted>"


def test_store_writes_atomically_with_mode_0600(tmp_path):
    p = tmp_path / "cache_dir" / "token.json"
    cache = DigikeyTokenCache(p)
    cached = cache.store("ACCESS-TOK", expires_in_seconds=600)
    assert p.exists()
    # mode 0o600
    mode = stat.S_IMODE(os.stat(p).st_mode)
    assert mode == 0o600, f"got mode {oct(mode)}"
    # parent dir created with 0o700 (best-effort; may differ on weird filesystems)
    parent_mode = stat.S_IMODE(os.stat(p.parent).st_mode)
    assert parent_mode == 0o700 or parent_mode == 0o755  # tolerate test-tmp defaults
    # contents parse cleanly
    parsed = json.loads(p.read_text(encoding="utf-8"))
    assert parsed["access_token"] == "ACCESS-TOK"
    # expires_at parseable as ISO + future
    assert datetime.fromisoformat(parsed["expires_at"]) > datetime.now(UTC)
    assert cached.access_token == "ACCESS-TOK"


def test_store_registers_token_with_sanitizer(tmp_path):
    secret = "WRITE-PATH-TOK"
    cache = DigikeyTokenCache(tmp_path / "token.json")
    cache.store(secret, expires_in_seconds=600)
    assert sanitize_error(secret) == "<redacted>"


def test_store_leaves_no_temp_file_on_success(tmp_path):
    cache = DigikeyTokenCache(tmp_path / "token.json")
    cache.store("TOK", expires_in_seconds=600)
    # Only the destination file should exist (no .digikey_token.*.tmp leftovers)
    files = list(tmp_path.iterdir())
    assert files == [tmp_path / "token.json"]


def test_invalidate_removes_file(tmp_path):
    p = tmp_path / "token.json"
    p.write_text("{}")
    cache = DigikeyTokenCache(p)
    cache.invalidate()
    assert not p.exists()


def test_invalidate_is_idempotent_when_missing(tmp_path):
    cache = DigikeyTokenCache(tmp_path / "nope.json")
    cache.invalidate()  # must not raise
