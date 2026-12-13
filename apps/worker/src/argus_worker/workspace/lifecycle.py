"""The workspace steps around one attempt: prepare before it, checkpoint after it.

Port of `workspacePreflight`, `checkpointAfterAttempt` and `reportCheckpoint` in
`integrations/nanoclaw/argus.ts`, plugged into the loop as `AttemptHooks`. Every
report here is best effort: the attempt's outcome never depends on it, and the
checkpoint step runs after the claim ended as well.
"""

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Sequence

from argus_core.tasks import ClaimedTask, PriorWorkspace

from argus_worker.api_client import ArgusClient
from argus_worker.loop import Refusal
from argus_worker.workspace.checkout import (
    ExpectedCheckpoint,
    FenceRefusal,
    PreservationProof,
    ReviewedHead,
    WorkspaceReady,
    check_workspace_clean,
    fence_prior_workspaces,
    populate_unborn_workspace,
    prepare_task_workspace,
    review_head_published,
    task_branch,
    task_workspace_path,
)
from argus_worker.workspace.checkpoint import (
    PublicationProof,
    RestoreProof,
    checkpoint_task_workspace,
    default_node_id,
    max_checkpoint_bytes_from_env,
    parse_checkpoint_ref,
    restore_task_workspace,
    supersede_checkpoints,
)
from argus_worker.workspace.git import GitRunner, default_git
from argus_worker.workspace.recovery import restore_if_needed

log = logging.getLogger("argus_worker")

# Re-reads of an unreported earlier checkpoint step before the fence blocks: 35 x 2 s =
# 70 s, beyond the 10-40 s an old worker takes to save its checkpoint after its claim ended.
PRIOR_RECHECKS = 35

# (task, branch) -> the forge's head sha of the task branch, or None when unreadable.
PublishedHead = Callable[[ClaimedTask, str], Awaitable[str | None]]


