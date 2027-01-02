"""deploy/argus against a fake docker and curl (docs/specs/launcher.spec.md 6).

The fakes keep their state in one JSON file: containers, volumes (with a fake
database content and backup files), pulled images, and which versions fail to
start. A version that fails exits at once, so readiness never waits.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path

import pytest
from _pytest.outcomes import Failed

ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = ROOT / "deploy" / "argus"
IMAGE = "ghcr.io/2mundos/argus"
NATIVE_HOST = f"{IMAGE}-worker"
NATIVE_AGENT = f"{IMAGE}-worker-agent"

FAKE_DOCKER = r'''
import json, os, sys

STATE = os.environ["FAKE_STATE"]
with open(STATE) as f:
    s = json.load(f)
argv = sys.argv[1:]
s["calls"].append(argv)

def save():
    with open(STATE, "w") as f:
        json.dump(s, f)


# Every call is recorded, including those that change no other state.
import atexit
atexit.register(save)

def out(text):
    sys.stdout.write(text)

def ref_of(img):
    return img[4:] if img.startswith("img:") else img

def norm(ref):
    """name:tag@digest is stored as name@digest, as Docker does."""
    ref = ref_of(ref)
    if "@" in ref:
        name, digest = ref.split("@", 1)
        if ":" in name.rsplit("/", 1)[-1]:
            name = name.rsplit(":", 1)[0]
        return name + "@" + digest
    return ref

def version_of(img):
    return ref_of(img).rsplit(":", 1)[1]

def vkey(v):
    return tuple(int(p) for p in v.lstrip("v").split("."))

NOBODY = "65534:65534"

def volume(name):
    v = s["volumes"].setdefault(name, {"db": "", "files": []})
    v.setdefault("owner", NOBODY)
    return v

def own(v, want):
    want = want or v.get("pending") or v["owner"]
    if want != v["owner"] or "pending" in v:
        if any(c["running"] for c in s["containers"].values()):
            sys.exit("fake docker: the owner changed under a running Argus")
        if s.pop("chown_fails", False):
            v["pending"] = want
            sys.exit(1)
        v.pop("pending", None)
        v["owner"] = want
    out(want)

def _label_key(template):
    q = template.find('"')
    if q < 0:
        return ""
    r = template.find('"', q + 1)
    return template[q + 1 : r] if r > q else ""


def _container_labels(c):
    labels = c.get("labels")
    if labels is None:
        labels = {}
        if "label" in c:
            labels["org.opencontainers.image.version"] = c["label"]
    return labels


def fmt(template, c):
    if template == "{{.State.Running}}":
        return "true" if c["running"] else "false"
    if template == "{{.Image}}":
        return "img:" + c["image"]
    if template.startswith("{{index .Config.Labels"):
        return _container_labels(c).get(_label_key(template), "")
    if template.startswith("{{range .Config.Env}}"):
        return "".join(e + "\n" for e in c["env"])
    if template.startswith("{{range .Mounts}}{{.Source}}"):
        return "".join(m.split(":")[1] + "\n" for m in c["mounts"])
    if template.startswith("{{range .Mounts}}"):
        return "".join(m + "\n" for m in c["mounts"])
    raise SystemExit("fake docker: unknown template " + template)

def opts(args):
    """Split `run` options from image and command."""
    flags = {"-d", "--rm", "-i", "-t"}
    o, i = [], 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] in flags:
            o.append((args[i], None)); i += 1
        else:
            o.append((args[i], args[i + 1])); i += 2
    return o, args[i], args[i + 1:]

def run(args):
    o, img, cmd = opts(args)
    d = dict(o)
    vol = None
    for k, v in o:
        if k == "-v" and v.endswith(":/data"):
            vol = v.split(":")[0]
    ep = d.get("--entrypoint")
    if vol and ep == "sh":
        return own(volume(vol), cmd[3])
    if vol and "--name" not in d or d.get("--name") == "argus":
        # A process that is not the owner cannot write /data.
        owner = volume(vol)["owner"]
        if d.get("--user", NOBODY) != owner:
            sys.exit("fake docker: %s cannot use a volume of %s" % (d.get("--user", NOBODY), owner))
    if "-d" in d and d["--name"].startswith("argus-onecli"):
        # The gateway and its database: recorded, never "Argus".
        labels = {}
        for k, v in o:
            if k == "--label" and "=" in v:
                lk, lv = v.split("=", 1)
                labels[lk] = lv
        s["containers"][d["--name"]] = {
            "image": norm(img),
            "running": True,
            "env": [],
            "mounts": [],
            "labels": labels,
            "args": args,
        }
        s["images"].append(norm(img))
        for k, v in o:
            if k == "-v":
                volume(v.split(":")[0])
        return save()
    if "-d" in d:
        name = d["--name"]
        ver = version_of(img)
        ok = ver not in s["broken"]
        env = [v for k, v in o if k == "-e"]
        s["containers"][name] = {
            "image": ref_of(img), "running": ok, "env": env, "label": ver,
            "mounts": ["volume:%s:/data" % vol], "args": args,
        }
        if ok:
            s["ready"] = True
        # Starting a newer version migrates the database, even when it then fails.
        v = volume(vol)
        if not v["db"] or vkey(ver) > vkey(v["db"].split("@")[1]):
            v["db"] = "schema@" + ver
        return save()
    if ep == "age-keygen":
        if version_of(img) in s["no_keygen"]:
            sys.stderr.write("exec: age-keygen: not found\n")
            sys.exit(127)
        if cmd[:1] == ["-y"]:
            return out("age1fakederived\n")
        return out("# created: now\n# public key: age1fakepublic\nAGE-SECRET-KEY-1FAKE\n")
    if ep == "stat":
        return out(s["socket_gid"] + "\n")
    if ep == "cat" and cmd == ["/app/bin/argus"]:
        with open(s["launcher_source"]) as f:
            return out(f.read() + "\n# fake launcher for " + version_of(img) + "\n")
    if ep == "cat" and cmd == ["/usr/local/lib/argus/argus-codex-worker.seccomp.json"]:
        content = s.get("agent_seccomp")
        if content is None:
            sys.exit(1)
        return out(content)
    if ep == "sh":
        for name, body in s["notes"].items():
            out("@@@ /app/releases/" + name + "\n" + body + "\n")
        return
    if ep == "test":
        path = cmd[1].removeprefix("/data/")
        if path == "argus.db":
            sys.exit(0 if volume(vol)["db"] else 1)
        sys.exit(0 if path in volume(vol)["files"] else 1)
    if ep == "python":
        script, rest = cmd[1], cmd[2:]
        v = volume(vol)
        if "FROM pools" in script:
            return pools(v, script, rest)
        if "argus.db.restore" in script:
            v["db"] = v["backup_content"][rest[0]]
            return save()
        if "secrets.sops.yaml" in script:  # the uninstall summary
            out("%d\n%s\n" % (len(v["db"]), "yes" if "secrets.sops.yaml" in v["files"] else "no"))
            for f in sorted(v["files"]):
                if f.startswith("backups/"):
                    out(f.removeprefix("backups/") + "\n")
            return
        return backup(v, rest)
    raise SystemExit("fake docker: unexpected run " + repr(args))

def pools(v, script, rest):
    """The launcher's pool script, run for real on a sqlite copy of the pool rows."""
    import sqlite3, subprocess, tempfile
    if s.get("pools_fail"):
        sys.exit(1)
    path = os.path.join(tempfile.mkdtemp(), "argus.db")
    if v["db"] or "pools" in v:
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE pools (name TEXT, image TEXT, config TEXT, updated_at TEXT)")
        db.executemany("INSERT INTO pools VALUES (:name, :image, :config, :updated_at)", v.get("pools", []))
        db.commit()
        db.close()
    r = subprocess.run([sys.executable, "-c", script.replace("/data/argus.db", path), *rest],
                       capture_output=True, text=True)
    sys.stderr.write(r.stderr)
    if r.returncode:
        sys.exit(r.returncode)
    out(r.stdout)
    if os.path.exists(path):
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        try:
            v["pools"] = [dict(x) for x in db.execute("SELECT * FROM pools ORDER BY name")]
        except sqlite3.OperationalError:
            v["db_created_empty"] = True
        db.close()
        save()

def backup(v, rest):
    name = rest[0]
    v["files"].append("backups/" + name)
    v.setdefault("backup_content", {})[name] = v["db"]
    backups = sorted(f for f in v["files"] if f.startswith("backups/argus-"))
    protect = rest[1] if len(rest) > 1 else ""
    for f in backups[:-5]:
        if f != "backups/" + protect:
            v["files"].remove(f)
    save()

cmd, rest = argv[0], argv[1:]
if cmd == "container" and rest[0] == "inspect":
    name = rest[-1]
    c = s["containers"].get(name)
    if c is None:
        sys.exit(1)
    if rest[1] == "-f":
        out(fmt(rest[2], c))
elif cmd == "volume" and rest[0] == "inspect":
    sys.exit(0 if rest[1] in s["volumes"] else 1)
elif cmd == "image" and rest[0] == "inspect":
    if rest[1] == "-f" and "org.opencontainers.image.version" in rest[2]:
        if norm(rest[-1]) not in s["images"]:
            sys.exit(1)
        out(s.get("labels", {}).get(norm(rest[-1]), "") + "\n")
    elif rest[1] == "-f":
        out("PATH=/usr/bin\nARGUS_VERSION=x\nARGUS_DATA_DIR=/data\n")
    else:
        sys.exit(0 if norm(rest[-1]) in s["images"] else 1)
elif cmd == "pull":
    if s["pull_fails"] or any(rest[0].startswith(m) for m in s["missing_images"]):
        sys.stderr.write("Error response from daemon: unauthorized\n")
        sys.exit(1)
    s["images"].append(norm(rest[0]))
    s.setdefault("labels", {})[norm(rest[0])] = s.get("pull_labels", {}).get(
        rest[0].rsplit(":", 1)[0], rest[0].rsplit(":", 1)[-1])
    save()
elif cmd == "rmi":
    ref = norm(rest[-1])
    if ref not in s["images"] or any(norm(c["image"]) == ref for c in s["containers"].values()):
        sys.stderr.write("Error response from daemon: conflict\n")
        sys.exit(1)
    s["images"].remove(ref)
    save()
elif cmd == "info" and "SecurityOptions" in rest[-1]:
    out(s.get("security", "[name=apparmor name=seccomp,profile=builtin]") + "\n")
elif cmd == "info":
    out(s["engine"] + "\n")
elif cmd == "network":
    if rest[:2] == ["inspect", "bridge"]:
        out("172.17.0.1\n")
    elif rest[0] == "inspect":
        name = rest[-1]
        if name not in s["networks"]:
            sys.exit(1)
        if len(rest) >= 3 and rest[1] == "-f":
            tpl = rest[2]
            if not tpl.startswith("{{index .Labels"):
                raise SystemExit("fake docker: unknown network template " + tpl)
            key = _label_key(tpl)
            out(s.get("network_labels", {}).get(name, {}).get(key, ""))
        else:
            sys.exit(0)
    elif rest[0] == "create":
        labels = {}
        i = 1
        while i < len(rest) and rest[i] == "--label":
            lk, lv = rest[i + 1].split("=", 1)
            labels[lk] = lv
            i += 2
        name = rest[i]
        s["networks"].append(name)
        if labels:
            s.setdefault("network_labels", {})[name] = labels
        save()
    elif rest[0] == "rm":
        s.setdefault("teardown", []).append(["network rm", rest[1], [p["desired_replicas"] for p in s.get("legacy_pools", [])]])
        if s.get("network_endpoints"):
            sys.stderr.write("Error response from daemon: error while removing network: %s has active endpoints\n" % rest[1])
            save()
            sys.exit(1)
        s["networks"].remove(rest[1])
        save()
elif cmd == "create":
    out("cid-" + rest[0] + "\n")
