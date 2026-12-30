"""The host side of one attempt's container: its scratch and cache directories, the record
of its launch, and their removal once docker proves the container stopped.

`Worker` asks for directories, reports what became of the container, and calls `finish`.
Everything that decides whether a directory may be touched lives here (dependency-cache
spec 3.3, 3.6, 3.7 and 3.9): launch records, quarantine, and the fence around a re-own helper.
"""

import asyncio
import contextlib
import logging
import re
import sys
import threading
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from argus_core.logging import log_span
from argus_core.runtime import Selection
from argus_core.tasks import ClaimedTask

from argus_worker.config import WorkerSettings
from argus_worker.launch_write import join_durable_write
from argus_worker.runner import (
    INSTANCE_LABEL,
    ContainerRunner,
    ContainerSpec,
    DockerError,
    LaunchRefused,
    Mount,
)
from argus_worker.workspace.depcache import DepCache, DepScope, Prepared, StoreUntrusted
from argus_worker.workspace.depprep import DepPrep, PreparedEco, PrepFailure

log = logging.getLogger("argus_worker")

_REOWN_ROUNDS = 3
_LEFTOVER_KEY = "leftover"
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_FENCE_HEX = re.compile(r"[0-9a-f]{32}")
_REOWN_TIMEOUT_S = 30
_REOWN_CREATE_TIMEOUT_S = 20
_REOWN_SETTLE_TIMEOUT_S = 20
_REOWN_REMOVE_TIMEOUT_S = 10
_LAUNCH_REAP_TIMEOUT_S = 60
_LAUNCH_STOP_TIMEOUT_S = 30
_DISCARD_TIMEOUT_S = 10
_SCRUB_LABEL = "argus.scrub"
_REOWN_MOUNT = "/attempt"


class ScrubUnsettled(TimeoutError):
    """A helper creation whose outcome is unknown: the docker client was abandoned
    before it answered, and nothing proves the daemon will not still create it."""


def _create_settled(result: tuple[int, str, str]) -> bool:
    """Whether a `docker create` answer proves the creation is over: the daemon made
    the container (an id on stdout, exit 0: it is then found and removed by its
    label) or rejected the request with its own error response. Any other exit (a
    lost connection, a client error, an unrecognised failure) says nothing about
    whether the daemon will still create it."""
    code, out, err = result
    if code == 0:
        return bool(out.strip())
    return "error response from daemon" in err.lower()


@dataclass
class ScrubState:
    """Two independent facts about one helper. `settled`: its creation is known (its
    docker client answered, or a container carrying its token was observed); unsettled
    means the daemon may still create it later. `removed`: a removal pass completed and
    a re-query showed no container of the token. The fence around the attempt may be
    lifted only when both hold; a helper that may still mount the tree keeps it."""

    settled: bool = False
    removed: bool = False


