"""Project runtime resolution for native workers (docs/specs/project-runtime.spec.md).

Mirrors NanoClaw's `ensureRuntime` / `verifyRuntimeUsed` / `holdRuntime` lifecycle so
native workers run tasks in the project's prepared and probed derived image
(`argus-project-runtime:<project>-<key>`) layered over `argus-worker-agent`, falling back
to the base image only when project runtimes are disabled (or the server predates the API).
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass

import httpx2 as httpx
from argus_core.runtime import (
    PROBE_USER,
    HoldRequest,
    PrepareRequest,
    Selection,
    UsedRequest,
)
from argus_core.tasks import ClaimedTask

from argus_worker.api_client import ArgusClient, ArgusError
from argus_worker.runner import DockerCli, DockerError

log = logging.getLogger("argus_worker.runtime")

_ARCH_MAP = {"x86_64": "amd64", "aarch64": "arm64"}


@dataclass(frozen=True)
class HostRuntimeInfo:
    host_id: str
    platform: str
    base_id: str
    run_as: str = PROBE_USER


@dataclass(frozen=True)
class RuntimeOutcome:
    image: str
    selection: Selection | None = None
    held: bool = False


class ProjectRuntimeResolver:
    """Resolve and verify per-project derived images against the Argus runtime API."""

    def __init__(
        self,
        docker: DockerCli,
        client: ArgusClient,
        base_ref: str,
        *,
        run_as: str = PROBE_USER,
    ) -> None:
        self.docker = docker
        self.client = client
        self.base_ref = base_ref
        self.run_as = run_as

    async def host_info(self) -> HostRuntimeInfo:
        code, out, err = await self.docker.run(
            "info", "--format", "{{.ID}}|{{.OSType}}/{{.Architecture}}"
        )
        ident, _, platform = out.strip().partition("|")
        if code != 0 or not ident or not platform:
            raise DockerError(
                f"cannot inspect local Docker daemon: {(err or out).strip()[:200]}"
            )
        os_name, _, machine = platform.partition("/")
        norm_platform = f"{os_name}/{_ARCH_MAP.get(machine, machine)}"

        code, img_out, img_err = await self.docker.run(
            "image", "inspect", "--format", "{{.Id}}", self.base_ref
        )
        base_id = img_out.strip()
        if code != 0 or not base_id.startswith("sha256:"):
            raise DockerError(
                f"base image {self.base_ref} is not present on local Docker daemon: "
                f"{(img_err or img_out).strip()[:200]}"
            )
        return HostRuntimeInfo(
            host_id=ident,
            platform=norm_platform,
            base_id=base_id,
            run_as=self.run_as,
        )

    async def _hold(self, task: ClaimedTask, error: str) -> None:
        with contextlib.suppress(ArgusError, httpx.HTTPError):
            await self.client.runtime_hold(
                HoldRequest(
                    task_id=task.id,
                    attempt=task.attempt,
                    error=error[:1500],
                )
            )

    async def hold(self, task: ClaimedTask, error: str) -> None:
        """Hold the task durably (`runtime_failed`) before any model work starts."""
        await self._hold(task, error)

    async def prepare(self, task: ClaimedTask) -> RuntimeOutcome:
        """Resolve the image for `task`. `held=True` means the claim is ended and no
        container or model turn may start."""
        try:
            info = await self.host_info()
            selection = await self.client.runtime_prepare(
                PrepareRequest(
                    task_id=task.id,
                    attempt=task.attempt,
                    host_id=info.host_id,
                    run_as=info.run_as,
                    base_ref=self.base_ref,
                    base_id=info.base_id,
                    platform=info.platform,
                )
            )
        except ArgusError as err:
            if err.claim_lost or err.code == "runtime_base_not_allowed":
                log.warning(
                    "project runtime prepare stopped (%s): %s", err.code, err.message
                )
                return RuntimeOutcome(image=self.base_ref, held=True)
            if err.status == 404:
                log.warning(
                    "Argus has no project runtime API; running on base image %s",
                    self.base_ref,
                )
                return RuntimeOutcome(image=self.base_ref)
            log.error("project runtime prepare failed; holding task: %s", err)
            await self._hold(task, f"project runtime could not be prepared: {err}")
            return RuntimeOutcome(image=self.base_ref, held=True)
        except DockerError as err:
            log.error("Docker inspection for project runtime failed; holding: %s", err)
            await self._hold(task, f"project runtime host check failed: {err}")
            return RuntimeOutcome(image=self.base_ref, held=True)

        if selection.state == "disabled":
            log.info(
                "project runtime disabled on Argus (%s); running on base image %s",
                selection.reason,
                self.base_ref,
            )
            return RuntimeOutcome(image=self.base_ref)

        if selection.state != "ready" or selection.image is None:
            log.info(
                "task held until project runtime is ready (state=%s, reason=%s)",
                selection.state,
                selection.reason,
            )
            return RuntimeOutcome(image=self.base_ref, selection=selection, held=True)

        log.info(
            "project runtime ready (project=%s, image=%s)",
            selection.project,
            selection.image.ref,
        )
        return RuntimeOutcome(image=selection.image.ref, selection=selection)

    async def verify_used(
        self, task: ClaimedTask, container: str, selection: Selection | None
    ) -> bool:
        """Confirm the started container actually runs the selected image id."""
        if selection is None or selection.image is None:
            return True
        try:
            code, out, err = await self.docker.run(
                "inspect", "--format", "{{.Image}}", container
            )
        except DockerError as failed:
            code, out, err = 1, "", str(failed)
        image_id = out.strip()
        if code != 0 or not image_id.startswith("sha256:"):
            log.error(
                "could not inspect container %s image id: %s",
                container,
                (err or out).strip()[:200],
            )
            await self._hold(
                task,
                f"could not verify running container image for {container}: "
                f"{(err or out).strip()[:200]}",
            )
            return False
        matches = image_id == selection.image.id
        if not matches:
            log.error(
                "container %s ran image %s instead of selected %s",
                container,
                image_id,
                selection.image.id,
            )
        try:
            res = await self.client.runtime_used(
                UsedRequest(
                    task_id=task.id,
                    attempt=task.attempt,
                    container=container,
                    image_id=image_id,
                )
            )
        except (ArgusError, httpx.HTTPError) as err:
            log.warning("could not report runtime image in use: %s", err)
            if isinstance(err, ArgusError) and (
                err.claim_lost or err.code == "runtime_image_mismatch"
            ):
                return False  # not this worker's task any more, or Argus holds it
            unanswered = not isinstance(err, ArgusError) or (
                err.status >= 500 or err.status in (408, 425, 429)
            )
            if matches and unanswered:
                return True  # the right image: only its record is missing
            await self._hold(
                task,
                f"session container runs image {image_id}, selected "
                f"{selection.image.id}: {err}",
            )
            return False
        return matches and res.verified
