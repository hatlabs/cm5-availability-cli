"""Atomic, owner-readable Digikey OAuth2 token cache.

Why atomic? A crash mid-write or a concurrent reader must never see a partially-
written or world-readable file. The write path is:
  1. tempfile.NamedTemporaryFile in the same directory (delete=False)
  2. os.fchmod to 0o600 BEFORE writing token bytes (so the umask cannot briefly
     expose the secret)
  3. write + flush + fsync
  4. os.replace to atomically swap into the destination path

Location: `$CM5_DIGIKEY_TOKEN_PATH` if set, otherwise `~/.cm5-availability-cli/digikey_token.json`.
Parent directory is created with mode 0o700 if missing.

The cached token's `access_token` is registered with the sanitization registry on load
so a leaked token never appears in any DistributorResult.error field.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from cm5_availability_cli.utils.sanitize import register_secret

log = logging.getLogger(__name__)

# Refresh tokens up to N seconds before they expire to absorb clock skew.
TOKEN_SKEW_SECONDS = 60


class CachedToken(NamedTuple):
    access_token: str
    expires_at: datetime


def default_token_path() -> Path:
    """Resolve the token cache path.

    Override via `CM5_DIGIKEY_TOKEN_PATH` env var; otherwise
    `~/.cm5-availability-cli/digikey_token.json`.
    """
    override = os.environ.get("CM5_DIGIKEY_TOKEN_PATH")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".cm5-availability-cli" / "digikey_token.json"


class DigikeyTokenCache:
    """File-backed token cache. Single-process safe; not multi-process safe."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or default_token_path()

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> CachedToken | None:
        """Return the cached token if it exists, has good shape, and is not expired
        within the skew window. Otherwise return None.

        Malformed files are discarded (treated as cache miss); the caller will
        re-auth and overwrite via atomic write.
        """
        if not self._path.exists():
            return None
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            token = raw["access_token"]
            expires_at = datetime.fromisoformat(raw["expires_at"])
            if expires_at.tzinfo is None:
                # Treat naive ISO timestamps as UTC for backward compatibility.
                expires_at = expires_at.replace(tzinfo=UTC)
        except (json.JSONDecodeError, KeyError, ValueError, OSError):
            return None
        register_secret(token)
        if expires_at <= datetime.now(UTC) + timedelta(seconds=TOKEN_SKEW_SECONDS):
            return None
        return CachedToken(access_token=token, expires_at=expires_at)

    def store(self, access_token: str, expires_in_seconds: int) -> CachedToken:
        """Atomically persist a freshly-fetched token. Returns the CachedToken."""
        expires_at = datetime.now(UTC) + timedelta(seconds=int(expires_in_seconds))
        # Ensure parent dir with 0o700.
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self._path.parent, 0o700)
        except OSError:
            pass  # best-effort; some filesystems / containers don't allow chmod
        payload = json.dumps({"access_token": access_token, "expires_at": expires_at.isoformat()})

        # Atomic write: tmpfile in same dir → fchmod → write → replace.
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self._path.parent), prefix=".digikey_token.", suffix=".tmp"
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self._path)
        except Exception:
            # On any failure, clean up the temp file rather than leaving it behind.
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        # Defense-in-depth: verify the final file mode is 0o600. fchmod-before-write
        # plus os.replace should preserve it, but a filesystem that ignores chmod
        # (some FUSE mounts) or a deliberate umask override could leak readability.
        # If the mode is wrong, force it. Log loud — this should never happen in
        # practice. See ce:review SEC-001.
        try:
            actual_mode = stat.S_IMODE(os.stat(self._path).st_mode)
            if actual_mode != 0o600:
                log.warning(
                    "Digikey token cache file mode is %s (expected 0o600); forcing chmod",
                    oct(actual_mode),
                )
                os.chmod(self._path, 0o600)
        except OSError as exc:
            log.warning("Could not verify token cache file mode: %s", type(exc).__name__)
        register_secret(access_token)
        return CachedToken(access_token=access_token, expires_at=expires_at)

    def invalidate(self) -> None:
        """Remove the cached file (used after a 401)."""
        try:
            self._path.unlink()
        except FileNotFoundError:
            pass
