"""Dedicated Google (Antigravity) login: the official client's
`agy login --no-browser`, driven on a pseudo-terminal for one Argus account
(google accounts spec 3). Sessions live in memory only.

The client runs in a private temporary HOME with an allowlisted environment so
it writes its token to a file we then read. Its terminal output is parsed, never
logged or returned: the sign-in link and the pasted code exist only in the
session for the admin who started it, and the token only in the SOPS record at
the end.
"""

import asyncio
import contextlib
import json
import os
import pty
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from argus_core import google_auth

from argus_api.accounts import clients, service
from argus_api.accounts.login_base import (
    LOGIN_TTL_S,
    START_TIMEOUT_S,
    LoginFailure,
    LoginManager,
    LoginSession,
    LoginState,
)
from argus_api.db import utcnow
from argus_api.errors import ConflictError, NotFoundError, ValidationFailedError

ALLOWED_HOSTS = ("accounts.google.com",)
MAX_CODE_LEN = 4096
_CODE = re.compile(r"[^\s\x00-\x1f\x7f]+")  # a code or the whole callback URL
_MAX_OUTPUT = 128 * 1024
_RESULT_TIMEOUT_S = 60.0  # from the code to the client's exit
_ENTER_DELAY_S = 0.25
_URL = re.compile(r"https://[^\s\x00-\x1f]+(?=\s)")
_ANSI = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]"
)
_TOKEN_NAMES = (
    "antigravity-oauth-token-unified",
    "antigravity-oauth-token",
)
_STUB = "#!/bin/sh\nexit 0\n"

__all__ = ["GoogleLoginManager", "LoginUnavailableError", "url_allowed"]


class LoginUnavailableError(ConflictError):
    code = "google_login_unavailable"


@dataclass
class _Session(LoginSession):
    renew_id: str | None = None
    url: str | None = None
    submitted: bool = False  # the code was handed to the client
    master: int | None = None
    out: bytearray = field(default_factory=bytearray)
    eof: bool = False
    activity: asyncio.Event = field(default_factory=asyncio.Event)
    code_deadline: float | None = None