class AttemptDirs:
    def __init__(
        self,
        settings: WorkerSettings,
        runner: ContainerRunner,
        dep_cache: DepCache | None = None,
        dep_prep: DepPrep | None = None,
    ) -> None:
        self.settings = settings
        self.runner = runner
        self.dep_cache = dep_cache
        self.dep_prep = dep_prep
        self._cids: dict[str, str] = {}
        # launch tokens whose container this process still owns (start in flight or
        # session running); any other record on disk is resolved by `_reap_launch`
        self._active_launches: set[str] = set()
        self._launch_of: dict[str, str] = {}
        self._unsettled: set[str] = set()  # attempts whose container may still start
        self._last_swept = ""  # quarantine group; the next sweep starts after it

    def created(self, name: str, cid: str) -> None:
        """The container exists, stopped. Until `started`, or until its removal is
        confirmed, a delayed daemon request may still start it and use its mounts."""
        self._cids[name] = cid
        self._unsettled.add(name)

    async def started(self, name: str) -> None:
        self._unsettled.discard(name)
        await self._launch_known(name)

    async def _clear_scratch(self, cache: DepCache) -> None:
        """Remove what an earlier attempt or a crash left under this instance's
        scratch. Only call it once docker reports nothing of this instance alive."""
        scratch = cache.root / "scratch" / self.settings.instance_id
        try:
            await asyncio.to_thread(cache.discard_dir, scratch)  # crash leftover
        except Exception as err:
            # Debris the worker cannot delete must not block every later task:
            # park it in quarantine (the startup orphan reaper already ran).
            log.warning("dependency scratch cleanup failed: %s", err)
            for child in await asyncio.to_thread(
                cache.scratch_children, self.settings.instance_id
            ):
                await self._quarantine(cache, child, _LEFTOVER_KEY)
            await asyncio.to_thread(cache.discard_dir, scratch)

    async def prepare_scratch(self, name: str, *, cleared: bool) -> Path | None:
        """The attempt's disk-backed `TMPDIR` and package caches (dependency-cache spec
        3.9). None keeps them in the container's `/tmp`: never a failed attempt."""
        cache = self.dep_cache
        if cache is None or not self.settings.scratch:
            return None
        try:
            if not cleared:
                if not await self._scratch_is_idle():
                    raise OSError("an earlier container may still use it")
                await self._clear_scratch(cache)
            path = cache.root / "scratch" / self.settings.instance_id / f"{name}-tmp"
            return await asyncio.to_thread(cache.make_session_scratch, path)
        except Exception as err:
            log.warning(
                "session scratch unavailable, temporary files and caches stay in the "
                "container's %s /tmp: %s",
                self.settings.tmpfs_size,
                err,
            )
            return None

    async def prepare_deps(
        self, task: ClaimedTask, name: str, workspace: str | None
    ) -> Prepared | None:
        """The attempt's private dependency cache directory; None leaves installs
        cold. A cache failure never fails the attempt."""
        cache = self.dep_cache
        if cache is None or not cache.blobs or not task.project or workspace is None:
            return None
        scratch = cache.root / "scratch" / self.settings.instance_id
        scope = DepScope(task.project, str(task.prompt_trust))
        if not await self._scratch_is_idle():
            return None  # cold install; nothing under scratch is touched
        try:
            await self._clear_scratch(cache)
            deps = await asyncio.to_thread(
                cache.prepare, scope, Path(workspace), scratch / name
            )
        except Exception as err:
            log.warning("dependency cache unavailable: %s", err)
            return None
        r = deps.report
        log.info(
            "dependency cache: %d hit(s), %d miss(es), %d integrity failure(s), %d bytes",
            len(r.hits),
            len(r.misses),
            len(r.integrity_failures),
            r.bytes,
        )
        return deps

    async def _finish_deps(
        self, deps: Prepared | None, workspace: str | None, key: str
    ) -> None:
        cache = self.dep_cache
        if cache is None or deps is None:
            return
        try:
            done = await asyncio.to_thread(
                cache.harvest, deps, Path(workspace) if workspace else None
            )
            log.info(
                "dependency cache: admitted %d blob(s) (%d bytes), evicted %d",
                done.admitted,
                done.admitted_bytes,
                done.evicted,
            )
        except Exception as err:
            log.warning("dependency cache harvest failed: %s", err)
        finally:
            await self._finish_dirs([deps.dir], key, stopped=True)

    async def prepare_ecosystems(
        self,
        task: ClaimedTask,
        name: str,
        workspace: str | None,
        selection: Selection | None,
    ) -> tuple[list[PreparedEco], PrepFailure | None]:
        """Host-prepared ecosystems (dependency-cache spec 3.6) for the declared
        selection. Returns the prepared copies and the first required failure,
        if any; optional failures are logged and leave the install cold."""
        prep, cache = self.dep_prep, self.dep_cache
        if (
            prep is None
            or cache is None
            or workspace is None
            or selection is None
            or not selection.ecosystems
        ):
            return [], None
        if not await self._scratch_is_idle():
            required = next((e for e in selection.ecosystems if e.required), None)
            if required is None:
                return [], None
            return [], PrepFailure(
                required,
                "an earlier container of this worker may still be running; "
                "its dependency directories are left untouched",
            )
        if selection.state != "ready" or selection.image is None:
            required = next((e for e in selection.ecosystems if e.required), None)
            if required is None:
                return [], None
            return [], PrepFailure(
                required, "the project runtime image is not ready to prepare it"
            )
        scope = DepScope(task.project, str(task.prompt_trust))
        scratch = cache.root / "scratch" / self.settings.instance_id / f"{name}-preps"
        async with log_span(log, "dep_prep"):
            outcome = await prep.prepare(
                scope=scope,
                workspace=Path(workspace),
                image=selection.image.ref,
                image_id=selection.image.id,
                ecosystems=selection.ecosystems,
                scratch=scratch,
            )
        required = next((f for f in outcome.failures if f.required), None)
        return outcome.prepared, required

    async def finish(
        self,
        name: str,
        deps: Prepared | None,
        preps: Sequence[PreparedEco],
        workspace: str | None,
        scratch: Path | None = None,
    ) -> None:
        """Dispose of the attempt's cache directories after its container is gone.

        Destructive steps run only once docker confirms the container stopped; when
        that cannot be confirmed the directories are moved to quarantine untouched.
        Never raises (cancellation aside): teardown and lease release already happened.
        """
        if self.dep_cache is None:
            return
        stopped = False
        cid = self._cids.pop(name, None)
        token = self._launch_of.pop(name, None)
        unsettled = name in self._unsettled
        self._unsettled.discard(name)
        if token is not None:
            # Teardown relinquishes the token even when create returned no ID.
            # Its durable record must remain visible to the recovery sweep.
            self._active_launches.discard(token)
        # A stopped container with a start request in flight is not safe to sweep
        # by ID. The leftover group also requires all launch records to be resolved.
        key = _LEFTOVER_KEY if unsettled else cid or _LEFTOVER_KEY
        try:
            # a launch that gave no id may still produce a container: the absence of
            # its name proves nothing, so only a known id can confirm a stop
            stopped = (
                (cid is not None or token is None) and not unsettled
            ) and await self.runner.confirm_stopped(name, container_id=cid)
            if not stopped:
                log.warning("container %s is not confirmed stopped; quarantining", name)
            dirs = [got.attempt_dir for got in preps]
            await self._finish_dirs([*dirs, scratch] if scratch else dirs, key, stopped)
        finally:
            if stopped:
                await self._finish_deps(deps, workspace, key)
            elif deps is not None:
                await self._quarantine(self.dep_cache, deps.dir, key)
        await self._sweep_quarantine(skip=key)

    async def _quarantine(self, cache: DepCache, path: Path, key: str) -> None:
        try:
            await asyncio.to_thread(cache.quarantine_attempt, path, key)
        except Exception as err:
            log.warning("quarantine of %s failed: %s", path, err)

    async def _finish_dirs(self, dirs: Sequence[Path], key: str, stopped: bool) -> None:
        cache = self.dep_cache
        if cache is None:
            return
        for path in dirs:
            if not stopped:
                await self._quarantine(cache, path, key)
                continue
            try:
                await self._discard_attempt(cache, path, key)
            except Exception as err:
                log.warning("attempt directory cleanup failed for %s: %s", path, err)
                await self._quarantine(cache, path, key)

    async def _discard_attempt(
        self, cache: DepCache, attempt_dir: Path, key: str, *, quarantine: bool = True
    ) -> None:
        """Host-side removal. Entries another uid left unreadable are first
        re-permissioned by a bounded one-shot container of the operator's own agent
        image (never the project image) running as that uid. Before each helper is
        created the attempt is fenced by one atomic rename into quarantine (the fence
        is part of the entry's name), so a creation that ends unsettled leaves the
        attempt protected without any further write; if the fence cannot be made no
        helper is created at all. The fence is lifted only once the creation is
        settled."""
        path = attempt_dir
        moved = path.relative_to(cache.root).parts[0] == "quarantine"
        for _ in range(_REOWN_ROUNDS):
            owners = await asyncio.to_thread(cache.discard_attempt, path)
            if not owners:
                if moved:
                    await asyncio.to_thread(
                        cache.drop_quarantine_key, self.settings.instance_id, key
                    )
                return
            for uid, gid in sorted(owners):
                token = uuid.uuid4().hex
                path = await asyncio.to_thread(cache.fence_begin, path, key, token)
                moved = True
                state = ScrubState()
                stuck = False
                try:
                    source = await asyncio.to_thread(cache.attempt_mount_source, path)
                    await self._reown_attempt(source, uid, gid, token, state)
                except ScrubUnsettled:
                    return  # fenced by name: nothing may touch it until observed
                finally:
                    if state.settled and state.removed:
                        try:
                            path = await asyncio.to_thread(cache.fence_end, path, token)
                        except OSError as err:
                            log.warning("scrub fence stays on %s: %s", path, err)
                            stuck = True
                if stuck:
                    return
        left = await asyncio.to_thread(cache.discard_attempt, path)
        if left and not moved and quarantine:
            await self._quarantine(cache, path, key)

    async def _sweep_quarantine(self, skip: str = "") -> None:
        """Retry one quarantined container group, only if its container is gone and
        no entry of it is fenced by an unsettled helper creation. Each sweep starts
        after the group the last one looked at, so a group that stays (or fails) does
        not keep the others waiting. Only `finish` calls this, once per
        attempt; it looks at up to 20 groups and stops after the first that made
        progress, so a backlog drains over attempts without one teardown holding
        the loop."""
        cache = self.dep_cache
        if cache is None:
            return
        instance = self.settings.instance_id
        try:
            keys = await asyncio.to_thread(cache.quarantine_keys, instance)
            keys.sort(key=lambda k: (k <= self._last_swept, k))
            for key in keys[:20]:
                self._last_swept = key
                if key == skip or not await self._quarantine_owner_gone(key):
                    continue
                entries = await asyncio.to_thread(
                    cache.quarantine_entries, instance, key
                )
                handled = 0
                for entry in entries:
                    released = await self._fence_resolved(cache, entry)
                    if released is None:
                        continue  # still fenced: no mutation of any kind
                    handled += 1
                    try:
                        await self._discard_attempt(
                            cache, released, key, quarantine=False
                        )
                    except Exception as err:
                        log.warning("quarantined %s stays: %s", released, err)
                if entries and not handled:
                    continue  # nothing could progress; look at the next group
                await asyncio.to_thread(cache.drop_quarantine_key, instance, key)
                return
        except Exception as err:
            log.warning("quarantine sweep failed: %s", err)

    async def _fence_resolved(self, cache: DepCache, entry: Path) -> Path | None:
        """The entry's unfenced path, or None while it stays fenced. A fence is lifted
        only by *observing* the late helper container and removing it by id (it is
        never started); the mere absence of the container proves nothing."""
        token = cache.fence_token(entry)
        if token is None:
            return entry
        if not _FENCE_HEX.fullmatch(token):
            return None
        try:
            if not await self._remove_scrub(token):
                return None
            return await asyncio.to_thread(cache.fence_end, entry, token)
        except Exception as err:
            log.warning("scrub fence %s unresolved: %s", token, err)
            return None

    async def validate_mounts(
        self, spec: ContainerSpec, root: str
    ) -> list[Mount] | None:
        """Before anything is launched: no bind source may reach the private store, and
        none may go through a name that is seen to be replaceable before Docker
        resolves it at start, by another user or by a task. Tasks may share this
        worker's uid, so every instance's workspace and every writable mount counts as
        theirs. Returns every mount with its canonical source (compared again once the
        container is created), or None (fail closed) when one is untrusted."""
        cache = self.dep_cache
        if cache is None:
            return []

        writable = [
            self.settings.options.workspaces_root,
            *(m.source for m in spec.mounts if not m.read_only),
        ]

        def check(cache: DepCache) -> list[Mount]:
            return [
                replace(
                    m,
                    source=cache.assert_mount_source(root)
                    if m.source == root
                    else cache.assert_bind_source(m.source, writable),
                )
                for m in spec.mounts
            ]

        try:
            return await asyncio.to_thread(check, cache)
        except OSError as err:
            log.warning("mount source untrusted, nothing started: %s", err)
            return None

    async def launch_begin(
        self, spec: ContainerSpec, protect: bool
    ) -> ContainerSpec | None:
        """Durably record the launch before `docker run` (fail closed: no record, no
        launch). Returns the spec carrying the launch label (unchanged when there is no
        cache or nothing mounted to protect), or None when the record could not be
        written and attempt directories are mounted."""
        cache = self.dep_cache
        if cache is None:
            return spec
        token = uuid.uuid4().hex
        self._active_launches.add(token)
        finished = threading.Event()
        fault: list[BaseException] = []

        def write() -> None:
            try:
                cache.launch_begin(self.settings.instance_id, token)
            except BaseException as exc:
                fault.append(exc)
            finally:
                finished.set()

        writing = asyncio.ensure_future(asyncio.to_thread(write))
        try:
            outcome = await join_durable_write(
                writing,
                finished,
                fault,
                late=lambda: self._drop_launch_before_create(token),
            )
            if outcome.cancelled:
                if outcome.settled and outcome.fault is None:
                    await self._drop_launch_before_create(token)
                raise asyncio.CancelledError
            if outcome.fault:
                err = outcome.fault
                if isinstance(err, OSError):
                    log.warning("container launch not recorded: %s", err)
                    return None if protect else spec
                raise err
            self._launch_of[spec.name] = token
            return replace(spec, launch_token=token)
        finally:
            if spec.name not in self._launch_of:
                self._active_launches.discard(token)

    async def _drop_launch_before_create(self, token: str) -> None:
        """No `docker create`/`run` was issued for this token: drop the record only
        when nothing carrying it is visible."""
        cache = self.dep_cache
        if cache is None:
            return
        try:
            looked = await asyncio.wait_for(
                self.runner.resolve_launch_token(
                    token, call_timeout_s=_REOWN_REMOVE_TIMEOUT_S
                ),
                _REOWN_REMOVE_TIMEOUT_S,
            )
        except Exception as err:
            log.warning(
                "launch %s not settled before create was issued: %s", token, err
            )
            return
        if looked.kind != "absent":
            return
        try:
            await asyncio.to_thread(cache.launch_end, self.settings.instance_id, token)
        except OSError as err:
            log.warning("launch record %s stays: %s", token, err)

    async def discard_created(self, name: str, cid: str) -> None:
        """Remove a container that was created (and perhaps asked to start) but is not
        going to be used, by its exact id, and confirm it gone: a removed container
        cannot start later. The launch record goes only on that confirmation;
        otherwise it stays, the attempt's directories are not cleaned and scratch
        stays blocked until the recovery pass proves the container stopped."""
        try:
            gone = await self.runner.remove_created(
                cid, call_timeout_s=_DISCARD_TIMEOUT_S
            )
        except Exception as err:
            log.warning("created container %s not removed: %s", cid, err)
            gone = False
        if gone:
            await self._launch_known(name)
            self._unsettled.discard(name)
            return
        self._unsettled.add(name)
        token = self._launch_of.get(name)
        if token is not None:
            self._active_launches.discard(token)  # the recovery pass owns it now

    async def _launch_known(self, name: str) -> None:
        """The start returned an id: the record is no longer needed. A record that
        cannot be removed stays (it only ever blocks, never frees, scratch)."""
        cache, token = self.dep_cache, self._launch_of.get(name)
        if cache is None or token is None:
            return
        try:
            await asyncio.to_thread(cache.launch_end, self.settings.instance_id, token)
        except OSError as err:
            log.warning("launch record %s stays: %s", token, err)

    async def launch_unknown(self, name: str, err: BaseException) -> None:
        """`docker run` gave no id. A daemon error response, or a spec refused before
        docker was called, settles it. Otherwise look the container up by its launch
        token: if it exists it is stopped by id (ownership proven) and its id recorded;
        if not, the record stays, scratch stays blocked, and the attempt's directories
        are quarantined untouched. Absence never proves the daemon will not create it."""
        cache, token = self.dep_cache, self._launch_of.get(name)
        if cache is None or token is None:
            return
        if isinstance(err, LaunchRefused) or (
            isinstance(err, ValueError) and not isinstance(err, DockerError)
        ):
            self._active_launches.discard(token)
            self._launch_of.pop(name, None)
            with contextlib.suppress(OSError):
                await asyncio.to_thread(
                    cache.launch_end, self.settings.instance_id, token
                )
            return
        self._active_launches.discard(token)  # from here the resolver owns it
        if (cid := await self._reap_launch(token)) is not None:
            self._cids[name] = cid

    async def _reap_launch(self, token: str) -> str | None:
        """`_reap_launch_unbounded` under one deadline: the whole recovery (lookup,
        stop, confirmation) is cancelled, with its docker clients killed and reaped,
        when it overruns. The launch record then stays and scratch stays blocked."""
        try:
            return await asyncio.wait_for(
                self._reap_launch_unbounded(token), _LAUNCH_REAP_TIMEOUT_S
            )
        except TimeoutError:
            log.warning("launch %s recovery timed out; its record stays", token)
            return None

    async def _reap_launch_unbounded(self, token: str) -> str | None:
        """Find the container of one launch record by its label, stop it by id after
        proving it ours, and drop the record. Returns its id, or None when nothing
        was observed or anything could not be proven (the record then stays)."""
        cache = self.dep_cache
        if cache is None:
            return None
        try:
            looked = await asyncio.wait_for(
                self.runner.resolve_launch_token(
                    token, call_timeout_s=_REOWN_REMOVE_TIMEOUT_S
                ),
                _REOWN_REMOVE_TIMEOUT_S,
            )
        except Exception as err:
            log.warning("launch %s unresolved: %s", token, err)
            return None
        if looked.kind == "unsettled":
            return None
        if looked.kind == "absent":
            # A create request may still arrive at the daemon after this lookup.
            return None
        cid = looked.container_id
        assert cid is not None
        try:
            try:
                await asyncio.wait_for(
                    self.runner.stop(cid, self.settings.stop_grace_s),
                    _LAUNCH_STOP_TIMEOUT_S,
                )  # overrunning cancels (kills, reaps) its docker clients
            except TimeoutError:
                log.warning("stop of launch %s overran; confirming by id", token)
            if not await self.runner.remove_created(
                cid, call_timeout_s=_DISCARD_TIMEOUT_S
            ):
                return None
        except Exception as err:
            log.warning("launch %s unresolved: %s", token, err)
            return None
        try:
            await asyncio.to_thread(cache.launch_end, self.settings.instance_id, token)
        except OSError as err:
            log.warning("launch record %s stays: %s", token, err)
        return cid

    async def _launches_resolved(self) -> bool:
        cache = self.dep_cache
        if cache is None:
            return True
        try:
            tokens = await asyncio.to_thread(
                cache.launch_tokens, self.settings.instance_id
            )
        except StoreUntrusted:
            return True  # an unusable store: nothing in it can be touched, and the
            # steps that need it report the real error
        except OSError:
            return False
        clear = True
        for token in tokens:
            if token in self._active_launches or (
                self.dep_prep is not None and token in self.dep_prep.active_launches
            ):
                continue  # this process's own live session or prep container
            if await self._reap_launch(token) is None:
                clear = False
        return clear

    async def _scratch_is_idle(self) -> bool:
        """True only when docker positively reports no container of this instance that
        could still hold a scratch directory open. This is a fact about docker, not
        about this process, so it survives a failed quarantine, later attempts and a
        worker restart; an unanswered query counts as "not idle"."""
        if not await self._launches_resolved():
            log.warning(
                "dependency scratch left untouched: a container launch is unresolved"
            )
            return False
        live = await self.runner.live_containers()
        if live is None or live:
            log.warning(
                "dependency scratch left untouched: %s",
                "docker did not answer"
                if live is None
                else f"{len(live)} live container(s)",
            )
            return False
        return True

    async def _quarantine_owner_gone(self, key: str) -> bool:
        """A group keyed by an exact container id needs that id proved stopped (by id
        and label, never by name). Any other key (`leftover`, which stands for "no
        known id") is only swept when docker positively reports nothing of this
        instance alive."""
        if _CONTAINER_ID.fullmatch(key):
            return await self.runner.confirm_stopped(
                None, container_id=key, attempts=1, call_timeout_s=5
            )
        return await self._scratch_is_idle()

    async def _reown_attempt(
        self,
        source: str,
        uid: int,
        gid: int,
        token: str | None = None,
        state: ScrubState | None = None,
    ) -> None:
        """`chmod -fR a+rwX` on one mounted attempt directory, as the uid that owns
        the debris, using the operator-configured agent image (not the project
        image). Fixed operand, no network, no capabilities, read-only root.

        The helper is created first and started only once its creation has settled,
        so a cancelled or timed-out step can never leave a `docker run` CLI that
        creates the container later. Whatever happens, every container carrying this
        call's unique `argus.scrub` label is removed by id and confirmed absent
        before returning; nothing else is looked at.
        """
        docker = self.runner.docker
        token = token or uuid.uuid4().hex
        state = state if state is not None else ScrubState()
        create = asyncio.ensure_future(
            docker.run(
                "create",
                "--name",
                f"argus-scrub-{token[:12]}",
                "--label",
                f"{INSTANCE_LABEL}={self.settings.instance_id}",
                "--label",
                f"{_SCRUB_LABEL}={token}",
                "--pull",
                "never",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--pids-limit",
                "64",
                "--memory",
                "128m",
                "--user",
                f"{uid}:{gid}",
                "--entrypoint",
                "chmod",
                "-v",
                f"{source}:{_REOWN_MOUNT}",
                self.settings.options.agent_image,
                "-f",
                "-R",
                "a+rwX",
                _REOWN_MOUNT,
            )
        )
        try:
            try:
                made = await asyncio.wait_for(
                    asyncio.shield(create), _REOWN_CREATE_TIMEOUT_S
                )
            except (TimeoutError, asyncio.CancelledError):
                state.settled = await self._settle(
                    create
                )  # never abandon one in flight
                raise
            state.settled = _create_settled(made)
            if made[0] != 0 or not made[1].strip():
                raise DockerError(f"scrub helper not created: {made[2].strip()[:200]}")
            code, _, err = await asyncio.wait_for(
                docker.run("start", "-a", made[1].strip()), _REOWN_TIMEOUT_S
            )
            if code != 0:  # chmod -f still exits 1 on entries it does not own
                log.debug(
                    "attempt re-own as %s:%s exited %s: %s", uid, gid, code, err[:200]
                )
        finally:
            seen = await asyncio.shield(self._remove_scrub(token))
            state.removed = True  # only reached when removal was confirmed
            state.settled = state.settled or seen
            if not state.settled and not isinstance(
                sys.exc_info()[1], asyncio.CancelledError
            ):
                # The abandoned create may still land: absence proves nothing, and
                # the attempt is already fenced by name. Never start anything.
                raise ScrubUnsettled(f"helper creation {token} is unsettled")

    async def _settle(self, create: asyncio.Future[tuple[int, str, str]]) -> bool:
        """Let a pending creation finish (bounded), then drop its client process.
        True only when the daemon positively answered (`_create_settled`); a client
        that failed, was killed or never answered settles nothing."""
        with contextlib.suppress(Exception):
            await asyncio.wait_for(create, _REOWN_SETTLE_TIMEOUT_S)
        if create.done() and not create.cancelled() and create.exception() is None:
            return _create_settled(create.result())
        if not create.done():
            create.cancel()
            with contextlib.suppress(BaseException):
                await create
        return False

    async def _remove_scrub(self, token: str) -> bool:
        """Remove every helper labelled with `token` and re-check. Returns whether one
        was ever observed (observing it settles the creation; its absence does not)."""
        docker = self.runner.docker
        flt = f"label={_SCRUB_LABEL}={token}"
        seen = False
        for _ in range(3):
            code, out, _ = await asyncio.wait_for(
                docker.run("ps", "-a", "-q", "--no-trunc", "--filter", flt),
                _REOWN_REMOVE_TIMEOUT_S,
            )
            if code != 0:
                continue
            ids = out.split()
            if not ids:
                return seen
            seen = True
            await asyncio.wait_for(
                docker.run("rm", "-f", *ids), _REOWN_REMOVE_TIMEOUT_S
            )
        raise DockerError("scrub helper could not be confirmed absent")