elif cmd == "cp":
    # Copying /opt/nanoclaw out of a host image: a small built checkout.
    dest = rest[1]
    os.makedirs(os.path.join(dest, "dist"))
    with open(os.path.join(dest, "dist", "index.js"), "w") as f:
        f.write(rest[0])
elif cmd == "volume" and rest[0] == "rm":
    s["volumes"].pop(rest[1], None)
    save()
elif cmd == "run":
    run(rest)
elif cmd == "exec":
    if rest[0] == "-i":
        rest = rest[1:]
    name, tool = rest[0], rest[1:]
    c = s["containers"][name]
    if tool[:2] == ["cat", "/data/admin-token"]:
        if s["token"]:
            out(s["token"] + "\n")
        else:
            sys.exit(1)
    elif tool[0] == "psql":
        out("0 0\n" if s["gateway"] == "empty" else "1 1\n")
    elif tool[0] == "python" and "suffix, host_img" in tool[2]:
        import subprocess
        r = subprocess.run([sys.executable, "-c", tool[2], *tool[3:]], stdin=sys.stdin, capture_output=True, text=True)
        out(r.stdout)
        sys.exit(r.returncode)
    elif tool[0] == "python":
        vol = c["mounts"][0].split(":")[1]
        if "FROM pools" in tool[2]:
            pools(volume(vol), tool[2], tool[3:])
        else:
            backup(volume(vol), tool[3:])
    else:
        out("")
elif cmd in ("stop", "rm"):
    c = s["containers"].get(rest[-1])
    if c and rest[-1].startswith("argus-onecli"):
        s.setdefault("teardown", []).append([cmd, rest[-1], [p["desired_replicas"] for p in s.get("legacy_pools", [])]])
    if cmd == "stop" and c:
        c["running"] = False
    if cmd == "rm":
        s["containers"].pop(rest[-1], None)
    save()
elif cmd == "ps":
    out("".join(n + "\n" for n, c in s["containers"].items() if c["running"]))
elif cmd == "logs":
    out("fake log line\n")
else:
    raise SystemExit("fake docker: unexpected " + repr(argv))
