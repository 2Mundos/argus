"""Derived lease tokens (credential-proxy spec 3.1).

A token is `argus-lease-<lease_id>.<mac>`, the mac being HMAC-SHA256 over the lease
id under a 256-bit per-install key. Nothing about a token is stored: Argus
recomputes it to verify one, so it survives a restart and rotating the key
invalidates every outstanding token. The key file is created on first need, so
only a process that runs the proxy ever writes it.
"""

import base64
import hashlib
import hmac
import os
import re
from pathlib import Path

TOKEN_PREFIX = "argus-lease-"  # noqa: S105 - a public prefix, not a secret
KEY_FILE = "token.key"
KEY_BYTES = 32
_LEASE_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_MAC = re.compile(r"[A-Za-z0-9_-]{43}")  # unpadded base64url of 32 bytes


class TokenKeyError(RuntimeError):
    """The key file is not a usable 256-bit key. Never names key bytes."""


def _mac(key: bytes, lease_id: str) -> str:
    digest = hmac.new(key, lease_id.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def load_or_create_key(ca_dir: Path) -> bytes:
    """The install's token key, created (directory 0700, file 0600) when absent."""
    path = ca_dir / KEY_FILE
    ca_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    ca_dir.chmod(0o700)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        key = path.read_bytes()
    else:
        key = os.urandom(KEY_BYTES)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
            f.flush()
            os.fsync(f.fileno())
    if len(key) != KEY_BYTES:
        raise TokenKeyError(f"{path} must hold exactly {KEY_BYTES} bytes")
    return key


class TokenMinter:
    """Mints and verifies lease tokens under the key in `<ca_dir>/token.key`."""

    def __init__(self, ca_dir: Path) -> None:
        self._ca_dir = ca_dir
        self._key: bytes | None = None

    def _key_bytes(self) -> bytes:
        if self._key is None:
            self._key = load_or_create_key(self._ca_dir)
        return self._key

    def ensure_key(self) -> None:
        """Create the key now (the proxy does this once, when it starts)."""
        self._key_bytes()

    def mint(self, lease_id: str) -> str:
        if not _LEASE_ID.fullmatch(lease_id):
            raise ValueError("lease id has an unexpected shape")
        return f"{TOKEN_PREFIX}{lease_id}.{_mac(self._key_bytes(), lease_id)}"

    def verify(self, token: str) -> str | None:
        """The lease id a genuine token names, else None (never says why)."""
        if not token.startswith(TOKEN_PREFIX):
            return None
        lease_id, dot, mac = token.removeprefix(TOKEN_PREFIX).rpartition(".")
        if not dot or not _LEASE_ID.fullmatch(lease_id) or not _MAC.fullmatch(mac):
            return None
        expected = _mac(self._key_bytes(), lease_id)
        return lease_id if hmac.compare_digest(mac, expected) else None
