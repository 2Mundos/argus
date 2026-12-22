"""The release workflow publishes only a complete release (docs/specs/releases.spec.md 3.9).

`validate` reads the parsed workflow, so the negative cases are mutated copies
of it, never files.
"""

from __future__ import annotations

import copy
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOW = (
    Path(__file__).resolve().parent.parent / ".github" / "workflows" / "release.yaml"
)
PERMISSIONS = {"contents": "write", "packages": "write"}


def needs(jobs: dict[str, Any], name: str) -> set[str]:
    n = jobs[name].get("needs", [])
    return {n} if isinstance(n, str) else set(n)


def ancestors(jobs: dict[str, Any], name: str) -> set[str]:
    seen: set[str] = set()
    todo = list(needs(jobs, name))
    while todo:
        j = todo.pop()
        if j not in seen:
            seen.add(j)
            todo.extend(needs(jobs, j))
    return seen


def steps_with(job: dict[str, Any], text: str) -> list[str]:
    return [
        s.get("name", "") for s in job.get("steps", []) if text in str(s.get("run", ""))
    ]


def validate(wf: dict[str, Any]) -> list[str]:
    """Why this workflow could publish an incomplete release; empty when it cannot."""
    jobs, errs = wf["jobs"], []
    if wf.get("permissions") != PERMISSIONS:
        errs.append("workflow permissions changed")
    for name, job in jobs.items():
        if "permissions" in job and job["permissions"] != PERMISSIONS:
            errs.append(f"{name}: permissions differ from the workflow's")
    for name in (
        "meta",
        "publish",
        "worker-images",
        "worker-manifests",
        "worker-wheelhouse",
        "finalize",
    ):
        if name not in jobs:
            return [*errs, f"missing job {name}"]
    if "meta" not in needs(jobs, "publish"):
        errs.append("publish must need meta")
    if "meta" not in needs(jobs, "worker-images"):
        errs.append("worker-images must need meta")
    if "publish" in needs(jobs, "worker-images"):
        errs.append("worker-images must not wait for publish")
    if "meta" not in needs(jobs, "worker-wheelhouse"):
        errs.append("worker-wheelhouse must need meta")
    if "publish" in needs(jobs, "worker-wheelhouse"):
        errs.append("worker-wheelhouse must not wait for publish")
    if not {"publish", "worker-images"} <= needs(jobs, "worker-manifests"):
        errs.append("worker-manifests must need publish and worker-images")
    if "worker-manifests" not in needs(jobs, "finalize"):
        errs.append("finalize must need worker-manifests")
    if not {
        "meta",
        "publish",
        "worker-images",
        "worker-manifests",
        "worker-wheelhouse",
    } <= ancestors(jobs, "finalize"):
        errs.append("finalize must follow every build job")
    if "worker-wheelhouse" not in needs(jobs, "finalize"):
        errs.append("finalize must need worker-wheelhouse")
    for name, job in jobs.items():
        if name != "finalize":
            if steps_with(job, "gh release create"):
                errs.append(f"{name} creates the GitHub release")
            if steps_with(job, ":latest"):
                errs.append(f"{name} tags latest")
    if not steps_with(jobs["finalize"], "gh release create"):
        errs.append("finalize does not create the release")
    if not steps_with(jobs["finalize"], "--clobber"):
        errs.append("finalize must upload assets with --clobber")
    if not steps_with(jobs["worker-manifests"], "imagetools inspect"):
        errs.append("worker-manifests does not verify the manifests")
    matrix = jobs["worker-images"]["strategy"]["matrix"]["include"]
    if {m["arch"] for m in matrix} != {"amd64", "arm64"}:
        errs.append("worker-images must build amd64 and arm64")
    errs.extend(
        f"worker-manifests {step} omits argus-worker-agent"
        for step in ("imagetools create", "imagetools inspect")
        if not [
            s
            for s in jobs["worker-manifests"]["steps"]
            if step in str(s.get("run", ""))
            and "argus-worker-agent" in str(s.get("run", ""))
        ]
    )
    if not steps_with(jobs["worker-images"], "deploy/worker-agent/build.sh"):
        errs.append("worker-images does not build argus-worker-agent")
    if not [
        s
        for s in jobs["worker-images"]["steps"]
        if "argus-worker-agent" in str(s.get("run", ""))
        and "image.version" in str(s.get("run", ""))
    ]:
        errs.append("argus-worker-agent is not labelled with the version")
    img_runs = "\n".join(str(s.get("run", "")) for s in jobs["worker-images"]["steps"])
    for label, probe_cmd, push_cmd in (
        (
            "argus-worker-agent",
            'deploy/worker-agent/engines/probe-worker-tools.sh "$native:$TAG-$ARCH"',
            'retry docker push "$native:$TAG-$ARCH"',
        ),
    ):
        probe_idx = img_runs.find(probe_cmd)
        push_idx = img_runs.find(push_cmd)
        if probe_idx < 0:
            errs.append(f"worker-images does not probe {label} before push")
        elif push_idx < 0:
            errs.append(f"worker-images does not retry the {label} push")
        elif probe_idx > push_idx:
            errs.append(f"worker-images probes {label} after push")
    publish_runs = "\n".join(str(s.get("run", "")) for s in jobs["publish"]["steps"])
    if "retry docker buildx build" not in publish_runs or "--push" not in publish_runs:
        errs.append("publish does not retry the API image push")
    manifest_runs = "\n".join(
        str(s.get("run", "")) for s in jobs["worker-manifests"]["steps"]
    )
    if "retry docker buildx imagetools create" not in manifest_runs:
        errs.append("worker-manifests does not retry the manifest join")
    all_runs = "\n".join(
        str(s.get("run", "")) for j in jobs.values() for s in j.get("steps", [])
    )
    errs.extend(
        f"release workflow still references retired image {retired}"
        for retired in ("argus-nanoclaw-host", "argus-nanoclaw-agent")
        if retired in all_runs
    )
    if not [
        s
        for s in jobs["finalize"]["steps"]
        if ":latest" in str(s.get("run", ""))
        and "argus-worker-agent" in str(s.get("run", ""))
    ]:
        errs.append("finalize does not promote argus-worker-agent")
    errs.extend(validate_wheelhouse(jobs))
    return errs