def url_allowed(url: str) -> bool:
    """https on a Google sign-in host, no credentials in the URL."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.username is None
        and parts.password is None
        and host in ALLOWED_HOSTS
    )


def _plain(raw: bytes | bytearray) -> str:
    return _ANSI.sub("", bytes(raw).decode("utf-8", "replace")).replace("\r", "")


class GoogleLoginManager(LoginManager[_Session]):
    def configured(self) -> bool:
        return bool(self._settings.agy_bin or clients.supported(self._settings, "agy"))

    async def start(
        self, owner: str, actor: str, name: str | None, renew_id: str | None = None
    ) -> dict[str, Any]:
        if self._settings.agy_bin:
            self._client = self._settings.agy_bin
        else:
            try:
                self._client = str(await clients.ensure(self._settings, "agy"))
            except clients.ClientDownloadError as exc:
                raise LoginUnavailableError(
                    f"Sign-in with Google is not available here ({exc}). Run "
                    "agy login on your own computer and import the token file "
                    "under 'Replace credential'."
                ) from exc
        if renew_id is not None:
            async with self._db.read() as conn:
                account = await service.get_account(conn, renew_id, utcnow())
            if account.provider != google_auth.PROVIDER:
                raise NotFoundError("no google account with that id")
        self._admit(owner)
        session = _Session(
            id=uuid4().hex,
            owner=owner,
            name=(name or "Google (subscription login)").strip()[:100],
            expires_at=self._clock() + LOGIN_TTL_S,
            renew_id=renew_id,
        )
        self._sessions[session.id] = session
        session.task = asyncio.create_task(self._run(session, actor))
        try:
            await asyncio.wait_for(session.ready.wait(), START_TIMEOUT_S)
        except TimeoutError:
            await self._finish(session, LoginState.FAILED, "start_timeout")
        if session.state is not LoginState.PENDING:
            raise LoginUnavailableError(f"login did not start ({session.error})")
        return self.view(session)

    async def submit_code(self, login_id: str, owner: str, code: str) -> dict[str, Any]:
        """Hand the operator's code (or callback URL) to the client, once."""
        s = self._session(login_id, owner)
        self._expire_if_due(s)
        if s.state is not LoginState.PENDING or s.commit is not None:
            raise ConflictError("this login is no longer waiting", code="login_closed")
        if s.url is None or s.master is None or s.eof or s.submitted:
            raise ConflictError(
                "no code can be accepted now", code="login_not_waiting_for_code"
            )
        if not (0 < len(code) <= MAX_CODE_LEN and _CODE.fullmatch(code)):
            raise ValidationFailedError("the code has an invalid format")
        s.submitted = True
        s.code_deadline = self._clock() + _RESULT_TIMEOUT_S
        master = s.master
        try:
            os.write(master, code.encode("utf-8"))
            await asyncio.sleep(_ENTER_DELAY_S)
            if s.master is master:
                os.write(master, b"\r")
        except OSError:
            await self._finish(s, LoginState.FAILED, "client_exited")
        return self.view(s)

    def view(self, s: _Session) -> dict[str, Any]:
        pending = s.state is LoginState.PENDING
        return {
            "login_id": s.id,
            "state": s.state.value,
            "phase": ("finishing" if s.submitted else "waiting_for_code")
            if pending
            else None,
            "url": s.url if pending and not s.submitted else None,
            "expires_in_s": max(0, int(s.expires_at - self._clock())) if pending else 0,
            "account_id": s.account_id,
            "error": s.error,
        }

    # -- internals -----------------------------------------------------------------

    def _scrub(self, s: _Session) -> None:
        s.out.clear()
        s.url = None

    async def _release(self, s: _Session) -> None:
        master, s.master = s.master, None
        if master is not None:
            with contextlib.suppress(Exception):
                asyncio.get_running_loop().remove_reader(master)
            with contextlib.suppress(OSError):
                os.close(master)

    def _make_home(self) -> Path:
        base = self._settings.data_dir / "tmp"
        base.mkdir(parents=True, exist_ok=True)
        base.chmod(0o700)
        home = Path(_mkdtemp(base))
        for sub in (
            ".gemini/antigravity-cli",
            ".config",
            ".local/state",
            ".local/share",
            ".cache",
        ):
            (home / sub).mkdir(parents=True, mode=0o700, exist_ok=True)
        (home / "scratch").mkdir(mode=0o700)
        bin_dir = home / "bin"
        bin_dir.mkdir(mode=0o700)
        for stub in ("browser", "xdg-open", "open", "wslview"):
            (bin_dir / stub).write_text(_STUB)
            (bin_dir / stub).chmod(0o700)
        return home

    def _env(self, home: Path) -> dict[str, str]:
        root = str(home)
        return {
            "PATH": f"{root}/bin:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": root,
            "XDG_CONFIG_HOME": f"{root}/.config",
            "XDG_DATA_HOME": f"{root}/.local/share",
            "XDG_STATE_HOME": f"{root}/.local/state",
            "XDG_CACHE_HOME": f"{root}/.cache",
            "TMPDIR": f"{root}/scratch",
            "TERM": "xterm-256color",
            "LANG": "C.UTF-8",
            "NO_COLOR": "1",
            "NO_BROWSER": "1",
            "BROWSER": f"{root}/bin/browser",
        }

    def _on_readable(self, s: _Session) -> None:
        master = s.master
        if master is None:
            return
        try:
            data = os.read(master, 65536)
        except BlockingIOError:
            return
        except OSError:  # EIO: the client closed its end
            data = b""
        if data:
            s.out += data
        else:
            s.eof = True
            with contextlib.suppress(Exception):
                asyncio.get_running_loop().remove_reader(master)
        s.activity.set()

    def _token_file(self, s: _Session) -> Path | None:
        assert s.home is not None
        cli = s.home / ".gemini" / "antigravity-cli"
        for name in _TOKEN_NAMES:
            path = cli / name
            if path.is_file():
                return path
        return None

    async def _run(self, s: _Session, actor: str) -> None:
        try:
            s.home = self._make_home()
            assert self._client
            master, slave = pty.openpty()
            s.master = master
            os.set_blocking(master, False)
            try:
                s.proc = await asyncio.create_subprocess_exec(
                    self._client,
                    "login",
                    "--no-browser",
                    stdin=slave,
                    stdout=slave,
                    stderr=slave,
                    env=self._env(s.home),
                    cwd=s.home,
                    start_new_session=True,
                )
            finally:
                os.close(slave)
            s.pgid = s.proc.pid
            asyncio.get_running_loop().add_reader(master, self._on_readable, s)
            await asyncio.wait_for(self._drive(s, actor), LOGIN_TTL_S)
        except TimeoutError:
            await self._finish(s, LoginState.EXPIRED, "expired")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reason = str(exc) if isinstance(exc, LoginFailure) else type(exc).__name__
            await self._finish(s, LoginState.FAILED, reason)
        finally:
            s.ready.set()
            await self._kill(s)

    async def _drive(self, s: _Session, actor: str) -> None:
        while True:
            s.activity.clear()
            if len(s.out) > _MAX_OUTPUT:
                raise LoginFailure("output_too_large")
            if s.url is None and (match := _URL.search(_plain(s.out))):
                if not url_allowed(match.group()):
                    raise LoginFailure("url_not_allowed")
                s.url = match.group()
                s.ready.set()
            if s.eof:
                assert s.proc is not None
                code = await asyncio.wait_for(s.proc.wait(), 5)
                if s.state is not LoginState.PENDING:
                    return
                if not s.submitted:
                    raise LoginFailure("client_exited" if s.url else "no_url")
                if code != 0:
                    raise LoginFailure("login_rejected")
                await self._finished(s, actor)
                return
            timeout = None
            if s.code_deadline is not None:
                timeout = s.code_deadline - self._clock()
                if timeout <= 0:
                    raise LoginFailure("no_token")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(s.activity.wait(), timeout)

    async def _finished(self, s: _Session, actor: str) -> None:
        path = self._token_file(s)
        try:
            if path is None:
                raise OSError
            doc = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                raise ValueError
        except (OSError, ValueError):
            raise LoginFailure("token_not_found") from None
        try:
            summary = google_auth.validate(doc)
        except google_auth.GoogleAuthError:
            raise LoginFailure("token_format") from None
        if summary.mode != "oauth":
            raise LoginFailure("token_format")
        if s.renew_id is None:
            await self._complete(
                s,
                lambda: self._persist_new(
                    s, actor, google_auth.PROVIDER, summary.kind, doc, summary.mode
                ),
            )
        else:
            renew_id = s.renew_id
            await self._complete(
                s,
                lambda: self._persist_renewal(
                    s, actor, renew_id, doc, summary.kind, summary.mode
                ),
            )


def _mkdtemp(base: Path) -> str:
    home = tempfile.mkdtemp(prefix="argus-google-login-", dir=base)
    os.chmod(home, 0o700)
    return home
