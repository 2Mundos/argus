#!/usr/bin/env python3
"""Cut a release: notes through a pull request, then tag the merged commit.

See docs/specs/releases.spec.md. Standard library only, like validate_docs.py.
"""

import argparse
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BRANCH = "main"
REMOTE = "origin"
NOTES_DIR = "docs/releases"
MIGRATIONS = "apps/api/src/argus_api/db/migrations"
SPECS = "docs/specs"
REPO_URL = "https://github.com/2Mundos/argus"
TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
NOTES_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}\.(v\d+-\d+-\d+)\.ref\.md$")
PR_MERGE = re.compile(
    r"^Merge pull request '(?P<title>.+)' \(#(?P<pr>\d+)\) from "
)  # Gitea
GH_MERGE = re.compile(
    r"^Merge pull request #(?P<pr>\d+) from "
)  # GitHub: title is the body
CONVENTIONAL = re.compile(
    r"^(?P<type>[a-z]+)(?:\((?P<scope>[^)]+)\))?(?P<bang>!)?:\s+(?P<desc>.+)$", re.I
)
BREAKING = re.compile(r"^BREAKING[ -]CHANGE:", re.M)
ALIASES = {"feature": "feat", "hotfix": "fix"}
SECTIONS = [("Features", "feat"), ("Fixes", "fix"), ("Maintenance", None)]

Version = tuple[int, int, int]


class ReleaseError(Exception):
    pass


@dataclass(frozen=True)
class Prepared:
    tag: str
    branch: str
    pr: int


@dataclass(frozen=True)
class Change:
    sha: str
    type: str  # Conventional Commit type, "" when the subject has none
    text: str  # "scope: description", or the subject as written
    pr: int | None
    breaking: bool

    def line(self) -> str:
        pr = f" (#{self.pr})" if self.pr else ""
        return f"- {self.text}{pr} (`{self.sha[:12]}`)"


def parse(sha: str, subject: str, body: str) -> Change | None:
    """One log entry; None for merges that are not PR merges."""
    pr = None
    if m := PR_MERGE.match(subject):
        subject, pr = m["title"], int(m["pr"])
    elif (m := GH_MERGE.match(subject)) and body.strip():
        subject, _, body = body.strip().partition("\n")
        pr = int(m["pr"])
    elif subject.startswith("Merge "):
        return None
    c = CONVENTIONAL.match(subject)
    if c is None:
        return Change(sha, "", subject, pr, bool(BREAKING.search(body)))
    kind = c["type"].lower()
    text = f"{c['scope']}: {c['desc']}" if c["scope"] else c["desc"]
    breaking = bool(c["bang"]) or bool(BREAKING.search(body))
    return Change(sha, ALIASES.get(kind, kind), text, pr, breaking)


def next_version(prev: Version, changes: list[Change], breaking: bool) -> Version:
    major, minor, patch = prev
    if breaking and major > 0:
        return (major + 1, 0, 0)
    if breaking or any(c.type == "feat" for c in changes):
        return (major, minor + 1, 0)
    return (major, minor, patch + 1)


def fmt(v: Version) -> str:
    return "v{}.{}.{}".format(*v)