def validate_wheelhouse(jobs: dict[str, Any]) -> list[str]:
    """Why a release could go public without the argus-worker wheelhouse per architecture."""
    errs = []
    job, fin = jobs["worker-wheelhouse"], jobs["finalize"]
    matrix = job["strategy"]["matrix"]["include"]
    if {m["arch"] for m in matrix} != {"amd64", "arm64"}:
        errs.append("worker-wheelhouse must build amd64 and arm64")
    if not steps_with(job, "scripts/build_worker_wheelhouse.py"):
        errs.append("worker-wheelhouse does not run the wheelhouse script")
    if not [s for s in job["steps"] if "upload-artifact" in str(s.get("uses", ""))]:
        errs.append("worker-wheelhouse does not hand the tarball to finalize")
    if not [s for s in fin["steps"] if "download-artifact" in str(s.get("uses", ""))]:
        errs.append("finalize does not download the wheelhouses")
    names = [s.get("name", "") for s in fin["steps"]]
    check = [s for s in fin["steps"] if "sha256sum -c" in str(s.get("run", ""))]
    if not check or "argus-worker-wheelhouse-" not in str(check[0]["run"]):
        errs.append("finalize does not verify the wheelhouse checksums")
    else:
        # The check precedes every step that publishes: `latest` and the release.
        publishing = [
            n
            for n, s in zip(names, fin["steps"], strict=True)
            if ":latest" in str(s.get("run", ""))
            or "gh release" in str(s.get("run", ""))
        ]
        if not publishing or fin["steps"].index(check[0]) > names.index(publishing[0]):
            errs.append("finalize verifies the wheelhouses after publishing")
    release = "\n".join(
        str(s.get("run", ""))
        for s in fin["steps"]
        if "gh release" in str(s.get("run", ""))
    )
    errs.extend(
        f"finalize does not attach the wheelhouse {asset} files"
        for asset in ("tar.gz", ".sha256")
        if asset not in release
    )
    return errs


@pytest.fixture
def workflow() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text())


def test_release_workflow_is_ordered_and_least_privilege(
    workflow: dict[str, Any],
) -> None:
    assert validate(workflow) == []


def test_release_workflow_takes_the_tag_and_notes_from_meta(
    workflow: dict[str, Any],
) -> None:
    out = workflow["jobs"]["meta"]["outputs"]
    assert {"tag", "notes", "image", "owner"} <= set(out)


def mutate(wf: dict[str, Any], fn: Any) -> dict[str, Any]:
    wf = copy.deepcopy(wf)
    fn(wf["jobs"])
    return wf