'''

FAKE_CURL = r"""
import json, os, re, sys
with open(os.environ["FAKE_STATE"]) as f:
    s = json.load(f)
url = sys.argv[-1]
if any("bearer" in a.lower() for a in sys.argv):
    sys.exit("fake curl: a token on the command line, where every local user can read it")
bearer = ""
if "--config" in sys.argv and sys.argv[sys.argv.index("--config") + 1] == "-":
    # curl's quoting: inside quotes a backslash escapes the next character
    line = sys.stdin.read().strip().removeprefix('header = "').removesuffix('"')
    bearer = re.sub(r"\\(.)", r"\1", line).removeprefix("Authorization: Bearer ")
if "/api/pools" in url and (not bearer or (s["token"] and bearer != s["token"])):
    if "-w" in sys.argv:
        print("\n401", end="")
    sys.exit(22 if "-f" in sys.argv else 0)
def save():
    with open(os.environ["FAKE_STATE"], "w") as f:
        json.dump(s, f)
def body_arg():
    return sys.argv[sys.argv.index("-d") + 1] if "-d" in sys.argv else ""
if url.endswith("/releases/latest"):
    print("HTTP/2 302\r\nlocation: https://github.com/2Mundos/argus/releases/tag/%s\r\n" % s["latest"])
    sys.exit(0)
if "raw.githubusercontent.com" in url:
    # https://raw.githubusercontent.com/2Mundos/argus/<ver>/deploy/<file>
    ver, name = url.split("/")[-3], url.split("/")[-1]
    if ver in s.get("raw_missing", []):
        sys.exit(22)
    if name == "argus":
        with open(s["launcher_source"]) as f:
            sys.stdout.write(f.read() + "\n# fake launcher for " + ver + "\n")
        sys.exit(0)
    if name == "argus-tray.py":
        sys.stdout.write(s.get("tray_source", '"--url"\n'))
        sys.exit(0)
    sys.exit(22)
if "/releases/download/" in url:
    # https://github.com/2Mundos/argus/releases/download/<ver>/<asset>
    name = url.rsplit("/", 1)[1]
    src = os.path.join(s.get("release_assets", ""), name)
    if not os.path.isfile(src) or "-o" not in sys.argv:
        sys.exit(22)
    with open(src, "rb") as f, open(sys.argv[sys.argv.index("-o") + 1], "wb") as out:
        out.write(f.read())
    sys.exit(0)
if url.endswith("/api/agents"):
    # The gateway's agents endpoint: open to a bearer token once a user exists.
    print("200" if s["gateway"] == "open" or (s["gateway"] == "seeded" and bearer) else "401", end="")
    sys.exit(0)
def pool_view(name, body):
    return dict(body, name=name, status=s.get("pool_status", {}).get(name, "ok"))
if "-X" not in sys.argv and "/api/" in url and "/api/agents" not in url:
    if url.endswith("/api/pools"):
        listed = list(s.get("legacy_pools", [])) + [pool_view(n, b) for n, b in s.get("pools", {}).items()]
        print(json.dumps(listed, separators=(",", ":")))  # compact, like the API
        sys.exit(0)
    if url.endswith("/api/accounts"):
        print(json.dumps(s.get("accounts", [])))
        sys.exit(0)
    if url.endswith("/api/settings"):
        print(json.dumps(s.get("api_settings", {"settings": []})))
        sys.exit(0)
    if "/api/pools/" in url:
        n = url.rsplit("/", 1)[1]
        if n in s.get("pools", {}):
            print(json.dumps(pool_view(n, s["pools"][n])))
            sys.exit(0)
        sys.exit(22)
if url.endswith("/scale"):
    n = url.rsplit("/", 2)[1]
    if s.get("scale_fails"):
        sys.exit(22)
    payload = json.loads(body_arg() or "{}")
    for p in s.get("legacy_pools", []):
        if p["name"] == n:
            p["desired_replicas"] = payload["desired_replicas"]
    if n in s.get("pools", {}):
        s["pools"][n]["desired_replicas"] = payload["desired_replicas"]
    s.setdefault("api_calls", []).append(["POST", f"/api/pools/{n}/scale", payload])
    save()
    if "-w" in sys.argv:
        print("200", end="")
    else:
        print("{}")
    sys.exit(0)
if url.endswith("/api/pools/native/supervisor/token"):
    method = sys.argv[sys.argv.index("-X") + 1]
    code = s.get("supervisor_token_status", "201")
    s.setdefault("api_calls", []).append([method, "/api/pools/native/supervisor/token"])
    save()
    if method == "POST":
        print(json.dumps({"token": "argus_sup_fake"} if code == "201" else {"detail": "x"}))
        print(code, end="")
    sys.exit(0)
if "/api/pools/" in url:
    name = url.rsplit("/api/pools/", 1)[1]
    if s.get("put_fails") == "all" or (s.get("put_fails") and name.endswith("-native")):
        sys.exit(22)
    s.setdefault("pools", {})[name] = json.loads(body_arg() or "{}")
    s.setdefault("api_calls", []).append(["PUT", f"/api/pools/{name}"])
    save()
    print("200", end="")
    sys.exit(0)
if url.endswith("/api/agents/bootstrap-tokens"):
    payload = json.loads(body_arg() or "{}")
    s.setdefault("api_calls", []).append(["POST", "/api/agents/bootstrap-tokens", payload])
    save()
    sys.stdout.write(json.dumps({"token": "argus_boot_fake", "role": payload.get("role", "worker")}))
    sys.exit(0)
if url.endswith("/readyz"):
    running = s["containers"].get("argus", {}).get("running", False)
    sys.exit(0 if running and s["ready"] else 22)
sys.exit(22)
"""

NOTES = {
    "2026-10-30.v0-6-0.ref.md": "# v0.6.0\n\n## Upgrading\n\nNotes for 0.6\n",
    "2026-10-31.v0-7-0.ref.md": "# v0.7.0\n\n## Upgrading\n\nMigrations 0062\n\nSpecs added or changed:\n- x\n",
    "2026-11-02.v0-8-0.ref.md": "# v0.8.0\n\n## Upgrading\n\nMigrations 0069\n\n## Features\n- y\n",
}

# deploy/argus: worker nc_root is $ARGUS_DATA_HOME/nanoclaw; must be <= 54 characters.
_NANOCLAW_UNDER_DATA_HOME = "/argus/nanoclaw"
_MAX_DATA_HOME_LEN = 54 - len(_NANOCLAW_UNDER_DATA_HOME)
_LAUNCHER_OWNED = ".launcher-test-owned"
_LAUNCHER_GATEWAY_LABELS = {"io.argus.launcher": "1"}
_LT_DIR = "lt"
_DH_DIR = "dh"


@contextmanager
def _launcher_data_home_lock() -> Generator[None]:
    """Serialize claims when several workers share one max-length TMPDIR."""
    scratch = _scratch_dir()
    lock = scratch / ".launcher-data.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+", encoding="utf-8") as fp:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)


def _scratch_dir() -> Path:
    raw = os.environ.get("TMPDIR")
    if not raw:
        pytest.fail("TMPDIR must be set when running launcher tests")
    return Path(raw).resolve()


def _pick_data_home_path(scratch: Path, tag: str) -> Path | None:
    for suffix in (f"{_DH_DIR}/{tag[:8]}", f"{_DH_DIR}/{tag[:4]}", ""):
        data_home = scratch if not suffix else scratch / suffix
        if len(str(data_home)) <= _MAX_DATA_HOME_LEN:
            return data_home
    return None


def _path_within_scratch(path: Path, scratch: Path) -> bool:
    try:
        path.resolve().relative_to(scratch.resolve())
    except ValueError:
        return False
    return True


def _occupied_argus(argus: Path) -> str | None:
    """Why `argus` cannot be claimed, or None when the directory is absent."""
    if not argus.exists():
        return None
    marker = argus / _LAUNCHER_OWNED
    if not marker.is_file():
        return f"{argus} already exists without a launcher test marker"
    return f"{argus} is already occupied"


def _resolved_data_home_for_tag(tag: str) -> Path:
    """Same path choice as `_acquire_data_home` (without creating anything)."""
    scratch = _scratch_dir()
    data_home = _pick_data_home_path(scratch, tag)
    if data_home is None:
        pytest.fail(
            f"TMPDIR {scratch} ({len(str(scratch))} chars) is too long for worker setup;"
            f" need data home length <= {_MAX_DATA_HOME_LEN}"
        )
    return data_home


def _acquire_data_home(tag: str) -> tuple[Path, Path, bool]:
    """Claim a data home under TMPDIR; return (data_home, argus_dir, owned)."""
    scratch = _scratch_dir()
    data_home = _resolved_data_home_for_tag(tag)
    if not _path_within_scratch(data_home, scratch):
        pytest.fail(f"data home escapes TMPDIR: {data_home}")
    data_home.mkdir(parents=True, exist_ok=True)
    argus = data_home / "argus"
    why = _occupied_argus(argus)
    if why:
        pytest.fail(why)
    try:
        argus.mkdir(mode=0o700)
    except FileExistsError:
        pytest.fail(_occupied_argus(argus) or f"{argus} exists")
    (argus / _LAUNCHER_OWNED).write_text(f"{tag}\n", encoding="utf-8")
    return data_home, argus, True


def _release_data_home(argus: Path, tag: str, owned: bool) -> None:
    if not owned or not argus.exists():
        return
    marker = argus / _LAUNCHER_OWNED
    if not marker.is_file():
        return
    if marker.read_text(encoding="utf-8").strip() != tag:
        return
    scratch = _scratch_dir()
    if not _path_within_scratch(argus, scratch):
        return
    shutil.rmtree(argus, ignore_errors=True)


def _allocate_tmp_sandbox(request: pytest.FixtureRequest) -> Path:
    scratch = _scratch_dir()
    base = scratch / _LT_DIR
    for attempt in range(16):
        leaf = (
            f"{os.getpid():x}{abs(hash((request.node.nodeid, attempt))) % 0xFFFF:04x}"
        )
        root = base / leaf
        if not _path_within_scratch(root, scratch):
            pytest.fail(f"tmp sandbox escapes TMPDIR: {root}")
        try:
            root.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            continue
        return root
    pytest.fail("could not allocate a unique launcher tmp sandbox under TMPDIR")


@pytest.fixture
def tmp_path(request: pytest.FixtureRequest) -> Generator[Path]:
    """Short sandboxes under TMPDIR only; always removed in finally."""
    scratch = _scratch_dir()
    root = _allocate_tmp_sandbox(request)
    try:
        yield root
    finally:
        if _path_within_scratch(root, scratch):
            shutil.rmtree(root, ignore_errors=True)


class Env:
    def __init__(self, tmp: Path, data_home: Path, tag: str) -> None:
        self.tmp = tmp
        self.tag = tag
        self.state_path = tmp / "state.json"
        self.home = tmp / "home"
        self.data_home = data_home
        self.argus_dir = data_home / "argus"
        self.bin = tmp / "bin"
        self.bin.mkdir()
        fakes = tmp / "fakes"
        fakes.mkdir()
        for name, body in (("docker", FAKE_DOCKER), ("curl", FAKE_CURL)):
            (fakes / f"{name}.py").write_text(body)
            stub = self.bin / name
            stub.write_text(
                f'#!/bin/sh\nexec "{sys.executable}" "{fakes / name}.py" "$@"\n'
            )
            stub.chmod(0o755)
        self.launcher = self.bin / "argus"
        shutil.copy(LAUNCHER, self.launcher)
        self.state = {
            "calls": [],
            "containers": {},
            "volumes": {},
            "images": [],
            "broken": [],
            "ready": False,
            "latest": "v0.8.0",
            "engine": "Ubuntu 24.04",
            "socket_gid": "998",
            "no_keygen": [],
            "gateway": "open",  # open (no login) | seeded (needs a key) | empty (no users)
            "pull_fails": False,
            "missing_images": [],
            "networks": [],
            "token": "argus_admin_generated",
            "notes": NOTES,
            "launcher_source": str(LAUNCHER),
        }
        self.save()

    def save(self) -> None:
        self.state_path.write_text(json.dumps(self.state))

    def load(self) -> dict:
        self.state = json.loads(self.state_path.read_text())
        return self.state

    def run(
        self,
        *args: str,
        ok: bool = True,
        script: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.save()
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.tmp),
            "ARGUS_HOME": str(self.home),
            "XDG_DATA_HOME": str(self.data_home),
            "FAKE_STATE": str(self.state_path),
            "ARGUS_POLL_INTERVAL": "0",
            "ARGUS_READY_TIMEOUT": "0",
            "ARGUS_TTY": str(self.tmp / "no-terminal"),
            **(extra_env or {}),
        }
        r = subprocess.run(
            ["sh", str(script or self.launcher), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.load()
        if ok:
            assert r.returncode == 0, r.stdout + r.stderr
        else:
            assert r.returncode != 0, r.stdout + r.stderr
        return r

    def config(self) -> dict[str, str]:
        out = {}
        for line in (self.home / "argus.env").read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                out[k] = v.strip("'")
        return out

    def run_args(self) -> list[str]:
        return self.state["containers"]["argus"]["args"]

    def db(self) -> str:
        return self.state["volumes"]["argus-data"]["db"]

    def backups(self) -> list[str]:
        files = self.state["volumes"]["argus-data"]["files"]
        return sorted(
            f.removeprefix("backups/") for f in files if f.startswith("backups/")
        )

    def answer(self, text: str) -> dict[str, str]:
        """A terminal that answers `text` to the launcher's question."""
        tty = self.tmp / "tty"
        tty.write_text(text + "\n")
        return {"ARGUS_TTY": str(tty)}

    def install(self, version: str = "v0.7.0") -> None:
        """A launcher-managed install at `version`, running."""
        self.run("up", "--version", version)
        self.state["calls"] = []


@pytest.fixture
def env(tmp_path: Path, request: pytest.FixtureRequest) -> Generator[Env]:
    tag = f"{os.getpid():x}{abs(hash(request.node.nodeid)) % 0xFFFFFF:06x}"
    data_home: Path | None = None
    argus: Path | None = None
    owned = False
    with _launcher_data_home_lock():
        data_home, argus, owned = _acquire_data_home(tag)
        try:
            yield Env(tmp_path, data_home, tag)
        finally:
            if argus is not None:
                _release_data_home(argus, tag, owned)


def test_first_install_creates_config_key_and_prints_token(env: Env) -> None:
    r = env.run("up")
    assert env.config()["ARGUS_VERSION"] == "v0.8.0"  # newest release
    key = env.home / "age-key.txt"
    assert oct(key.stat().st_mode & 0o777) == "0o644"
    assert oct(env.home.stat().st_mode & 0o777) == "0o700"
    args = env.run_args()
    assert "SOPS_AGE_RECIPIENTS=age1fakepublic" in args
    assert "127.0.0.1:8000:8000" in args
    assert "/var/run/docker.sock:/var/run/docker.sock" not in args
    assert "argus_admin_generated" in r.stdout
    assert not (env.home / "lock").exists()


@pytest.mark.parametrize(("pin", "expected"), [(None, "v0.8.0"), ("v0.7.0", "v0.7.0")])
def test_install_sh_takes_the_newest_release_unless_pinned(
    env: Env, pin: str | None, expected: str
) -> None:
    bin_dir = env.tmp / "installed"
    extra = {"ARGUS_BIN_DIR": str(bin_dir)} | ({"ARGUS_VERSION": pin} if pin else {})
    r = env.run(script=ROOT / "deploy" / "install.sh", extra_env=extra)
    assert (bin_dir / "argus").read_text().endswith(f"fake launcher for {expected}\n")
    assert f"Installed argus ({expected})" in r.stdout
    assert not any(c[:1] == ["pull"] for c in env.state["calls"])


def test_install_sh_falls_back_to_docker_when_fetch_fails(env: Env) -> None:
    env.state["raw_missing"] = ["v0.7.0"]
    bin_dir = env.tmp / "installed"
    r = env.run(
        script=ROOT / "deploy" / "install.sh",
        extra_env={"ARGUS_BIN_DIR": str(bin_dir), "ARGUS_VERSION": "v0.7.0"},
    )
    assert ["pull", f"{IMAGE}:v0.7.0"] in env.state["calls"]
    assert (bin_dir / "argus").read_text().endswith("fake launcher for v0.7.0\n")
    assert "Installed argus (v0.7.0)" in r.stdout


def test_install_sh_fancy_shows_steps_on_stderr(env: Env) -> None:
    bin_dir = env.tmp / "installed"
    r = env.run(
        script=ROOT / "deploy" / "install.sh",
        extra_env={"ARGUS_BIN_DIR": str(bin_dir), "ARGUS_FANCY": "1"},
    )
    assert "⠋" in r.stderr
    assert "Downloading argus v0.8.0" in r.stderr
    assert "✓" in r.stderr
    assert "Installed argus (v0.8.0)" in r.stdout


def test_install_sh_no_color_disables_fancy(env: Env) -> None:
    bin_dir = env.tmp / "installed"
    r = env.run(
        script=ROOT / "deploy" / "install.sh",
        extra_env={
            "ARGUS_BIN_DIR": str(bin_dir),
            "ARGUS_FANCY": "1",
            "NO_COLOR": "1",
        },
    )
    assert "✓" not in r.stderr
    assert "Downloading" not in r.stderr
    assert "Installed argus (v0.8.0)" in r.stdout


def _write_fake_uv(env: Env) -> None:
    uv = env.bin / "uv"
    uv.write_text('#!/bin/sh\necho "uv $@"\n')
    uv.chmod(0o755)


def test_tray_url_without_install_fetches_companion(env: Env) -> None:
    _write_fake_uv(env)
    r = env.run(
        "tray", "--url", "https://argus.example.com", extra_env={"DISPLAY": ":0"}
    )
    assert "v0.8.0.py" in r.stdout
    assert "--url https://argus.example.com" in r.stdout
    assert '"--url"' in (env.home / "tray" / "v0.8.0.py").read_text()


def test_tray_url_skips_cached_companion_without_url_flag(env: Env) -> None:
    _write_fake_uv(env)
    tray_dir = env.home / "tray"
    tray_dir.mkdir(parents=True, exist_ok=True)
    (tray_dir / "v0.7.0.py").write_text("# old companion without the flag\n")
    r = env.run(
        "tray", "--url", "https://argus.example.com", extra_env={"DISPLAY": ":0"}
    )
    assert "v0.8.0.py" in r.stdout
    assert "--url https://argus.example.com" in r.stdout


def test_ready_without_an_admin_token_file(env: Env) -> None:
    env.state["token"] = ""
    r = env.run("up")
    assert "existing or preset" in r.stdout


def test_fancy_up_shows_spinner_and_steps_on_stderr_only(env: Env) -> None:
    r = env.run("up", extra_env={"ARGUS_FANCY": "1"})
    assert "⠋" in r.stderr
    assert "Waiting for Argus v0.8.0 to be ready" in r.stderr
    assert "✓" in r.stderr
    assert "is ready: http://127.0.0.1:8000" in r.stdout
    assert "✓" not in r.stdout


def test_piped_up_has_no_fancy_output(env: Env) -> None:
    r = env.run("up")
    assert "✓" not in r.stderr
    assert "⠋" not in r.stderr
    assert "Waiting for Argus" not in r.stderr


def test_no_color_disables_fancy_up(env: Env) -> None:
    r = env.run("up", extra_env={"ARGUS_FANCY": "1", "NO_COLOR": "1"})
    assert "✓" not in r.stderr
    assert "Waiting for Argus" not in r.stderr


def test_fancy_backup_shows_step(env: Env) -> None:
    env.install()
    r = env.run("backup", extra_env={"ARGUS_FANCY": "1"})
    assert "Backing up the database" in r.stderr
    assert "✓" in r.stderr
    assert "Backed up: " in r.stdout


def test_fancy_update_shows_pull_and_backup_steps(env: Env) -> None:
    env.install("v0.7.0")
    r = env.run("update", "-y", extra_env={"ARGUS_FANCY": "1"})
    assert f"Pulling {IMAGE}:v0.8.0" in r.stderr
    assert "Backing up the database" in r.stderr
    assert "✓" in r.stderr
    assert "Upgrading Argus v0.7.0 -> v0.8.0" in r.stdout


@pytest.mark.parametrize(
    ("engine", "bridge"),
    [("Ubuntu 24.04", True), ("Docker Desktop", False)],
)
def test_docker_pools_flags(env: Env, engine: str, bridge: bool) -> None:
    env.state["engine"] = engine
    env.run("up", "--docker", "--port", "8100")
    args = env.run_args()
    i = args.index("--group-add")
    assert args[i + 1] == "998"
    assert "host.docker.internal:host-gateway" in args
    assert "ARGUS_PUBLIC_URL=http://host.docker.internal:8100" in args
    assert ("172.17.0.1:8100:8000" in args) is bridge
    assert env.config()["ARGUS_DOCKER"] == "1"


def test_up_version_refused_on_existing_install(env: Env) -> None:
    env.install()
    r = env.run("up", "--version", "v0.8.0", ok=False)
    assert "argus update" in r.stderr
    assert env.config()["ARGUS_VERSION"] == "v0.7.0"


def test_adopts_a_plain_readme_container_after_a_backup(env: Env) -> None:
    env.state["volumes"]["argus-data"] = {"db": "schema@v0.7.0", "files": []}
    env.state["containers"]["argus"] = {
        "image": f"{IMAGE}:v0.7.0",
        "running": True,
        "env": ["PATH=/usr/bin", "ARGUS_VERSION=x", "ARGUS_DATA_DIR=/data"],
        "label": "v0.7.0",
        "mounts": ["volume:argus-data:/data"],
        "args": [],
    }
    env.state["images"].append(f"{IMAGE}:v0.7.0")
    env.state["no_keygen"] = ["v0.7.0"]  # images before the launcher lack age-keygen
    r = env.run("up")
    assert env.config()["ARGUS_VERSION"] == "v0.7.0"
    assert len(env.backups()) == 1
    assert env.backups()[0].endswith("-v0.7.0.db")
    assert "AGE-SECRET-KEY" in (env.home / "age-key.txt").read_text()
    assert list(env.home.glob("age-key.txt.*")) == []
    assert "http://127.0.0.1:8000" in r.stdout
    assert "v0.8.0 is available" in r.stdout


def test_token_and_status_without_an_install_say_run_up(env: Env) -> None:
    r = env.run("token", ok=False)
    assert "argus up" in r.stderr
    env.install()
    env.state["containers"]["argus"]["running"] = False
    r = env.run("token", ok=False)
    assert "not running" in r.stderr


def test_an_unexpected_failure_is_reported(env: Env) -> None:
    env.state["pull_fails"] = True
    r = env.run("up", ok=False)
    assert "unauthorized" in r.stderr
    assert "argus: " in r.stderr
    assert not (env.home / "lock").exists()


@pytest.mark.parametrize(
    ("env_vars", "mounts", "files", "message"),
    [
        (
            ["SOPS_AGE_KEY_FILE=/keys/age.txt"],
            ["bind::/keys"],
            [],
            "env:SOPS_AGE_KEY_FILE",
        ),
        (["LITESTREAM_REPLICA_URL=s3://b"], [], [], "env:LITESTREAM_REPLICA_URL"),
        ([], ["bind::/srv/extra"], [], "mount:/srv/extra"),
        ([], [], ["secrets.sops.yaml"], "--age-key"),
    ],
)
def test_adoption_refused_before_anything_is_removed(
    env: Env, env_vars: list[str], mounts: list[str], files: list[str], message: str
) -> None:
    env.state["volumes"]["argus-data"] = {"db": "schema@v0.7.0", "files": files}
    env.state["containers"]["argus"] = {
        "image": f"{IMAGE}:v0.7.0",
        "running": True,
        "env": ["PATH=/usr/bin", *env_vars],
        "label": "v0.7.0",
        "mounts": ["volume:argus-data:/data", *mounts],
        "args": [],
    }
    env.state["images"].append(f"{IMAGE}:v0.7.0")
    r = env.run("up", ok=False)
    assert message in r.stderr
    assert env.state["containers"]["argus"]["running"]
    assert not any(c[0] in ("stop", "rm") for c in env.state["calls"])
    assert not (env.home / "argus.env").exists()


def test_adoption_with_the_existing_key(env: Env) -> None:
    key = env.tmp / "old-key.txt"
    key.write_text("# public key: age1oldkey\nAGE-SECRET-KEY-1OLD\n")
    env.state["volumes"]["argus-data"] = {
        "db": "schema@v0.7.0",
        "files": ["secrets.sops.yaml"],
    }
    env.state["containers"]["argus"] = {
        "image": f"{IMAGE}:v0.7.0",
        "running": True,
        "env": [
            "PATH=/usr/bin",
            "SOPS_AGE_KEY_FILE=/keys/age.txt",
            "SOPS_AGE_RECIPIENTS=age1oldkey",
        ],
        "label": "v0.7.0",
        "mounts": ["volume:argus-data:/data", "bind::/keys/age.txt"],
        "args": [],
    }
    env.state["images"].append(f"{IMAGE}:v0.7.0")
    env.run("up", "--age-key", str(key))
    assert (env.home / "age-key.txt").read_text() == key.read_text()
    assert "SOPS_AGE_RECIPIENTS=age1oldkey" in env.run_args()


def test_update_backs_up_after_stopping_and_upgrades(env: Env) -> None:
    env.install("v0.6.0")
    r = env.run("update", "-y")
    assert env.config()["ARGUS_VERSION"] == "v0.8.0"
    assert env.state["containers"]["argus"]["image"] == f"{IMAGE}:v0.8.0"
    # Notes of every skipped release, not the current one or later sections.
    assert "Migrations 0062" in r.stdout and "Migrations 0069" in r.stdout
    assert "Notes for 0.6" not in r.stdout and "Features" not in r.stdout
    # The backup is taken offline, after the stop, from the pre-upgrade schema.
    calls = env.state["calls"]
    stop = calls.index(["stop", "argus"])
    backup_run = next(i for i, c in enumerate(calls) if c[0] == "run" and "python" in c)
    assert stop < backup_run
    (backup,) = env.backups()
    assert (
        env.state["volumes"]["argus-data"]["backup_content"][backup] == "schema@v0.6.0"
    )
    assert "# fake launcher for v0.8.0" in env.launcher.read_text()
    assert not (env.bin / "argus.prev").exists()


def test_failed_update_rolls_back_image_database_version_and_launcher(env: Env) -> None:
    env.install("v0.7.0")
    before = env.launcher.read_text()
    env.state["broken"] = ["v0.8.0"]
    r = env.run("update", "-y", ok=False)
    assert "Rolled back" in r.stderr
    assert "fake log line" in r.stderr
    assert env.config()["ARGUS_VERSION"] == "v0.7.0"
    assert env.state["containers"]["argus"]["image"] == f"{IMAGE}:v0.7.0"
    # v0.8.0 migrated the database before failing; the restore undid that.
    assert env.db() == "schema@v0.7.0"
    assert env.launcher.read_text() == before
    assert not (env.home / "lock").exists()


def test_update_refuses_a_downgrade(env: Env) -> None:
    env.install("v0.8.0")
    r = env.run("update", "v0.7.0", "-y", ok=False)
    assert "refusing to downgrade" in r.stderr
    assert not any(c[0] == "stop" for c in env.state["calls"])


def test_restore_runs_the_backup_version_and_keeps_the_current_db(env: Env) -> None:
    env.install("v0.7.0")
    env.run("update", "-y")
    (backup,) = env.backups()
    env.run("restore", backup)
    assert env.config()["ARGUS_VERSION"] == "v0.7.0"
    assert len(env.backups()) == 2  # the restore backed up the v0.8.0 database first
    assert (
        env.state["volumes"]["argus-data"]["backup_content"][env.backups()[1]]
        == "schema@v0.8.0"
    )


def test_backups_keep_the_newest_five(env: Env) -> None:
    env.install()
    vol = env.state["volumes"]["argus-data"]
    vol["files"] = [f"backups/argus-2026010{i}T000000Z-v0.7.0.db" for i in range(1, 6)]
    env.run("backup")
    assert len(env.backups()) == 5
    assert "argus-20260101T000000Z-v0.7.0.db" not in env.backups()


def test_a_held_lock_refuses_mutating_commands(env: Env) -> None:
    env.install()
    (env.home / "lock").mkdir()
    (env.home / "lock" / "pid").write_text(f"{os.getpid()}\n")
    for cmd in (
        ["up"],
        ["update", "-y"],
        ["backup"],
        ["restore", "argus-1-v0.7.0.db"],
        ["down"],
        ["worker", "setup", "-y"],
        ["worker", "remove"],
        ["uninstall", "-y"],
    ):
        r = env.run(*cmd, ok=False)
        assert "another argus command is running" in r.stderr, cmd
    assert env.state["containers"]["argus"]["running"]
    env.run("status")  # read-only commands take no lock
    env.run("worker", "status")


def test_a_stale_lock_needs_unlock(env: Env) -> None:
    env.install()
    dead = subprocess.run(
        ["sh", "-c", "echo $$"], capture_output=True, text=True, check=True
    )
    (env.home / "lock").mkdir()
    (env.home / "lock" / "pid").write_text(dead.stdout)
    r = env.run("up", ok=False)
    assert "argus unlock" in r.stderr
    env.run("unlock")
    env.run("up")


def test_launcher_is_posix_sh() -> None:
    for shell in ("sh", "dash"):
        if shutil.which(shell):
            subprocess.run([shell, "-n", str(LAUNCHER)], check=True)
    assert LAUNCHER.read_text().startswith("#!/bin/sh\n")


# -- local workers (docs/specs/local-workers.spec.md) --------------------------

HOST = "ghcr.io/2mundos/argus-nanoclaw-host"
AGENT = "ghcr.io/2mundos/argus-nanoclaw-agent"


def arg_env(args: list[str]) -> dict[str, str]:
    pairs = [args[i + 1] for i, a in enumerate(args) if a == "-e"]
    return dict(p.split("=", 1) for p in pairs)


def nc_root(env: Env) -> Path:
    return env.data_home / "argus" / "nanoclaw"


@pytest.mark.parametrize("purge", [False, True])
def test_worker_remove_undoes_setup(env: Env, purge: bool) -> None:
    env.install("v0.7.0")
    _install_fake_argus_worker(env)
    nc_root(env).mkdir(parents=True)
    (env.home / "onecli.env").write_text("POSTGRES_PASSWORD=x\n")
    env.state["volumes"]["argus-onecli-data"] = {"db": "", "files": []}
    try:
        env.run("worker", "setup", "-y")
        env.run("worker", "remove", *(["--purge"] if purge else []))
        assert not {"argus-onecli", "argus-onecli-db"} & set(env.state["containers"])
        assert env.state["networks"] == []
        assert env.config()["ARGUS_WORKERS"] == "0"
        assert "ARGUS_CREDENTIAL_PROXY_PORT" not in arg_env(env.run_args())
        assert nc_root(env).exists() is not purge
        assert (env.home / "onecli.env").exists() is not purge
        assert ("argus-onecli-data" in env.state["volumes"]) is not purge
        assert "argus-data" in env.state["volumes"]  # Argus's own data is never touched
    finally:
        _stop_fake_worker(env)


def test_workers_need_docker_access(env: Env) -> None:
    env.install("v0.7.0")
    _install_fake_argus_worker(env)
    try:
        env.run("worker", "setup", "-y")
        r = env.run("up", "--no-docker", ok=False)
        assert "argus worker remove" in r.stderr
        assert env.config()["ARGUS_DOCKER"] == "1"
    finally:
        _stop_fake_worker(env)


def test_restore_with_workers_uses_that_versions_workers(env: Env) -> None:
    env.install("v0.7.0")
    _install_fake_argus_worker(env)
    try:
        env.run("worker", "setup", "-y")
        env.run("update", "-y")
        backup = env.backups()[-1]
        env.state["calls"] = []
        env.run("restore", backup)
        assert (
            arg_env(env.run_args())["ARGUS_WORKER_AGENT_IMAGE"]
            == f"{NATIVE_AGENT}:v0.7.0"
        )
    finally:
        _stop_fake_worker(env)


# -- first run offers workers (local workers 3.7) -------------------------------


@pytest.mark.parametrize(("answer", "workers"), [("", True), ("y", True), ("n", False)])
def test_the_first_run_asks_once_whether_to_set_up_workers(
    env: Env, answer: str, workers: bool
) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    if workers:
        _install_fake_argus_worker(env)
    try:
        r = env.run("up", extra_env=env.answer(answer))
        assert "Native workers run coding agents" in r.stdout
        assert "Set up native workers?" in r.stdout
        assert env.config()["ARGUS_WORKERS"] == ("1" if workers else "0")
        assert ("argus-onecli" in env.state["containers"]) is False
        assert ("ARGUS_CREDENTIAL_PROXY_PORT" in arg_env(env.run_args())) is workers
        starts = [
            c for c in env.state["calls"] if c[:2] == ["run", "-d"] and "argus" in c
        ]
        assert len(starts) == 1  # Argus starts once, already with the worker settings
        r = env.run("up", extra_env=env.answer(answer))
        assert "Set up native workers?" not in r.stdout
    finally:
        _stop_fake_worker(env)


@pytest.mark.parametrize(
    ("flags", "workers"), [(["--workers"], "1"), (["--no-workers"], "0"), ([], "0")]
)
def test_the_first_run_without_a_terminal_follows_the_flag_or_says_no(
    env: Env, flags: list[str], workers: str
) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    if workers == "1":
        _install_fake_argus_worker(env)
    try:
        r = env.run("up", *flags)
        assert "Set up native workers?" not in r.stdout
        assert env.config()["ARGUS_WORKERS"] == workers
        if workers == "0":
            assert "argus worker setup" in r.stdout
            assert "/var/run/docker.sock:/var/run/docker.sock" not in env.run_args()
        else:
            assert "ARGUS_CREDENTIAL_PROXY_PORT" in arg_env(env.run_args())
    finally:
        _stop_fake_worker(env)


@pytest.mark.parametrize(
    ("flag", "command"), [("--workers", "setup"), ("--no-workers", "remove")]
)
def test_later_runs_change_workers_only_with_the_worker_commands(
    env: Env, flag: str, command: str
) -> None:
    env.install()
    r = env.run("up", flag, ok=False)
    assert f"argus worker {command}" in r.stderr


def test_a_failed_worker_step_still_starts_argus_without_workers(env: Env) -> None:
    env.state["missing_images"] = [NATIVE_AGENT]
    env.state["engine"] = "Ubuntu 24.04"
    _install_fake_argus_worker(env)
    r = env.run("up", extra_env=env.answer("y"), ok=False)
    assert "argus worker setup" in r.stderr
    assert env.state["containers"]["argus"]["running"]
    assert env.config()["ARGUS_WORKERS"] == "0"
    assert "ARGUS_NANOCLAW_INSTALL_DIR" not in arg_env(env.run_args())
    assert not (env.home / "lock").exists()


# -- uninstall (launcher 3.9) ---------------------------------------------------


def with_workers_and_two_versions(env: Env) -> None:
    """Workers set up, then an update: images and a backup of two versions."""
    env.install("v0.7.0")
    _install_fake_argus_worker(env)
    env.run("worker", "setup", "-y")
    env.run("update", "-y")
    env.state["containers"]["unrelated"] = {
        "image": "nginx:1",
        "running": True,
        "env": [],
        "mounts": [],
        "args": [],
    }
    env.state["volumes"]["unrelated-data"] = {"db": "", "files": []}
    env.state["images"].append("nginx:1")


@pytest.mark.parametrize("keep_data", [False, True])
def test_uninstall_removes_only_what_the_launcher_named(
    env: Env, keep_data: bool
) -> None:
    with_workers_and_two_versions(env)
    try:
        r = env.run("uninstall", "-y", *(["--keep-data"] if keep_data else []))
        assert "database" in r.stdout or keep_data
        assert set(env.state["containers"]) == {"unrelated"}
        assert env.state["networks"] == []
        assert env.state["images"] == ["nginx:1"]
        assert not nc_root(env).exists()
        assert not env.launcher.exists()
        assert "unrelated-data" in env.state["volumes"]
        if not keep_data:
            assert "argus-data" not in env.state["volumes"] and not env.home.exists()
            return
        assert "argus-data" in env.state["volumes"]
        assert env.home.exists()
        # Reinstalling starts the same install, workers included.
        shutil.copy(LAUNCHER, env.launcher)
        env.run("up")
        assert env.config()["ARGUS_VERSION"] == "v0.8.0"
        assert (
            arg_env(env.run_args())["ARGUS_WORKER_AGENT_IMAGE"]
            == f"{NATIVE_AGENT}:v0.8.0"
        )
    finally:
        _stop_fake_worker(env)


def test_uninstall_leaves_an_image_in_use_and_can_run_again(env: Env) -> None:
    env.install("v0.7.0")
    env.state["containers"]["unrelated"] = {
        "image": f"{IMAGE}:v0.7.0",
        "running": True,
        "env": [],
        "mounts": [],
        "args": [],
    }
    r = env.run("uninstall", "-y", ok=False)
    assert f"left image {IMAGE}:v0.7.0" in r.stderr
    assert "unrelated" in env.state["containers"]
    assert env.launcher.exists() and (env.home / "argus.env").exists()
    assert "argus-data" not in env.state["volumes"]
    del env.state["containers"]["unrelated"]
    env.run("uninstall", "-y")
    assert not env.launcher.exists() and not env.home.exists()


@pytest.mark.parametrize("answer", [None, "n"])
def test_uninstall_without_a_yes_removes_nothing(env: Env, answer: str | None) -> None:
    env.install()
    r = env.run("uninstall", extra_env=env.answer(answer) if answer else None, ok=False)
    assert "rerun with -y" in r.stderr or "cancelled" in r.stderr
    assert "argus-data" in r.stdout and "the age key go with it" in r.stdout
    assert not any(
        c[0] in ("stop", "rm", "rmi", "volume") and c[1:2] != ["inspect"]
        for c in env.state["calls"]
    )
    assert env.launcher.exists() and env.state["containers"]["argus"]["running"]


# -- fixture safety (TMPDIR / argus tree) ---------------------------------------


@pytest.fixture(scope="session", autouse=True)
def _launcher_test_tmpdir_root() -> Generator[Path]:
    """Keep all launcher test I/O under one TMPDIR (never hard-coded /tmp or $HOME)."""
    raw = os.environ.get("TMPDIR")
    created = False
    if raw:
        root = Path(raw).resolve()
    else:
        root = Path(tempfile.mkdtemp(prefix="argus-lt-"))
        os.environ["TMPDIR"] = str(root)
        created = True
    root.mkdir(parents=True, exist_ok=True)
    yield root
    if created:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def outer_tmpdir(_launcher_test_tmpdir_root: Path) -> Path:
    return _launcher_test_tmpdir_root


@pytest.fixture
def isolated_tmpdir(
    outer_tmpdir: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[Path]:
    """Real scratch under outer TMPDIR; monkeypatched for the test only."""
    uid = f"{os.getpid():x}{abs(hash(request.node.nodeid)) % 0xFFFF:04x}"
    candidate = outer_tmpdir / _LT_DIR / uid
    if _pick_data_home_path(candidate, "deadbeef") is not None:
        candidate.mkdir(parents=True, exist_ok=True)
        scratch = candidate
        remove_after = True
    else:
        scratch = outer_tmpdir
        remove_after = False
    monkeypatch.setenv("TMPDIR", str(scratch))
    try:
        yield scratch
    finally:
        if remove_after and _path_within_scratch(candidate, outer_tmpdir):
            shutil.rmtree(candidate, ignore_errors=True)


def _expect_foreign_argus_path(scratch: Path, tag: str) -> Path:
    assert _scratch_dir() == scratch.resolve()
    data_home = _resolved_data_home_for_tag(tag)
    assert _path_within_scratch(data_home, scratch)
    return data_home / "argus"


@pytest.mark.parametrize(
    ("tmpdir", "tag", "expected_rel"),
    [
        ("/ab", "deadbeef", f"{_DH_DIR}/deadbeef"),
        ("/" + "a" * 29, "deadbeef", f"{_DH_DIR}/dead"),
        ("/" + "a" * 32, "deadbeef", ""),
        ("/xy", "release-check", f"{_DH_DIR}/release-"),
        ("/" + "b" * 32, "release-check", ""),
    ],
)
def test_resolved_data_home_for_hypothetical_tmpdir(
    monkeypatch: pytest.MonkeyPatch, tmpdir: str, tag: str, expected_rel: str
) -> None:
    monkeypatch.setenv("TMPDIR", tmpdir)
    scratch = Path(tmpdir)
    got = _resolved_data_home_for_tag(tag)
    if expected_rel == "":
        assert got == scratch
    else:
        assert got == scratch / expected_rel


def _remove_foreign_argus(argus: Path, keep: Path, *, owned_marker: bool) -> None:
    keep.unlink(missing_ok=True)
    if owned_marker:
        (argus / _LAUNCHER_OWNED).unlink(missing_ok=True)
    if argus.is_dir() and not any(argus.iterdir()):
        argus.rmdir()
    elif argus.is_dir():
        pytest.fail(f"foreign argus tree not clean: {list(argus.iterdir())}")


@pytest.mark.parametrize("tag", ["deadbeef"])
def test_preexisting_argus_under_tmpdir_is_not_removed(
    isolated_tmpdir: Path, tag: str
) -> None:
    with _launcher_data_home_lock():
        argus = _expect_foreign_argus_path(isolated_tmpdir, tag)
        if argus.exists():
            pytest.fail(f"unexpected pre-existing {argus}")
        argus.mkdir(parents=True, exist_ok=True)
        keep = argus / "sentinel-do-not-delete"
        keep.write_text("precious", encoding="utf-8")
        try:
            with pytest.raises(Failed, match="launcher test marker"):
                _acquire_data_home(tag)
            assert keep.read_text(encoding="utf-8") == "precious"
        finally:
            _remove_foreign_argus(argus, keep, owned_marker=False)


@pytest.mark.parametrize("tag", ["deadbeef"])
def test_release_does_not_remove_a_foreign_owned_argus_tree(
    isolated_tmpdir: Path, tag: str
) -> None:
    with _launcher_data_home_lock():
        argus = _expect_foreign_argus_path(isolated_tmpdir, tag)
        if argus.exists():
            pytest.fail(f"unexpected pre-existing {argus}")
        argus.mkdir(parents=True, exist_ok=True)
        (argus / _LAUNCHER_OWNED).write_text("other-tag\n", encoding="utf-8")
        keep = argus / "sentinel-do-not-delete"
        keep.write_text("precious", encoding="utf-8")
        try:
            _release_data_home(argus, "my-tag", owned=True)
            assert keep.read_text(encoding="utf-8") == "precious"
        finally:
            _remove_foreign_argus(argus, keep, owned_marker=True)


def test_owned_argus_tree_is_removed_on_release(isolated_tmpdir: Path) -> None:
    tag = "release-check"
    with _launcher_data_home_lock():
        _expect_foreign_argus_path(isolated_tmpdir, tag)
        _data_home, argus, owned = _acquire_data_home(tag)
        assert owned
        probe = argus / "nanoclaw" / "probe"
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text("x", encoding="utf-8")
        _release_data_home(argus, tag, owned)
        assert not argus.exists()


def test_first_install_with_workers_uses_one_complete_version(env: Env) -> None:
    """`up --workers` sets up native artifacts from the selected release."""
    env.state["engine"] = "Ubuntu 24.04"
    _install_fake_argus_worker(env)
    try:
        r = env.run("up", "--workers")
        assert r.stderr == ""
        assert not env.state["volumes"]["argus-data"].get("db_created_empty")
        pulled = {c[1] for c in env.state["calls"] if c[0] == "pull"}
        assert f"{NATIVE_AGENT}:v0.8.0" in pulled
        assert not any(p.endswith((":v0.7.0", ":latest")) for p in pulled)
        assert env.config()["ARGUS_VERSION"] == "v0.8.0"
        assert env.config()["ARGUS_WORKER_MODE"] == "native"
        assert "ARGUS_CREDENTIAL_PROXY_PORT" in arg_env(env.run_args())
    finally:
        _stop_fake_worker(env)


@pytest.mark.parametrize("missing", [NATIVE_AGENT])
def test_first_install_refuses_a_latest_release_without_worker_images(
    env: Env, missing: str
) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    env.state["missing_images"] = [f"{missing}:v0.8.0"]
    _install_fake_argus_worker(env)
    r = env.run("up", "--workers", ok=False)
    assert f"no worker agent image {missing}:v0.8.0" in r.stderr
    assert not any(c[0] == "stop" for c in env.state["calls"])


# -- native workers (docs/specs/native-worker.spec.md 3.3, 3.6) ---------------


def _install_fake_argus_worker(env: Env) -> Path:
    captured = env.tmp / "fake-argus-worker-env.json"
    worker = env.bin / "argus-worker"
    worker.write_text(
        f"""#!{sys.executable}
import json, os, signal, sys, time
part = {str(captured)!r} + ".tmp"
payload = {{k: v for k, v in os.environ.items() if k.startswith("ARGUS_")}}
payload["_ARGV"] = sys.argv[1:]
with open(part, "w") as f:
    json.dump(payload, f)
os.replace(part, {str(captured)!r})
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
signal.signal(signal.SIGUSR2, lambda *_: None)
while True:
    time.sleep(0.1)
"""
    )
    worker.chmod(0o755)
    return captured


def _stop_fake_worker(env: Env) -> None:
    for name in ("worker-supervisor.pid", "worker.pid"):
        pid_file = env.home / name
        if not pid_file.exists():
            continue
        try:
            pid = int(pid_file.read_text().strip())
        except ValueError:
            continue
        with suppress(ProcessLookupError):
            os.kill(pid, 9)


def test_non_native_install_never_opens_credential_proxy(env: Env) -> None:
    env.install("v0.8.0")
    e = arg_env(env.run_args())
    for name in (
        "ARGUS_CREDENTIAL_PROXY_BIND",
        "ARGUS_CREDENTIAL_PROXY_PORT",
        "ARGUS_CREDENTIAL_PROXY_ADVERTISE",
    ):
        assert name not in e
    assert not any(":10256" in a for a in env.run_args())


def test_native_worker_setup_requires_argus_worker_on_path(env: Env) -> None:
    env.install("v0.8.0")
    r = env.run("worker", "setup", "--native", "-y", ok=False)
    assert "argus-worker was not found on PATH" in r.stderr
    assert "uv tool install ./apps/worker" in r.stderr
    assert env.config()["ARGUS_WORKERS"] == "0"
    assert env.config().get("ARGUS_WORKER_MODE", "") == ""


def test_worker_setup_defaults_to_native(env: Env) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    try:
        r = env.run("worker", "setup", "-y")
        assert "Native workers are set up" in r.stdout
        assert env.config()["ARGUS_WORKER_MODE"] == "native"
        assert "argus-onecli" not in env.state["containers"]
        assert "ARGUS_CREDENTIAL_PROXY_PORT" in arg_env(env.run_args())
    finally:
        _stop_fake_worker(env)


def test_native_worker_setup_uses_locally_built_image_without_pull(env: Env) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    env.state["images"].append(f"{NATIVE_AGENT}:v0.8.0")
    env.state["pull_fails"] = True
    try:
        r = env.run("worker", "setup", "--native", "-y")
        assert "Native workers are set up" in r.stdout
        pulls = [c for c in env.state["calls"] if c and c[0] == "pull"]
        assert not any(c[1] == f"{NATIVE_AGENT}:v0.8.0" for c in pulls)
    finally:
        _stop_fake_worker(env)


def test_native_worker_setup_missing_image_names_build_command(env: Env) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    env.state["missing_images"].append(NATIVE_AGENT)
    r = env.run("worker", "setup", "--native", "-y", ok=False)
    expected = f"deploy/worker-agent/build.sh {NATIVE_AGENT}:v0.8.0"
    assert expected in r.stderr
    assert env.config().get("ARGUS_WORKER_MODE", "") == ""


def test_native_worker_setup_pulls_the_published_image(env: Env) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    try:
        r = env.run("worker", "setup", "--native", "-y")
        assert "Native workers are set up" in r.stdout
        assert ["pull", f"{NATIVE_AGENT}:v0.8.0"] in env.state["calls"]
        assert f"{NATIVE_AGENT}:v0.8.0" in env.state["images"]
    finally:
        _stop_fake_worker(env)


def test_native_worker_setup_refuses_a_pulled_image_with_another_version(
    env: Env,
) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    env.state["pull_labels"] = {NATIVE_AGENT: "v0.7.0"}
    r = env.run("worker", "setup", "--native", "-y", ok=False)
    assert "labelled 'v0.7.0', not v0.8.0" in r.stderr
    assert f"{NATIVE_AGENT}:v0.8.0" not in env.state["images"]
    assert env.config().get("ARGUS_WORKER_MODE", "") == ""


def test_native_worker_setup_offline_falls_back_to_the_local_build_message(
    env: Env,
) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    env.state["pull_fails"] = True
    r = env.run("worker", "setup", "--native", "-y", ok=False)
    assert f"deploy/worker-agent/build.sh {NATIVE_AGENT}:v0.8.0" in r.stderr


def test_native_worker_setup_configures_proxy_pool_and_process(env: Env) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    env.install("v0.8.0")
    captured = _install_fake_argus_worker(env)
    try:
        r = env.run("worker", "setup", "--native", "-y")
        assert "Native workers are set up" in r.stdout
        cfg = env.config()
        assert cfg["ARGUS_WORKERS"] == "1"
        assert cfg["ARGUS_WORKER_MODE"] == "native"
        assert cfg["ARGUS_DOCKER"] == "1"

        # No OneCLI containers, networks, volumes, or secrets in native mode.
        assert "argus-onecli" not in env.state["containers"]
        assert "argus-onecli-db" not in env.state["containers"]
        assert "argus-onecli-data" not in env.state["volumes"]
        assert "argus-onecli-pg" not in env.state["volumes"]
        assert env.state["networks"] == []
        assert not (env.home / "onecli.env").exists()

        args = env.run_args()
        e = arg_env(args)
        ws_dir = env.data_home / "argus" / "workspaces"
        # The API binds its own container address, resolved by the entrypoint; the
        # launcher passes only the port and never a bridge, loopback or wildcard bind.
        assert "ARGUS_CREDENTIAL_PROXY_BIND" not in e
        assert e["ARGUS_CREDENTIAL_PROXY_PORT"] == "10256"
        assert e["ARGUS_CREDENTIAL_PROXY_ADVERTISE"] == "172.17.0.1:10256"
        assert not any("0.0.0.0" in a for a in args)
        assert e["ARGUS_WORKER_AGENT_IMAGE"] == f"{NATIVE_AGENT}:v0.8.0"
        assert e["ARGUS_WORKER_WORKSPACES_ROOT"] == str(ws_dir)
        ckpt_dir = env.data_home / "argus" / "checkpoints"
        wsr_dir = env.data_home / "argus" / "workspace-recovery"
        # Created like the workspaces root: by the launcher's user, never by Docker.
        for d in (ckpt_dir, wsr_dir):
            assert d.is_dir()
            assert d.stat().st_uid == ws_dir.stat().st_uid == os.getuid()
        assert wsr_dir.stat().st_mode & 0o777 == ws_dir.stat().st_mode & 0o777
        # argus-worker refuses a checkpoint store open to other users.
        assert ckpt_dir.stat().st_mode & 0o777 == 0o700
        # The API lists the recovery store at the host path.
        assert f"{wsr_dir}:{wsr_dir}" in args
        assert "ARGUS_NANOCLAW_ONECLI_URL" not in e
        assert "127.0.0.1:10256:10256" in args
        assert "172.17.0.1:10256:10256" in args

        pool = env.state["pools"]["native"]
        assert pool["runtime"] == "worker"
        assert pool["template"] == "native-worker"
        assert pool["image"] == f"{NATIVE_HOST}:v0.8.0"
        assert pool["worker"]["agent_image"] == f"{NATIVE_AGENT}:v0.8.0"
        assert pool["worker"]["workspaces_root"] == str(ws_dir)
        assert pool["worker"]["checkpoint_dir"] == str(ckpt_dir)
        assert pool["worker"]["workspace_recovery_dir"] == str(wsr_dir)
        assert pool["worker"]["keep_alive"] is True

        pid = int((env.home / "worker-supervisor.pid").read_text().strip())
        assert (
            oct((env.home / "worker-supervisor.env").stat().st_mode & 0o777) == "0o600"
        )
        deadline = __import__("time").monotonic() + 3.0
        while not captured.is_file() and __import__("time").monotonic() < deadline:
            __import__("time").sleep(0.02)
        assert captured.is_file(), (env.home / "worker-supervisor.log").read_text()
        worker_env = json.loads(captured.read_text())
        assert worker_env["_ARGV"] == ["supervisor"]
        assert worker_env["ARGUS_SUPERVISOR_TOKEN"] == "argus_sup_fake"
        assert "argus_admin_generated" not in worker_env.values()
        assert worker_env["ARGUS_POOL_NAME"] == "native"
        assert worker_env["ARGUS_WORKERS_DIR"] == str(env.home / "workers")

        status = env.run("worker", "status")
        assert "Worker mode:   native" in status.stdout
        assert f"Checkpoints:   {ckpt_dir}" in status.stdout
        assert f"Recovery:      {wsr_dir}" in status.stdout
        assert "Proxy bind:    container address, port 10256" in status.stdout
        assert "Proxy advertise: 172.17.0.1:10256" in status.stdout
        assert f"Supervisor:    running (pid {pid}" in status.stdout

        _stop_fake_worker(env)
        stopped_status = env.run("worker", "status")
        assert "Supervisor:    stopped" in stopped_status.stdout
    finally:
        _stop_fake_worker(env)


@pytest.mark.parametrize(("status", "ok"), [("404", True), ("500", False)])
def test_only_a_release_without_supervisor_tokens_gets_the_admin_token(
    env: Env, status: str, ok: bool
) -> None:
    env.install("v0.8.0")
    env.state["supervisor_token_status"] = status
    _install_fake_argus_worker(env)
    try:
        r = env.run("worker", "setup", "--native", "-y", ok=ok)
        written = env.home / "worker-supervisor.env"
        if ok:
            assert (
                "ARGUS_SUPERVISOR_TOKEN='argus_admin_generated'" in written.read_text()
            )
        else:
            assert "supervisor token (HTTP 500)" in r.stderr
            assert not written.exists()
    finally:
        _stop_fake_worker(env)


def test_an_admin_token_with_quotes_reaches_the_api(env: Env) -> None:
    env.install("v0.8.0")
    env.state["token"] = 'pre"set\\ $HOME `id`'
    _install_fake_argus_worker(env)
    try:
        env.run("worker", "setup", "--native", "-y")
        env.run("worker", "scale", "2")
        assert env.state["pools"]["native"]["desired_replicas"] == 2
    finally:
        _stop_fake_worker(env)


ARCHIVE_VAR = "ARGUS_WORKSPACE_CLEANUP_ARCHIVE_ROOT"


def _archive_env(env: Env, *values: object) -> None:
    env.home.mkdir(exist_ok=True)
    (env.home / "extra.env").write_text("".join(f"{ARCHIVE_VAR}={v}\n" for v in values))


def test_the_cleanup_archive_is_mounted_at_its_path_on_every_recreation(
    env: Env,
) -> None:
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    archive = env.tmp / "cleanup archive"
    archive.mkdir(mode=0o700)
    _archive_env(env, "/stale", archive)
    mount = f"type=bind,source={archive},target={archive}"
    try:
        for command in (("worker", "setup", "-y"), ("up", "--no-tray")):
            env.run(*command)
            args = env.run_args()
            assert args[args.index("--mount") + 1] == mount
            e = arg_env(args)
            assert e[ARCHIVE_VAR] == str(archive)
            ws = env.data_home / "argus" / "workspaces"
            assert e["ARGUS_WORKSPACE_CLEANUP_NATIVE_ROOT"] == str(ws)
        # Cleanup itself stays the operator's choice.
        assert not {k for k in e if k.startswith("ARGUS_WORKSPACE_CLEANUP")} - {
            ARCHIVE_VAR,
            "ARGUS_WORKSPACE_CLEANUP_NATIVE_ROOT",
        }
    finally:
        _stop_fake_worker(env)


@pytest.mark.parametrize(
    ("case", "says"),
    [
        ("relative", "absolute path"),
        ("slash", "absolute path of a directory"),
        ("comma", "absolute path of a directory"),
        ("container_path", "belongs to the Argus container"),
        ("missing", "not an existing directory"),
        ("file", "not an existing directory"),
        ("symlink", "real path"),
        ("dotdot", "real path"),
        ("inside_workspaces", "overlaps"),
        ("holds_workspaces", "overlaps"),
        ("inside_recovery", "overlaps"),
        ("holds_config", "overlaps"),
        ("inside_removed_by_uninstall", "overlaps"),
        ("group_writable", "writable by that user alone"),
        ("read_only", "writable by that user alone"),
        ("another_owner", "must belong to uid"),
    ],
)
def test_an_unsafe_cleanup_archive_is_refused_before_argus_stops(
    env: Env, case: str, says: str
) -> None:
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    good = env.tmp / "archive"
    good.mkdir(mode=0o700)
    data = env.data_home / "argus"
    path = {
        "relative": "archive",
        "slash": "/",
        "comma": f"{good},readonly",
        "container_path": "/data/archive",
        "missing": env.tmp / "nope",
        "file": env.tmp / "file",
        "symlink": env.tmp / "link",
        "dotdot": f"{good}/../archive",
        "inside_workspaces": data / "workspaces" / "archive",
        "holds_workspaces": data,
        "inside_recovery": data / "workspace-recovery" / "archive",
        "holds_config": env.home.parent,
        "inside_removed_by_uninstall": data / "security" / "archive",
    }.get(case, good)
    (env.tmp / "file").write_text("")
    (env.tmp / "link").symlink_to(good)
    if case.startswith("inside"):
        Path(path).mkdir(parents=True)
    if case == "group_writable":
        good.chmod(0o770)
    elif case == "read_only":
        good.chmod(0o500)
    elif case == "another_owner":
        # The same check, when Argus runs as the image's user instead.
        env.state["security"] = "[name=rootless]"
    _archive_env(env, path)
    before = env.run_args()
    r = env.run("worker", "setup", "-y", ok=False)
    assert says in r.stderr
    assert env.run_args() == before
    assert env.state["containers"]["argus"]["running"] is True
    assert env.config()["ARGUS_WORKERS"] == "0"
    assert not (env.tmp / "nope").exists()


def test_a_redirected_or_shared_workspaces_root_is_not_offered_to_cleanup(
    env: Env,
) -> None:
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    ws = env.data_home / "argus" / "workspaces"
    real = env.tmp / "elsewhere"
    real.mkdir()
    ws.parent.mkdir(exist_ok=True)
    ws.symlink_to(real)
    try:
        r = env.run("worker", "setup", "-y")
        assert "Workspace cleanup stays unavailable" in r.stdout
        e = arg_env(env.run_args())
        # Passed empty: a value in extra.env cannot stand in for the check.
        assert e["ARGUS_WORKSPACE_CLEANUP_NATIVE_ROOT"] == ""
        ws.unlink()
        ws.mkdir()
        ws.chmod(0o777)
        env.run("up", "--no-tray")
        e = arg_env(env.run_args())
        assert e["ARGUS_WORKSPACE_CLEANUP_NATIVE_ROOT"] == ""
    finally:
        _stop_fake_worker(env)


NOBODY = "65534:65534"
ME = f"{os.getuid()}:{os.getgid()}"


def test_native_workers_run_argus_as_the_launchers_user_and_back(env: Env) -> None:
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    volume = env.state["volumes"]["argus-data"]
    assert volume["owner"] == NOBODY and "--user" not in env.run_args()
    try:
        # Interrupted: Argus does not start on a half-moved volume, `up` finishes it.
        env.state["chown_fails"] = True
        r = env.run("worker", "setup", "-y", ok=False)
        assert "run `argus up` to finish the change" in r.stderr
        assert "argus" not in env.state["containers"]
        env.run("up")
        args = env.run_args()
        assert args[args.index("--user") + 1] == ME
        uid, gid = ME.split(":")
        assert f"/var/lib/argus:mode=0700,uid={uid},gid={gid}" in args
        assert env.state["volumes"]["argus-data"]["owner"] == ME
        backups = env.backups()
        assert backups  # made before the change
        assert f"Argus user:    {ME}" in env.run("worker", "status").stdout

        env.run("up")
        env.run("backup")
        assert len(env.backups()) <= len(backups) + 1  # no change, no backup of its own

        env.run("worker", "remove")
        assert env.state["volumes"]["argus-data"]["owner"] == NOBODY
        assert "--user" not in env.run_args()
    finally:
        _stop_fake_worker(env)


@pytest.mark.parametrize(
    ("security", "starts"), [("[name=seccomp name=userns]", True), ("[]", False)]
)
def test_argus_keeps_the_images_user_unless_container_uids_are_the_hosts(
    env: Env, security: str, starts: bool
) -> None:
    env.install("v0.8.0")
    env.state["security"] = security
    _install_fake_argus_worker(env)
    try:
        r = env.run("worker", "setup", "-y", ok=starts)
        assert env.state["volumes"]["argus-data"]["owner"] == NOBODY
        if starts:
            assert "--user" not in env.run_args()
            assert "cannot preserve" in env.run("worker", "status").stdout
        else:  # an engine that is still starting: no guess
            assert "security options" in r.stderr
    finally:
        _stop_fake_worker(env)


def test_a_rollback_to_an_older_launcher_gives_the_volume_back(env: Env) -> None:
    env.install("v0.7.0")
    # A launcher from before the owner could change.
    env.launcher.write_text(env.launcher.read_text().replace("volume_user", "vol_user"))
    env.state["broken"] = ["v0.8.0"]
    _install_fake_argus_worker(env)
    conf = env.home / "argus.env"
    conf.write_text(conf.read_text().replace("ARGUS_WORKERS='0'", "ARGUS_WORKERS='1'"))
    try:
        r = env.run("update", "-y", ok=False)
        assert "Rolled back" in r.stderr
        assert env.state["volumes"]["argus-data"]["owner"] == NOBODY
        assert "--user" not in env.run_args()
    finally:
        _stop_fake_worker(env)


def _native_seccomp_path(env: Env) -> Path:
    return (
        env.data_home
        / "argus"
        / "security"
        / "v0.8.0"
        / "argus-codex-worker.seccomp.json"
    )


def _native_worker_env_file(env: Env, seccomp: str | None) -> tuple[str, str]:
    """Run native setup (with the given seccomp file content, or none); return worker.env and status."""
    env.state["engine"] = "Ubuntu 24.04"
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    target = _native_seccomp_path(env)
    if seccomp is not None:
        target.parent.mkdir(parents=True)
        target.write_text(seccomp)
    try:
        env.run("worker", "setup", "--native", "-y")
        text = (env.home / "worker-supervisor.env").read_text()
        assert (
            oct((env.home / "worker-supervisor.env").stat().st_mode & 0o777) == "0o600"
        )
        return text, env.run("worker", "status").stdout
    finally:
        _stop_fake_worker(env)


VALID_SECCOMP = json.dumps(
    {
        "defaultAction": "SCMP_ACT_ERRNO",
        "syscalls": [{"names": ["unshare"], "action": "SCMP_ACT_ALLOW"}],
    }
)
CLAUDE_ONLY_KEYS = [
    "ARGUS_URL",
    "ARGUS_SUPERVISOR_TOKEN",
    "ARGUS_POOL_NAME",
    "ARGUS_WORKERS_DIR",
    "ARGUS_WORKER_BIN",
]


def _keys(text: str) -> list[str]:
    return [line.split("=", 1)[0] for line in text.splitlines() if line]


def test_native_worker_env_enables_codex_bwrap_with_a_valid_seccomp_file(
    env: Env,
) -> None:
    text, status = _native_worker_env_file(env, VALID_SECCOMP)
    path = _native_seccomp_path(env)
    assert path.is_absolute()
    assert "ARGUS_WORKER_CODEX_BWRAP='1'\n" in text
    assert f"ARGUS_WORKER_SECCOMP='{path}'\n" in text
    assert _keys(text) == [
        *CLAUDE_ONLY_KEYS,
        "ARGUS_WORKER_CODEX_BWRAP",
        "ARGUS_WORKER_SECCOMP",
    ]
    assert "Codex sandbox: enabled" in status
    assert not (env.home / "worker.codex-refusal").exists()


def test_native_worker_setup_extracts_codex_seccomp_from_agent_image(env: Env) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    env.state["agent_seccomp"] = VALID_SECCOMP
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    path = _native_seccomp_path(env)
    assert not path.exists()
    try:
        env.run("worker", "setup", "-y")
        assert path.read_text() == VALID_SECCOMP
        text = (env.home / "worker-supervisor.env").read_text()
        assert "ARGUS_WORKER_CODEX_BWRAP='1'\n" in text
        assert f"ARGUS_WORKER_SECCOMP='{path}'\n" in text
        assert "Codex sandbox: enabled" in env.run("worker", "status").stdout
    finally:
        _stop_fake_worker(env)


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (None, "missing or unreadable"),
        ("{not json", "not valid JSON"),
        ("[1]", "not a JSON object"),
        (
            json.dumps({"defaultAction": "SCMP_ACT_ERRNO", "syscalls": []}),
            "no syscall rules",
        ),
        (
            json.dumps(
                {"defaultAction": "SCMP_ACT_ALLOW", "syscalls": [{"names": ["x"]}]}
            ),
            "defaultAction does not deny",
        ),
    ],
)
def test_native_worker_env_refuses_codex_when_seccomp_is_missing_or_invalid(
    env: Env, content: str | None, reason: str
) -> None:
    text, status = _native_worker_env_file(env, content)
    assert "CODEX_BWRAP" not in text
    assert "SECCOMP" not in text
    # Claude-only generation is unchanged: exactly the pre-existing keys.
    assert _keys(text) == CLAUDE_ONLY_KEYS
    assert "Codex sandbox: refused" in status
    assert reason in status
    assert reason in (env.home / "worker.codex-refusal").read_text()


def test_native_worker_setup_refused_on_docker_desktop(env: Env) -> None:
    env.state["engine"] = "Docker Desktop"
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    r = env.run("worker", "setup", "--native", "-y", ok=False)
    assert "not supported on Docker Desktop" in r.stderr
    assert env.config().get("ARGUS_WORKER_MODE", "") == ""
    assert not any(":10256" in a for a in env.run_args())


def test_native_worker_remove_and_purge_cleans_onecli_leftovers(env: Env) -> None:
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    # Seed leftover launcher-owned OneCLI artifacts from an older install.
    env.state["containers"]["argus-onecli"] = {
        "image": "onecli:old",
        "running": True,
        "mounts": [],
        "env": [],
        "labels": dict(_LAUNCHER_GATEWAY_LABELS),
    }
    env.state["volumes"]["argus-onecli-data"] = {"db": "", "files": []}
    env.state["volumes"]["argus-onecli-pg"] = {"db": "", "files": []}
    env.state["networks"].append("argus-onecli-control")
    env.state["network_labels"] = {
        "argus-onecli-control": dict(_LAUNCHER_GATEWAY_LABELS)
    }
    try:
        env.run("worker", "setup", "--native", "-y")
        pid = int((env.home / "worker-supervisor.pid").read_text().strip())

        rm_res = env.run("worker", "remove", "--purge")
        assert "Removed the native workers" in rm_res.stdout
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert not (env.home / "worker-supervisor.pid").exists()
        assert not (env.home / "worker-supervisor.env").exists()
        assert not (env.home / "workers").exists()
        assert not (env.data_home / "argus" / "workspaces").exists()
        assert "argus-onecli" not in env.state["containers"]
        assert "argus-onecli-data" not in env.state["volumes"]
        assert "argus-onecli-pg" not in env.state["volumes"]
        assert env.state["networks"] == []
        cfg = env.config()
        assert cfg["ARGUS_WORKERS"] == "0"
        assert cfg.get("ARGUS_WORKER_MODE", "") == ""
        assert "ARGUS_CREDENTIAL_PROXY_BIND" not in arg_env(env.run_args())
    finally:
        _stop_fake_worker(env)


def test_native_worker_setup_count_scale_force_status_and_logs(env: Env) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    env.install("v0.8.0")
    _install_fake_argus_worker(env)
    try:
        r = env.run("worker", "setup", "--count", "3", "-y")
        assert "count: 3" in r.stdout
        assert env.config()["ARGUS_WORKER_COUNT"] == "3"
        pool = env.state["pools"]["native"]
        assert pool["desired_replicas"] == 3
        assert pool["max_replicas"] == 4

        # Graceful scale down.
        s1 = env.run("worker", "scale", "2")
        assert "drain gracefully" in s1.stdout
        assert env.config()["ARGUS_WORKER_COUNT"] == "2"
        assert env.state["api_calls"][-1] == [
            "POST",
            "/api/pools/native/scale",
            {"desired_replicas": 2, "force": False},
        ]

        # Force scale down.
        s2 = env.run("worker", "scale", "1", "--force")
        assert "immediately" in s2.stdout
        assert env.config()["ARGUS_WORKER_COUNT"] == "1"
        assert env.state["api_calls"][-1] == [
            "POST",
            "/api/pools/native/scale",
            {"desired_replicas": 1, "force": True},
        ]

        # Status lists workers from workers/state.json.
        wdir = env.home / "workers"
        wdir.mkdir(exist_ok=True)
        (wdir / "state.json").write_text(
            json.dumps(
                {
                    "supervisor_pid": os.getpid(),
                    "workers": [
                        {
                            "slot": "native",
                            "agent_name": "atlas",
                            "pid": os.getpid(),
                            "draining": False,
                        },
                        {
                            "slot": "native-2",
                            "agent_name": "lyra",
                            "pid": os.getpid(),
                            "draining": True,
                        },
                    ],
                }
            )
        )
        st = env.run("worker", "status")
        assert "Workers:       2 running" in st.stdout
        assert "native (atlas)" in st.stdout
        assert "native-2 (lyra)" in st.stdout and "state=draining" in st.stdout

        # Logs reads slot 1, slot 2, and supervisor logs.
        (wdir / "native.log").write_text("slot-1-line\n")
        (wdir / "native-2.log").write_text("slot-2-line\n")
        (env.home / "worker-supervisor.log").write_text("supervisor-line\n")
        assert "slot-1-line" in env.run("worker", "logs").stdout
        assert "slot-2-line" in env.run("worker", "logs", "2").stdout
        assert "supervisor-line" in env.run("worker", "logs", "supervisor").stdout
    finally:
        _stop_fake_worker(env)


# -- the worker venv from the release wheelhouse (native-worker.spec.md 3.1) ----

WORKER_TEMPLATE = f"""#!{sys.executable}
import json, os, signal, sys, time
if "--version" in sys.argv:
    print("argus-worker @VERSION@")
    sys.exit(0)
captured = os.environ["FAKE_WORKER_CAPTURE"]
with open(captured + ".tmp", "w") as f:
    json.dump({{k: v for k, v in os.environ.items() if k.startswith("ARGUS_")}} | {{"VENV_VERSION": "@VERSION@"}}, f)
os.replace(captured + ".tmp", captured)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True:
    time.sleep(0.1)
"""

FAKE_UV = r"""
import os, shutil, stat, sys
argv = sys.argv[1:]
with open(os.environ["FAKE_UV_LOG"], "a") as f:
    f.write(" ".join(argv) + "\n")
args = [a for a in argv if a not in ("-q", "--relocatable")]
if args[0] == "venv":
    target = args[-1]
    os.makedirs(target + "/bin")
    open(target + "/bin/python", "w").close()
    sys.exit(0)
if args[:2] == ["pip", "install"] and "--no-index" in args:
    venv = os.path.dirname(os.path.dirname(args[args.index("--python") + 1]))
    wheels = args[args.index("--find-links") + 1]
    spec = args[-1]
    version = spec.split("==")[1]
    if not any(n.startswith("argus_worker-" + version) for n in os.listdir(wheels)):
        sys.exit("no matching wheel for " + spec)
    version = os.environ.get("FAKE_UV_REPORTS", version)
    body = open(os.environ["FAKE_WORKER_TEMPLATE"]).read().replace("@VERSION@", version)
    dst = venv + "/bin/argus-worker"
    open(dst, "w").write(body)
    os.chmod(dst, 0o755)
    sys.exit(0)
sys.exit("fake uv: unexpected " + repr(argv))
"""


def _publish_wheelhouse(env: Env, version: str, *, corrupt: bool = False) -> None:
    """A release asset tarball of one fake wheel, with its checksum, for this machine."""
    assets = env.tmp / "release-assets"
    assets.mkdir(exist_ok=True)
    stage = env.tmp / f"stage-{version}"
    (stage / "wheelhouse").mkdir(parents=True)
    (
        stage
        / "wheelhouse"
        / f"argus_worker-{version.removeprefix('v')}-py3-none-any.whl"
    ).write_text("wheel")
    arch = "arm64" if os.uname().machine in ("aarch64", "arm64") else "amd64"
    name = f"argus-worker-wheelhouse-{version}-{arch}.tar.gz"
    subprocess.run(
        ["tar", "-czf", str(assets / name), "-C", str(stage), "wheelhouse"], check=True
    )
    digest = hashlib.sha256((assets / name).read_bytes()).hexdigest()
    if corrupt:
        digest = "0" * 64
    (assets / f"{name}.sha256").write_text(f"{digest}  {name}\n")
    env.state["release_assets"] = str(assets)


def _install_fake_uv(env: Env) -> Path:
    (env.tmp / "uv.py").write_text(FAKE_UV)
    (env.tmp / "worker-template.py").write_text(WORKER_TEMPLATE)
    log = env.tmp / "uv.log"
    uv = env.bin / "uv"
    uv.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{env.tmp / "uv.py"}" "$@"\n')
    uv.chmod(0o755)
    return log


def _venv_env(env: Env, **extra: str) -> dict[str, str]:
    return {
        "FAKE_UV_LOG": str(env.tmp / "uv.log"),
        "FAKE_WORKER_TEMPLATE": str(env.tmp / "worker-template.py"),
        "FAKE_WORKER_CAPTURE": str(env.tmp / "venv-worker-env.json"),
        **extra,
    }


def _wait_for(path: Path) -> dict:
    deadline = time.monotonic() + 5.0
    # check-tests: allow poll-loop — the detached fake worker has no completion signal
    while not path.is_file() and time.monotonic() < deadline:
        # check-tests: allow sleep — same wait for the worker's capture file
        time.sleep(0.02)
    return json.loads(path.read_text())


def _venv_setup(env: Env, version: str = "v0.8.0") -> None:
    """A native install at `version` whose worker runs from the wheelhouse venv."""
    env.state["engine"] = "Ubuntu 24.04"
    env.install(version)
    _publish_wheelhouse(env, version)
    _install_fake_uv(env)
    env.run("worker", "setup", "--native", "-y", extra_env=_venv_env(env))


def test_native_setup_installs_the_released_worker_into_a_private_venv(
    env: Env,
) -> None:
    try:
        _venv_setup(env)
        venv = env.home / "worker-venv"
        assert (venv / "bin" / "argus-worker").is_file()
        assert not list(env.home.glob("worker-venv.*"))
        assert not list(env.home.glob("worker-wheelhouse.*"))
        log = (env.tmp / "uv.log").read_text()
        assert "--python 3.12" in log
        assert "--no-index" in log and "argus-worker==0.8.0" in log
        # The supervisor runs from the venv, not from PATH.
        assert _wait_for(env.tmp / "venv-worker-env.json")["VENV_VERSION"] == "0.8.0"
        status = env.run("worker", "status").stdout
        assert f"Worker venv:   {venv} (argus-worker 0.8.0)" in status
    finally:
        _stop_fake_worker(env)


def test_native_setup_refuses_a_wheelhouse_that_fails_its_checksum(env: Env) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    env.install("v0.8.0")
    _publish_wheelhouse(env, "v0.8.0", corrupt=True)
    _install_fake_uv(env)
    _install_fake_argus_worker(env)  # PATH is no way around a bad checksum
    r = env.run("worker", "setup", "--native", "-y", ok=False, extra_env=_venv_env(env))
    assert "does not match its checksum" in r.stderr
    assert not (env.home / "worker-venv").exists()
    assert not list(env.home.glob("worker-wheelhouse.*"))
    assert env.config().get("ARGUS_WORKER_MODE", "") == ""


def test_native_setup_without_uv_says_how_to_get_it(env: Env) -> None:
    env.state["engine"] = "Ubuntu 24.04"
    env.install("v0.8.0")
    _publish_wheelhouse(env, "v0.8.0")
    r = env.run("worker", "setup", "--native", "-y", ok=False)
    assert "uv is needed to install the worker venv of v0.8.0" in r.stderr
    assert "docs.astral.sh/uv" in r.stderr
    assert not (env.home / "worker-venv").exists()


def test_native_update_swaps_the_venv_with_the_worker_stopped(env: Env) -> None:
    try:
        _venv_setup(env, "v0.7.0")
        old_pid = int((env.home / "worker-supervisor.pid").read_text().strip())
        assert _wait_for(env.tmp / "venv-worker-env.json")["VENV_VERSION"] == "0.7.0"
        (env.tmp / "venv-worker-env.json").unlink()
        # A checkpoint saved before the update is still there for the next attempt.
        ckpt = env.data_home / "argus" / "checkpoints"
        saved = ckpt / "7d5a9084-06b1-487c-bf2c-f8c6be9615c1" / "manifest.json"
        saved.parent.mkdir(parents=True)
        saved.write_text("{}")
        _publish_wheelhouse(env, "v0.8.0")
        env.run("update", "-y", extra_env=_venv_env(env))
        assert env.config()["ARGUS_VERSION"] == "v0.8.0"
        with pytest.raises(ProcessLookupError):
            os.kill(old_pid, 0)
        after = _wait_for(env.tmp / "venv-worker-env.json")
        assert after["VENV_VERSION"] == "0.8.0"
        assert saved.read_text() == "{}"
        assert env.state["pools"]["native"]["worker"]["checkpoint_dir"] == str(ckpt)
        assert not list(env.home.glob("worker-venv.*"))
        status = env.run("worker", "status").stdout
        assert "(argus-worker 0.8.0)" in status
    finally:
        _stop_fake_worker(env)


def test_native_update_with_a_venv_that_reports_another_version_changes_nothing(
    env: Env,
) -> None:
    try:
        _venv_setup(env, "v0.7.0")
        _publish_wheelhouse(env, "v0.8.0")
        r = env.run(
            "update",
            "-y",
            ok=False,
            extra_env=_venv_env(env, FAKE_UV_REPORTS="0.0.1"),
        )
        assert "reports version '0.0.1', not 0.8.0" in r.stderr
        assert env.config()["ARGUS_VERSION"] == "v0.7.0"
        assert not list(env.home.glob("worker-venv.*"))
        assert (env.home / "worker-venv" / "bin" / "argus-worker").is_file()
        assert "Supervisor:    running" in env.run("worker", "status").stdout
    finally:
        _stop_fake_worker(env)


def test_native_start_refuses_a_venv_of_another_version(env: Env) -> None:
    try:
        _venv_setup(env, "v0.7.0")
        # No wheelhouse for the target: the old venv must not be reused silently.
        r = env.run("update", "-y", ok=False, extra_env=_venv_env(env))
        assert (
            "not 0.8.0" in r.stderr
            and "wheelhouse of v0.8.0 could not be downloaded" in r.stderr
        )
        assert env.config()["ARGUS_VERSION"] == "v0.7.0"
    finally:
        _stop_fake_worker(env)


@pytest.mark.parametrize("purge", [False, True])
def test_worker_remove_purge_deletes_the_venv(env: Env, purge: bool) -> None:
    try:
        _venv_setup(env)
        env.run("worker", "remove", *(["--purge"] if purge else []))
        assert (env.home / "worker-venv").exists() is not purge
    finally:
        _stop_fake_worker(env)


# -- worker migrate ----------------------------------------------------------------


def test_worker_migrate_is_a_noop_and_appears_in_usage(env: Env) -> None:
    env.install("v0.8.0")
    for args in (("worker", "migrate"), ("worker", "migrate", "--apply", "-y")):
        r = env.run(*args)
        assert "nothing to migrate" in r.stdout.lower()
    r = env.run("worker", "bogus", ok=False)
    assert "migrate" in r.stderr