def render(
    tag: str,
    date: str,
    prev: str | None,
    rng: str,
    changes: list[Change],
    breaking: list[Change],
    migrations: list[str],
    specs: list[str],
) -> str:
    out = [
        f"# {tag}",
        "",
        f"- Date: {date}",
        f"- Previous release: {prev or 'none'}",
        f"- Range: `{rng}`",
        "",
        "## Upgrading",
        "",
    ]
    if prev is None:
        out.append("First release.")
    elif migrations:
        names = ", ".join(f"`{m}`" for m in migrations)
        out += [
            f"Schema migrations: {names}. Argus applies them on start, after which",
            "an older build refuses the database. Back up the database (or confirm",
            "the Litestream replica is current) before upgrading; rolling back means",
            "restoring that backup and running the previous image.",
        ]
    else:
        out.append("No schema migrations: rolling back to the previous image is safe.")
    if specs:
        out += ["", "Specs added or changed:", ""]
        # The notes are also the GitHub release body, where relative links 404.
        out += [f"- [`{s}`]({REPO_URL}/blob/{tag}/{SPECS}/{s})" for s in specs]
    if breaking:
        out += ["", "## Breaking changes", ""] + [c.line() for c in breaking]
    for title, kind in SECTIONS:
        known = {k for _, k in SECTIONS if k}
        picked = [
            c
            for c in changes
            if c.type == kind or (kind is None and c.type not in known)
        ]
        if picked:
            out += ["", f"## {title}", ""] + [c.line() for c in picked]
    return "\n".join(out) + "\n"


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root

    def git(self, *args: str, check: bool = True) -> str:
        r = subprocess.run(
            ["git", *args], cwd=self.root, capture_output=True, text=True, check=False
        )
        if check and r.returncode:
            raise ReleaseError(f"git {' '.join(args)}: {r.stderr.strip()}")
        # rstrip("\n"), not strip(): str.strip() eats the \x1e/\x1f separators.
        return r.stdout.rstrip("\n") if r.returncode == 0 else ""

    def log(self, rng: str, *opts: str) -> list[tuple[str, str, str]]:
        raw = self.git("log", *opts, "--format=%H%x1f%s%x1f%b%x1e", rng)
        entries = (e.strip("\n").split("\x1f") for e in raw.split("\x1e"))
        return [(e[0], e[1], e[2]) for e in entries if len(e) == 3]

    def added(self, prev: str, path: str, filt: str) -> list[str]:
        names = self.git("diff", "--name-only", f"--diff-filter={filt}", prev, "HEAD")
        return sorted(
            Path(n).name for n in names.splitlines() if n.startswith(path + "/")
        )


def sync_main(a: argparse.Namespace, repo: Repo) -> None:
    branch = repo.git("branch", "--show-current")
    if branch != BRANCH:
        raise ReleaseError(
            f"releases are cut from {BRANCH} (on {branch or 'detached HEAD'})"
        )
    if not a.dry_run and repo.git("status", "--porcelain"):
        raise ReleaseError("worktree has uncommitted changes")
    if not a.no_fetch:
        repo.git("fetch", "--quiet", "--tags", REMOTE, BRANCH)
        if repo.git("rev-parse", "HEAD") != repo.git("rev-parse", f"{REMOTE}/{BRANCH}"):
            msg = f"HEAD differs from {REMOTE}/{BRANCH}; pull first"
            if not a.dry_run:
                raise ReleaseError(msg)
            print(f"warning: {msg}", file=sys.stderr)


def published_tags(repo: Repo) -> set[str]:
    raw = repo.git("ls-remote", "--tags", "--refs", REMOTE, "refs/tags/v*")
    return {
        line.rsplit("refs/tags/", 1)[1]
        for line in raw.splitlines()
        if "refs/tags/" in line
    }


def note_tag(path: str) -> str | None:
    m = NOTES_NAME.match(Path(path).name)
    return m[1].replace("-", ".") if m else None


def as_version(tag: str) -> Version | None:
    m = TAG.match(tag)
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def notes_on_main(repo: Repo) -> list[str]:
    raw = repo.git("ls-tree", "--name-only", f"{REMOTE}/{BRANCH}", f"{NOTES_DIR}/")
    return sorted(n for n in raw.splitlines() if n.endswith(".ref.md"))


def untagged_notes(repo: Repo) -> list[tuple[str, str]]:
    published = published_tags(repo)
    pending = [
        (tag, path)
        for path in notes_on_main(repo)
        if (tag := note_tag(path)) and tag not in published
    ]
    newest = max(
        (v for tag in published if (v := as_version(tag)) is not None), default=None
    )
    if newest is None:
        return pending
    return [
        (tag, path)
        for tag, path in pending
        if (v := as_version(tag)) is not None and v > newest
    ]


def notes_for(repo: Repo, tag: str) -> str:
    matches = [path for path in notes_on_main(repo) if note_tag(path) == tag]
    if len(matches) != 1:
        raise ReleaseError(f"no merged notes for {tag} in {NOTES_DIR}")
    return matches[0]