@pytest.mark.parametrize(
    ("fn", "expected"),
    [
        (lambda j: j["worker-images"].pop("needs"), "worker-images must need meta"),
        (
            lambda j: j["worker-images"].update(needs=["meta", "publish"]),
            "worker-images must not wait for publish",
        ),
        (lambda j: j["publish"].pop("needs"), "publish must need meta"),
        (
            lambda j: j["worker-wheelhouse"].update(needs=["meta", "publish"]),
            "worker-wheelhouse must not wait for publish",
        ),
        (
            lambda j: j["worker-manifests"].update(needs=["publish"]),
            "worker-manifests must need publish and worker-images",
        ),
        (
            lambda j: j["finalize"].update(needs=["publish"]),
            "finalize must need worker-manifests",
        ),
        (
            lambda j: j["publish"]["steps"].append({"run": "gh release create $TAG"}),
            "publish creates the GitHub release",
        ),
        (
            lambda j: j["publish"]["steps"].append(
                {"run": 'tags+=(-t "$IMAGE:latest")'}
            ),
            "publish tags latest",
        ),
        (
            lambda j: j["worker-images"]["strategy"]["matrix"].update(
                include=[{"arch": "amd64", "runner": "ubuntu-latest"}]
            ),
            "worker-images must build amd64 and arm64",
        ),
        (
            lambda j: j["finalize"].update(
                steps=[
                    {
                        **s,
                        "run": str(s.get("run", "")).replace("argus-worker-agent", "x"),
                    }
                    for s in j["finalize"]["steps"]
                ]
            ),
            "finalize does not promote argus-worker-agent",
        ),
        (
            lambda j: j["worker-manifests"].update(
                steps=[
                    {
                        **s,
                        "run": str(s.get("run", "")).replace("argus-worker-agent", "x"),
                    }
                    for s in j["worker-manifests"]["steps"]
                ]
            ),
            "worker-manifests imagetools create omits argus-worker-agent",
        ),
        (
            lambda j: j["finalize"].update(
                permissions={
                    "contents": "write",
                    "packages": "write",
                    "id-token": "write",
                }
            ),
            "finalize: permissions differ from the workflow's",
        ),
        (
            lambda j: j.pop("worker-wheelhouse"),
            "missing job worker-wheelhouse",
        ),
        (
            lambda j: j["finalize"].update(needs=["publish", "worker-manifests"]),
            "finalize must need worker-wheelhouse",
        ),
        (
            lambda j: j["worker-wheelhouse"]["strategy"]["matrix"].update(
                include=[{"arch": "amd64", "runner": "ubuntu-latest"}]
            ),
            "worker-wheelhouse must build amd64 and arm64",
        ),
        (
            lambda j: j["finalize"].update(
                steps=[
                    s
                    for s in j["finalize"]["steps"]
                    if "sha256sum -c" not in str(s.get("run", ""))
                ]
            ),
            "finalize does not verify the wheelhouse checksums",
        ),
        (
            lambda j: j["finalize"]["steps"].reverse(),
            "finalize verifies the wheelhouses after publishing",
        ),
        (
            lambda j: j["finalize"].update(
                steps=[
                    {**s, "run": str(s.get("run", "")).replace(".sha256", "")}
                    if "gh release create" in str(s.get("run", ""))
                    else s
                    for s in j["finalize"]["steps"]
                ]
            ),
            "finalize does not attach the wheelhouse .sha256 files",
        ),
        (
            lambda j: j["worker-images"].update(
                steps=[
                    {
                        **s,
                        "run": str(s.get("run", "")).replace(
                            'deploy/worker-agent/engines/probe-worker-tools.sh "$native:$TAG-$ARCH"',
                            "",
                        ),
                    }
                    for s in j["worker-images"]["steps"]
                ]
            ),
            "worker-images does not probe argus-worker-agent before push",
        ),
        (
            lambda j: j["worker-images"].update(
                steps=[
                    {
                        **s,
                        "run": str(s.get("run", "")).replace(
                            'deploy/worker-agent/engines/probe-worker-tools.sh "$native:$TAG-$ARCH"\nretry docker push "$native:$TAG-$ARCH"',
                            'retry docker push "$native:$TAG-$ARCH"\ndeploy/worker-agent/engines/probe-worker-tools.sh "$native:$TAG-$ARCH"',
                        ),
                    }
                    for s in j["worker-images"]["steps"]
                ]
            ),
            "worker-images probes argus-worker-agent after push",
        ),
        (
            lambda j: j["worker-images"].update(
                steps=[
                    {
                        **s,
                        "run": str(s.get("run", "")).replace(
                            'retry docker push "$native:$TAG-$ARCH"',
                            'docker push "$native:$TAG-$ARCH"',
                        ),
                    }
                    for s in j["worker-images"]["steps"]
                ]
            ),
            "worker-images does not retry the argus-worker-agent push",
        ),
        (
            lambda j: j["publish"].update(
                steps=[
                    {
                        **s,
                        "run": str(s.get("run", "")).replace(
                            "retry docker buildx build",
                            "docker buildx build",
                        ),
                    }
                    for s in j["publish"]["steps"]
                ]
            ),
            "publish does not retry the API image push",
        ),
    ],
)
def test_validator_rejects_an_incomplete_ordering(
    workflow: dict[str, Any], fn: Any, expected: str
) -> None:
    assert expected in validate(mutate(workflow, fn))


def test_validator_rejects_widened_workflow_permissions(
    workflow: dict[str, Any],
) -> None:
    workflow["permissions"]["id-token"] = "write"
    assert "workflow permissions changed" in validate(workflow)


def test_registry_retries_back_off_long_enough_for_ghcr(
    workflow: dict[str, Any],
) -> None:
    """GHCR can briefly report a just-uploaded blob as unknown."""
    runs = [
        str(step.get("run", ""))
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if "retry() {" in str(step.get("run", ""))
    ]
    assert runs
    for run in runs:
        match = re.search(r"^retry\(\) \{\n.*?^\}$", run, re.M | re.S)
        assert match, "retry helper not found"
        script = (
            match.group(0)
            + """
sleep() { printf 'sleep %s\\n' "$1"; }
calls=0
flaky() { calls=$((calls + 1)); [ "$calls" -ge 4 ]; }
retry flaky
"""
        )
        done = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False
        )
        assert done.returncode == 0, done.stderr
        assert done.stdout.splitlines() == ["sleep 30", "sleep 60", "sleep 90"]
