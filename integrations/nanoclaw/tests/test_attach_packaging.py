"""`argus-task attach` and `knowledge write` packaging seam (task-helpers spec 3.10, 3.11).

The worker half is part of argus-task.mjs (already installed, copied into the tools layer
and the project image). The host halves, argus-attach-relay.ts and argus-knowledge-relay.ts
(over argus-spool-relay.ts), must be installed into the NanoClaw checkout, both halves must
agree on the bridge file names, and the guidance the worker is given must name the command
and the order (before COMPLETE).
"""

import re
from pathlib import Path

import pytest

NANOCLAW = Path(__file__).resolve().parents[1]
WORKER_ENGINES = (
    Path(__file__).resolve().parents[3] / "deploy" / "worker-agent" / "engines"
)
TOOLS = Path(__file__).resolve().parents[3] / "packages" / "worker-tools"
CLI = (TOOLS / "argus-task.mjs").read_text()
RELAYS = {
    "ATTACH": NANOCLAW / "argus-attach-relay.ts",
    "KNOWLEDGE": NANOCLAW / "argus-knowledge-relay.ts",
}


def _consts(source: str, prefix: str) -> dict[str, str]:
    pattern = rf'const ({prefix}_[A-Z_]+)\s*=\s*"([^"]+)"'
    return dict(re.findall(pattern, source))


@pytest.mark.parametrize(
    "name",
    ["argus-spool-relay.ts", "argus-attach-relay.ts", "argus-knowledge-relay.ts"],
)
def test_relay_is_installed_into_the_checkout(name: str) -> None:
    install = (NANOCLAW / "install.sh").read_text()
    assert f'cp "$here/{name}" "$target/src/channels/{name}"' in install


@pytest.mark.parametrize("prefix", ["ATTACH", "KNOWLEDGE"])
def test_cli_and_relay_agree_on_the_bridge_files(prefix: str) -> None:
    cli, relay = _consts(CLI, prefix), _consts(RELAYS[prefix].read_text(), prefix)
    for suffix in (
        "REQUESTS_FILE",
        "RECEIPTS_FILE",
        "STATUS_FILE",
        "SPOOL_DIR",
        "CAPABILITY",
    ):
        assert cli[f"{prefix}_{suffix}"] == relay[f"{prefix}_{suffix}"], suffix
    assert cli[f"{prefix}_CAPABILITY"]


def test_cli_and_attach_relay_agree_on_the_roles() -> None:
    roles = re.compile(r"ATTACH_ROLES\s*=\s*\[([^\]]+)\]")
    assert roles.search(CLI).group(1) == roles.search(
        RELAYS["ATTACH"].read_text()
    ).group(1)


def test_cli_ships_in_every_image_path() -> None:
    assert (TOOLS / "argus-task.mjs").exists()
    layer = (WORKER_ENGINES / "Dockerfile.tools-layer").read_text()
    assert "COPY --chmod=0755 argus-task.mjs /usr/local/bin/argus-task" in layer
    assert (
        'cp "$tools/argus-task.mjs"'
        in (WORKER_ENGINES / "build-project-image.sh").read_text()
    )
    assert (
        'task_src="$tools/argus-task.mjs"'
        in (WORKER_ENGINES / "install-gitea-api.sh").read_text()
    )


def test_worker_guidance_names_the_command_and_the_order() -> None:
    source = (NANOCLAW / "argus.ts").read_text()
    start = source.index("export const ATTACH_GUIDANCE")
    block = source[start : source.index("];", start)]
    assert "argus-task attach" in block
    assert "BEFORE" in block and "COMPLETE" in block
    assert "receipt" in block
    assert "send_file" in block


def test_worker_guidance_names_the_knowledge_command_and_the_order() -> None:
    source = (NANOCLAW / "argus.ts").read_text()
    start = source.index("export const KNOWLEDGE_GUIDANCE")
    block = source[start : source.index("];", start)]
    assert "argus-task knowledge write" in block
    assert "BEFORE" in block and "COMPLETE" in block
    # The deliverable hint names the same command.
    rules = source[source.index("const DELIVERABLE_RULES") :][:1500]
    assert "argus-task knowledge write" in rules