def open_pr(repo: Repo, branch: str, tag: str) -> int:
    cmd = [
        "gh",
        "pr",
        "create",
        "--base",
        BRANCH,
        "--head",
        branch,
        "--title",
        f"docs(release): {tag}",
        "--body",
        f"Release notes for {tag}.",
    ]
    if shutil.which("gh") is None:
        print("Open the pull request with: " + " ".join(cmd))
        return 0
    r = subprocess.run(cmd, cwd=repo.root, capture_output=True, text=True)
    if r.returncode:
        raise ReleaseError(
            f"gh pr create: {r.stderr.strip() or r.stdout.strip()}; the branch is"
            f" pushed, open the PR with: {' '.join(cmd)}"
        )
    url = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    print(f"Opened {url}; after it is squash-merged run make release ARGS=--tag")
    m = re.search(r"/pull/(\d+)", url)
    return int(m[1]) if m else 0


def prepare(a: argparse.Namespace, repo: Repo) -> Prepared:
    sync_main(a, repo)
    pending = untagged_notes(repo)
    if pending:
        tag, _ = pending[0]
        raise ReleaseError(
            f"{tag} notes are merged but not tagged; run make release ARGS=--tag"
        )

    tags = repo.git("tag", "--merged", "HEAD", "--sort=-v:refname").splitlines()
    prev = next((t for t in tags if TAG.match(t)), None)
    rng = f"{prev}..HEAD" if prev else "HEAD"
    changes = [
        c for e in repo.log(rng, "--first-parent", "--reverse") if (c := parse(*e))
    ]
    if not changes:
        raise ReleaseError(f"nothing to release in {rng}")
    breaking = [
        c for e in repo.log(rng, "--reverse") if (c := parse(*e)) and c.breaking
    ]

    if a.version:
        if not TAG.match(a.version):
            raise ReleaseError("--version must look like vX.Y.Z")
        tag = a.version
    else:
        m = TAG.match(prev) if prev else None
        base: Version = (int(m[1]), int(m[2]), int(m[3])) if m else (0, 0, 0)
        tag = fmt(next_version(base, changes, bool(breaking)))
    if tag in published_tags(repo):
        raise ReleaseError(f"tag {tag} already exists on {REMOTE}")

    migrations = repo.added(prev, MIGRATIONS, "A") if prev else []
    specs = repo.added(prev, SPECS, "AM") if prev else []
    head = repo.git("rev-parse", "--short=12", "HEAD")
    notes = render(
        tag,
        a.date,
        prev,
        f"{prev}..{head}" if prev else head,
        changes,
        breaking,
        migrations,
        specs,
    )
    path = f"{NOTES_DIR}/{a.date}.{tag.replace('.', '-')}.ref.md"
    branch = f"release/{tag}"
    if repo.git(
        "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False
    ):
        raise ReleaseError(f"branch {branch} already exists")
    if repo.git("ls-remote", "--heads", REMOTE, branch):
        raise ReleaseError(f"branch {branch} already exists on {REMOTE}")
    if a.dry_run:
        print(f"{path}\n\n{notes}", end="")
        return Prepared(tag, branch, 0)

    repo.git("switch", "--quiet", "-c", branch)
    try:
        (repo.root / NOTES_DIR).mkdir(parents=True, exist_ok=True)
        (repo.root / path).write_text(notes)
        repo.git("add", path)
        repo.git("commit", "--quiet", "-m", f"docs(release): {tag}")
        repo.git("push", "--quiet", "-u", REMOTE, branch)
    finally:
        repo.git("switch", "--quiet", BRANCH)
    print(f"Pushed {branch} with the {tag} notes")
    pr = 0 if a.no_pr else open_pr(repo, branch, tag)
    return Prepared(tag, branch, pr)


def gh(repo: Repo, *args: str) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(
        ["gh", *args], cwd=repo.root, capture_output=True, text=True, check=False
    )
    if r.returncode:
        raise ReleaseError(
            f"gh {' '.join(args)}: {r.stderr.strip() or r.stdout.strip()}"
        )
    return r


