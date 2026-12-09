"""Derived lease tokens (credential-proxy spec 3.1).

A token is `argus-lease-<lease_id>.<mac>`, the mac being HMAC-SHA256 over the lease
id under a 256-bit per-install key. Nothing about a token is stored: Argus
recomputes it to verify one, so it survives a restart and rotating the key
invalidates every outstanding token. The key file is created on first need, so
only a process that runs the proxy ever writes it.
"""

import base64
import contextlib
import hashlib
import hmac
import os
import re
import secrets
from pathlib import Path

TOKEN_PREFIX = "argus-lease-"  # noqa: S105 - a public prefix, not a secret
KEY_FILE = "token.key"
KEY_BYTES = 32
CONNECT_PURPOSE = b"connect:"
_LEASE_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_AGENT_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_MAC = re.compile(r"[A-Za-z0-9_-]{43}")  # unpadded base64url of 32 bytes


class TokenKeyError(RuntimeError):
    """The key file is not a usable 256-bit key. Never names key bytes."""


def _mac(key: bytes, lease_id: str, purpose: bytes = b"") -> str:
    digest = hmac.new(key, purpose + lease_id.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def load_or_create_key(ca_dir: Path) -> bytes:
    """The install's token key, created atomically (directory 0700, file 0600)
    when absent so concurrent callers never observe a partial or zero-byte file."""
    path = ca_dir / KEY_FILE
    ca_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    ca_dir.chmod(0o700)
    if not path.exists():
        key = os.urandom(KEY_BYTES)
        tmp = ca_dir / f".{KEY_FILE}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(key)
                f.flush()
                os.fsync(f.fileno())
            with contextlib.suppress(FileExistsError):
                os.link(tmp, path)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        if (path.stat().st_mode & 0o777) != 0o600:
            path.chmod(0o600)
    key = path.read_bytes()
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

    def connect_password(self, agent_id: str) -> str:
        """The `HTTPS_PROXY` password of an agent (spec 3.2): HMAC-SHA256 over the
        agent id under the same key, domain-separated from lease tokens. The user
        is the agent id itself. Derived, never stored."""
        if not _AGENT_ID.fullmatch(agent_id):
            raise ValueError("agent id has an unexpected shape")
        return _mac(self._key_bytes(), agent_id, CONNECT_PURPOSE)

    def verify_connect(self, user: str, password: str) -> str | None:
        """The agent id a genuine CONNECT credential names, else None."""
        if not _AGENT_ID.fullmatch(user) or not _MAC.fullmatch(password):
            return None
        expected = _mac(self._key_bytes(), user, CONNECT_PURPOSE)
        return user if hmac.compare_digest(password, expected) else None
