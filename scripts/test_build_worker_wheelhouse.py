"""The wheelhouse script stamps the release version and names assets as the launcher expects."""

from __future__ import annotations

from pathlib import Path

import pytest
from build_worker_wheelhouse import ROOT, asset_name, build, stamp_version


def test_stamp_version_replaces_only_the_project_version() -> None:
    text = '[project]\nname = "argus-worker"\nversion = "0.1.0"\n\n[tool.x]\nversion = "9"\n'
    out = stamp_version(text, "0.8.0")
    assert 'version = "0.8.0"' in out and 'version = "9"' in out
    with pytest.raises(ValueError, match="no version"):
        stamp_version('[project]\nname = "x"\n', "0.8.0")


def test_asset_name_matches_the_launchers_download() -> None:
    launcher = (ROOT / "deploy" / "argus").read_text()
    assert (
        asset_name("v0.8.0", "arm64") == "argus-worker-wheelhouse-v0.8.0-arm64.tar.gz"
    )
    assert "argus-worker-wheelhouse-$v-$arch.tar.gz" in launcher


@pytest.mark.parametrize(("tag", "arch"), [("0.8.0", "amd64"), ("v0.8.0", "riscv")])
def test_build_refuses_a_bad_tag_or_architecture(
    tag: str, arch: str, tmp_path: Path
) -> None:
    with pytest.raises(SystemExit):
        build(tag, arch, tmp_path)