class WorkspaceLifecycle:
    def __init__(
        self,
        client: ArgusClient,
        *,
        group_dir: str,
        checkpoint_dir: str | None = None,
        recovery_dir: str | None = None,
        node_id: str | None = None,
        prior_recheck_s: float = 2.0,
        published_head: PublishedHead | None = None,
        git: GitRunner = default_git,
    ) -> None:
        self.client = client
        self.group_dir = group_dir
        self.checkpoint_dir = (checkpoint_dir or "").strip() or None
        self.recovery_dir = (recovery_dir or "").strip() or None
        self.node_id = node_id or default_node_id()
        self.prior_recheck_s = prior_recheck_s
        self.published_head = published_head
        self.git = git
        self._prepared: set[str] = set()
        self._published: dict[str, str] = {}
        self.workspace: WorkspaceReady | None = None

    # -- before the attempt -----------------------------------------------------

    async def before_start(self, task: ClaimedTask) -> Refusal | None:
        self.workspace = None
        repository_url = task.project_repository
        if not repository_url:
            return None
        key = f"{task.id}:{task.attempt}"
        refusal, no_work, ready = await self._preflight(task, repository_url)
        if refusal is not None:
            # The server records the refusal's checkpoint step with the block. No report
            # here: the claim is still open, so it would only be refused (`claim_open`);
            # the loop sends the fallback after the block ended the claim.
            fence = refusal.reason.startswith("env_workspace_prior_")
            return Refusal(refusal.reason, refusal.error, no_work and fence)
        self.workspace = ready
        self._prepared.add(key)
        await self._observe_published_head(task)
        return None

    async def _preflight(
        self, task: ClaimedTask, repository_url: str
    ) -> tuple[Refusal | None, bool, WorkspaceReady | None]:
        needs_write = "repository:write" in task.required_capabilities
        group_dir = self.group_dir
        try:
            workspace_path = task_workspace_path(group_dir, task.id)
        except ValueError as err:
            return Refusal("env_workspace_invalid", str(err)), False, None
        existed = await asyncio.to_thread(os.path.lexists, workspace_path)
        restored_work = False
        restore_proof: RestoreProof | None = None
        preservation_proof: PreservationProof | None = None
        expected = parse_checkpoint_ref(
            task.continuation.wip.ref
            if task.continuation and task.continuation.wip
            else None
        )
        if needs_write and self.checkpoint_dir and task.attempt > 1:
            # A retry resumes the previous attempt's unpublished work before anything
            # else touches the workspace; an untrusted checkpoint blocks.
            restored = await self._restore(task, repository_url, expected=expected)
            if not restored.ok:
                return (
                    Refusal(
                        restored.reason or "env_checkpoint_invalid",
                        restored.error or "",
                    ),
                    False,
                    None,
                )
            restore_proof = restored.proof
            if restored.restored:
                restored_work = True
                log.info("Restored checkpointed work: task=%s", task.id)
            if restore_proof is not None:
                p = restore_proof
                log.info(
                    "Restore proof: task=%s checkpoint=%s attempt=%s equivalent=%s"
                    " superseded=%s contained=%s",
                    task.id,
                    p.checkpoint_id,
                    p.manifest_attempt,
                    p.equivalent_attempts,
                    p.superseded_attempts,
                    p.contained_attempts,
                )
        rec = await restore_if_needed(
            self.client,
            task,
            group_dir=group_dir,
            recovery_root=self.recovery_dir,
            workspace_existed=existed,
            restored_from_checkpoint=restored_work,
            git=self.git,
        )
        if rec is not None:
            if not rec.ok:
                return (
                    Refusal(
                        rec.reason or "env_workspace_prior_unavailable", rec.error or ""
                    ),
                    False,
                    None,
                )
            if rec.restored:
                restored_work = True
                preservation_proof = rec.proof
        if needs_write:
            refusal, no_work = await self._fence(
                task,
                repository_url,
                existed=existed,
                restored_work=restored_work,
                restore_proof=restore_proof,
                preservation_proof=preservation_proof,
                expected=expected,
            )
            if refusal is not None:
                return refusal, no_work, None
        prepared = await prepare_task_workspace(
            group_dir=group_dir,
            task_id=task.id,
            repository_url=repository_url,
            git=self.git,
        )
        if not isinstance(prepared, WorkspaceReady):
            return Refusal(prepared.reason, prepared.error), False, None
        # After every restore and fence: only a workspace nothing else filled is
        # still unborn here.
        unfilled = await populate_unborn_workspace(prepared, repository_url, self.git)
        if unfilled is not None:
            return Refusal(unfilled.reason, unfilled.error), False, None
        return None, False, prepared

    async def _restore(
        self,
        task: ClaimedTask,
        repository_url: str,
        *,
        expected: ExpectedCheckpoint | None,
    ):
        return await restore_task_workspace(
            group_dir=self.group_dir,
            store_root=str(self.checkpoint_dir),
            task_id=task.id,
            repository_url=repository_url,
            expected=expected,
            attempt=task.attempt,
            node_id=self.node_id,
            git=self.git,
        )

    async def _fence(
        self,
        task: ClaimedTask,
        repository_url: str,
        *,
        existed: bool,
        restored_work: bool,
        restore_proof: RestoreProof | None,
        preservation_proof: PreservationProof | None,
        expected: ExpectedCheckpoint | None,
    ) -> tuple[Refusal | None, bool]:
        # Work from a later attempt on another instance must be proven absent, whether
        # the workspace exists, was restored or starts empty.
        reviewed = ReviewedHead(
            pr=task.input.get("pr"), head_sha=task.input.get("head_sha")
        )
        published = task.attempt > 1 and await review_head_published(
            group_dir=self.group_dir,
            task_id=task.id,
            repository_url=repository_url,
            reviewed=reviewed,
            git=self.git,
        )

        def fence(prior: Sequence[PriorWorkspace] | None) -> FenceRefusal | None:
            return fence_prior_workspaces(
                attempt=task.attempt,
                self_agent_id=self.client.agent_id,
                prior=prior,
                has_local_work=existed
                or restored_work
                or restore_proof is not None
                or preservation_proof is not None,
                restore_proof=restore_proof,
                preservation_proof=preservation_proof,
                task_id=task.id,
                repository_url=repository_url,
                self_node_id=self.node_id,
                expected_checkpoint=expected,
                published_head=bool(published),
            )

        def saved_key(rows: Sequence[PriorWorkspace] | None) -> str:
            return ",".join(
                str(p.attempt)
                for p in rows or []
                if p.checkpoint_state == "saved"
                and p.owner_agent_id != self.client.agent_id
            )

        fenced = fence(task.prior_workspaces)
        # The old worker saves its checkpoint after its claim ended, so a row can turn
        # `saved` while this claim waits: the restore re-runs once per newly saved set.
        restored_key = saved_key(task.prior_workspaces)
        # An attempt that ended a moment ago (a quota requeue) may not have reported its
        # checkpoint step when this claim arrived: read the rows again before refusing.
        for _ in range(PRIOR_RECHECKS):
            if fenced is None or not fenced.pending:
                break
            await asyncio.sleep(self.prior_recheck_s)
            try:
                rows = [
                    _prior(p)
                    for p in await self.client.prior_workspaces(task.id, task.attempt)
                ]
                key = saved_key(rows)
                if key and key != restored_key and self.checkpoint_dir:
                    restored_key = key
                    restored = await self._restore(
                        task, repository_url, expected=expected
                    )
                    if not restored.ok:
                        return Refusal(
                            restored.reason or "env_checkpoint_invalid",
                            restored.error or "",
                        ), False
                    if restored.proof is not None:
                        restore_proof = restored.proof
                    if restored.restored:
                        restored_work = True
                fenced = fence(rows)
            except Exception as err:
                log.debug("Could not re-read the prior workspaces: %s", err)
        if fenced is None:
            return None, False
        # This attempt changed nothing: no workspace here, one proven equal to the
        # verified checkpoint it restored, or an older one proven clean and fully
        # published. A preservation restore holds work that must still be checkpointed.
        if preservation_proof is not None:
            no_work = False
        elif restore_proof is not None or not existed:
            no_work = True
        else:
            clean = await check_workspace_clean(
                group_dir=self.group_dir,
                task_id=task.id,
                repository_url=repository_url,
                git=self.git,
            )
            no_work = clean.ok and clean.clean
        return Refusal(fenced.reason, fenced.error), no_work

    # -- after the attempt ------------------------------------------------------

    async def after_attempt(self, task: ClaimedTask, *, completed: bool) -> None:
        """Save unpublished work when an uncompleted attempt has a checkpoint store, or
        prove the workspace has nothing to save after every prepared `repository:write`
        attempt, reporting the checkpoint step. Never reports `nothing_to_save`
        without proof, never raises."""
        key = f"{task.id}:{task.attempt}"
        prepared = key in self._prepared
        self._prepared.discard(key)
        proof = self._published.pop(key, None)
        repository_url = task.project_repository
        if not prepared or not repository_url:
            return
        if "repository:write" not in task.required_capabilities:
            return
        started = False
        try:
            await self._report(task, "running")
            started = True
            if self.checkpoint_dir and not completed:
                saved = await checkpoint_task_workspace(
                    group_dir=self.group_dir,
                    store_root=self.checkpoint_dir,
                    task_id=task.id,
                    attempt=task.attempt,
                    repository_url=repository_url,
                    node_id=self.node_id,
                    max_bytes=max_checkpoint_bytes_from_env(),
                    git=self.git,
                )
                if not saved.ok:
                    log.warning("Could not checkpoint the task's work: %s", saved)
                    await self._report(task, "failed", saved.reason)
                elif saved.empty:
                    await self._report(task, "nothing_to_save")
                    if proof:
                        await self._supersede(task, repository_url, proof)
                else:
                    log.info("Checkpointed the task's work: %s", saved.ref)
                    await self._report(task, "saved", saved.ref)
                return
            checked = await check_workspace_clean(
                group_dir=self.group_dir,
                task_id=task.id,
                repository_url=repository_url,
                reviewed=ReviewedHead(
                    pr=task.input.get("pr"), head_sha=task.input.get("head_sha")
                ),
                git=self.git,
            )
            if not checked.ok:
                log.warning("Could not verify the task workspace is clean: %s", checked)
                await self._report(task, "failed", checked.reason)
            elif checked.clean:
                await self._report(task, "nothing_to_save")
            else:
                detail = (
                    "env_checkpoint_unpublished_work"
                    if self.checkpoint_dir
                    else "env_checkpoint_store_missing"
                )
                log.warning(
                    "Task workspace holds unpublished work that was not checkpointed: %s",
                    detail,
                )
                await self._report(task, "failed", detail)
        except Exception as err:
            log.warning("Could not checkpoint the task's work: %s", err)
            if started:
                await self._report(task, "failed", "env_checkpoint_invalid")

    async def _report(
        self, task: ClaimedTask, state: str, detail: str | None = None
    ) -> None:
        try:
            await self.client.report_checkpoint(task.id, task.attempt, state, detail)
        except Exception as err:
            log.warning("Could not report the checkpoint step: %s %s", state, err)

    async def _observe_published_head(self, task: ClaimedTask) -> None:
        """Read where the forge says the task branch points while the claim holds, so a
        later clean save can supersede checkpoints whose work it publishes."""
        if (
            self.published_head is None
            or not self.checkpoint_dir
            or "repository:write" not in task.required_capabilities
        ):
            return
        if not await asyncio.to_thread(
            os.path.lexists, os.path.join(self.checkpoint_dir, task.id)
        ):
            return
        try:
            sha = await self.published_head(task, task_branch(task.id))
        except Exception as err:
            log.debug("Could not read the task branch's published head: %s", err)
            return
        if sha:
            self._published[f"{task.id}:{task.attempt}"] = sha

    async def _supersede(
        self, task: ClaimedTask, repository_url: str, sha: str
    ) -> None:
        try:
            done = await supersede_checkpoints(
                group_dir=self.group_dir,
                store_root=self.checkpoint_dir,
                task_id=task.id,
                attempt=task.attempt,
                repository_url=repository_url,
                published=PublicationProof(
                    repository_url=repository_url,
                    task_id=task.id,
                    branch=task_branch(task.id),
                    sha=sha,
                ),
                node_id=self.node_id,
                git=self.git,
            )
            if not done.ok:
                log.warning("Could not supersede the task's checkpoints: %s", done)
        except Exception as err:
            log.warning("Could not supersede the task's checkpoints: %s", err)


def _prior(raw: object) -> PriorWorkspace:
    return PriorWorkspace.model_validate(raw)
