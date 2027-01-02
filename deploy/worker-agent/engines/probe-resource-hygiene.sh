#!/usr/bin/env bash
# Live check of the OOM-priority and CPU-count shims in disposable containers with a
# memory and a CPU quota (docs/specs/agent-resource-hygiene.spec.md). Needs Docker.
#   probe-resource-hygiene.sh IMAGE
# A Python process stands in for the harness and holds the most memory. Its shell
# command then allocates without bound. With the shim the kernel must kill the command
# and leave the harness; in the control run, without it, the harness is the victim.
set -euo pipefail
image="${1:?usage: probe-resource-hygiene.sh IMAGE}"

harness() { # harness BASH_ENV_VALUE
  docker run --rm -i --network none --user 1000:1000 \
    --memory 512m --memory-swap 512m --cpus 2 \
    --cap-drop=ALL --security-opt no-new-privileges \
    -e BASH_ENV="$1" --entrypoint python3 "$image" - <<'PY'
import os
import subprocess


def read(path):
    with open(path) as f:
        return f.read()


def shell(command):
    return subprocess.run(["bash", "-c", command], capture_output=True, text=True)


ballast = b"x" * (300 << 20)
seen = shell(
    "cat /proc/self/oom_score_adj; echo ${OMP_NUM_THREADS:-unset};"
    " python3 -c 'import os; print(os.cpu_count())';"
    " node -p 'require(\"os\").cpus().length'"
).stdout.split()
host = len(os.sched_getaffinity(0))
print("command score, OMP_NUM_THREADS, os.cpu_count(), os.cpus():", seen, flush=True)
hog = shell("exec python3 -c 'b = []\nwhile True: b.append(b\"x\" * (8 << 20))'")
events = dict(line.split() for line in read("/sys/fs/cgroup/memory.events").splitlines())
score = int(read("/proc/self/oom_score_adj"))
print(f"host CPUs {host}; allocation exit {hog.returncode};"
      f" oom_kill {events['oom_kill']}; harness score {score}")
assert host > 2, "the host needs more CPUs than the quota"
assert seen == ["500", "2", "2", "2"], seen
assert hog.returncode == -9, hog.returncode
assert int(events["oom_kill"]) >= 1, events
assert score == 0, score
PY
}

harness /usr/local/lib/argus/argus-oom-priority.sh
status=0
harness "" || status=$?
[[ "$status" == 137 ]] || {
  echo "control: without the shim the harness should be OOM-killed (137), got $status" >&2
  exit 1
}
echo "resource hygiene ok"
