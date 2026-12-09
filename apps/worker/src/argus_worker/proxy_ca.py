"""The credential proxy's public CA on the worker host, mounted into task containers.

The CA certificate is public. The worker fetches it from the API, keeps one copy in a
directory it owns (the container never mounts the directory, only the file, read-only)
and rewrites it atomically when the API serves a different one.
"""

import contextlib
import os
import tempfile
from pathlib import Path

from argus_worker.api_client import ArgusClient
from argus_worker.runner import Mount
from argus_worker.sessions.wiring import CA_CONTAINER_PATH


class ProxyUnavailable(RuntimeError):
    """The install's credential proxy is off or not ready: a configuration failure."""


PROXY_HINT = (
    "set ARGUS_CREDENTIAL_PROXY_BIND on the Argus API, or recreate the worker "
    "with `argus worker setup --native`"
)


class ProxyCa:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / "proxy-ca.pem"

    @property
    def mount(self) -> Mount:
        return Mount(str(self.path), CA_CONTAINER_PATH, read_only=True)

    async def refresh(self, client: ArgusClient) -> bool:
        """Fetch the CA and store it when it changed. True when the file was written."""
        pem = await client.proxy_ca()
        if not pem.strip():
            raise ProxyUnavailable("the credential proxy served an empty CA")
        try:
            if self.path.read_text() == pem:
                return False
        except OSError:
            pass
        self._write(pem)
        return True

    def _write(self, pem: str) -> None:
        self.directory.mkdir(mode=0o755, parents=True, exist_ok=True)
        os.chmod(self.directory, 0o755)  # noqa: S103 - public CA, readable by the container user
        fd, tmp = tempfile.mkstemp(dir=self.directory, prefix=".proxy-ca-")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(pem)
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