def wait_for_green(repo: Repo, pr: int) -> None:
    view = gh(repo, "pr", "view", str(pr), "--json", "statusCheckRollup")
    try:
        rollup = json.loads(view.stdout or "{}").get("statusCheckRollup") or []
    except json.JSONDecodeError as e:
        raise ReleaseError(f"gh pr view {pr}: unreadable check status ({e})") from e
    if not rollup:
        # A notes-only PR touches docs/releases, which Quality ignores (spec 3.8).
        print(f"PR #{pr} reports no checks; merging")
        return
    gh(repo, "pr", "checks", str(pr), "--watch", "--fail-fast")


def merge_pr(repo: Repo, pr: int, branch: str) -> None:
    gh(repo, "pr", "merge", str(pr), "--squash")
    # Best effort: a stale branch is not worth failing a merged release over.
    repo.git("push", "--quiet", REMOTE, "--delete", branch, check=False)
    repo.git("branch", "--quiet", "-D", branch, check=False)


def auto(a: argparse.Namespace, repo: Repo) -> int:
    if shutil.which("gh") is None:
        raise ReleaseError("--auto needs gh to watch and merge the pull request")
    p = prepare(a, repo)
    if not p.pr:
        raise ReleaseError(f"opened no pull request for {p.branch}")
    wait_for_green(repo, p.pr)
    merge_pr(repo, p.pr, p.branch)
    repo.git("pull", "--quiet", "--ff-only", REMOTE, BRANCH)
    return tag_release(a, repo)


def tag_release(a: argparse.Namespace, repo: Repo) -> int:
    sync_main(a, repo)
    pending = untagged_notes(repo)
    if a.version:
        if not TAG.match(a.version):
            raise ReleaseError("--version must look like vX.Y.Z")
        tag = a.version
        path = notes_for(repo, tag)
    elif len(pending) == 1:
        tag, path = pending[0]
    elif not pending:
        raise ReleaseError(f"no untagged release notes on {BRANCH}")
    else:
        names = ", ".join(t for t, _ in pending)
        raise ReleaseError(f"several untagged releases ({names}); pass --version")

    if tag in published_tags(repo):
        raise ReleaseError(f"tag {tag} already exists on {REMOTE}")
    commit = repo.git("log", "-1", "--format=%H", f"{REMOTE}/{BRANCH}", "--", path)
    if not commit:
        raise ReleaseError(f"{path} is not on {REMOTE}/{BRANCH}")
    repo.git(
        "tag",
        "-f",
        "-a",
        tag,
        "-m",
        f"Release {tag}",
        "-m",
        f"Notes: {path}",
        commit,
    )
    repo.git("push", "--no-verify", REMOTE, f"refs/tags/{tag}")
    print(f"Pushed {tag}; the release workflow takes it from here")
    return 0


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--version", help="release this vX.Y.Z instead of inferring it")
    p.add_argument("--date", default=dt.date.today().isoformat(), help="YYYY-MM-DD")
    p.add_argument("--dry-run", action="store_true", help="print the notes only")
    p.add_argument(
        "--tag",
        action="store_true",
        help="tag the merged notes commit and push the tag",
    )
    p.add_argument(
        "--no-pr",
        action="store_true",
        help="push the notes branch without opening a pull request",
    )
    p.add_argument(
        "--auto",
        action="store_true",
        help="cut the notes PR, wait for its checks, squash-merge it, pull and tag",
    )
    p.add_argument("--push", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--no-fetch", action="store_true", help="skip the origin check")
    a = p.parse_args(argv)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", a.date):
        p.error("--date must be YYYY-MM-DD")
    if a.tag and (a.dry_run or a.no_pr):
        p.error("--tag only tags the merged notes")
    if a.auto and (a.tag or a.dry_run or a.no_pr):
        p.error("--auto runs the whole release; drop --tag, --dry-run and --no-pr")
    try:
        if a.push:
            raise ReleaseError(
                "--push is retired: `make release` opens the notes pull request;"
                " merge it, then run `make release ARGS=--tag`"
            )
        if a.tag:
            return tag_release(a, Repo(root))
        if a.auto:
            return auto(a, Repo(root))
        prepare(a, Repo(root))
        return 0
    except ReleaseError as e:
        print(f"release: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
