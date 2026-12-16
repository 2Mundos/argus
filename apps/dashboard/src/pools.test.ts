import { describe, expect, it } from "vitest";
import { ApiError, type Pool } from "./api";
import { catalog } from "./catalogFixture";
import {
  buildPool,
  envPatch,
  imageChoices,
  imageRefError,
  parseEnv,
  poolErrors,
  toForm,
} from "./pools";

describe("envPatch", () => {
  const stored = { TOKEN: "***", MODE: "***" };

  it("sends nothing when every value is left redacted", () => {
    expect(envPatch(stored, { TOKEN: "***", MODE: "***" })).toBeUndefined();
  });

  it("sets changed and new values and removes dropped keys", () => {
    expect(envPatch(stored, { MODE: "slow", NEW: "1" })).toEqual({
      MODE: "slow",
      NEW: "1",
      TOKEN: null,
    });
  });

  it("never sends a literal ***, not even for a key that was not stored", () => {
    expect(envPatch({}, { MASK: "***" })).toBeUndefined();
    expect(JSON.stringify(envPatch(stored, { TOKEN: "***", NEW: "1" }))).not.toContain("***");
  });
});

describe("parseEnv", () => {
  it("accepts KEY=value lines, blank lines and values containing =", () => {
    expect(parseEnv("A=1\n\n B=x=y \nC=", {}).env).toEqual({ A: "1", B: "x=y", C: "" });
  });

  it("refuses instead of silently dropping a line", () => {
    expect(parseEnv("A=1\nnot a pair", {}).error).toMatch(/Line 2/);
    expect(parseEnv("1BAD=x", {}).error).toMatch(/Line 1/);
    expect(parseEnv("A=1\nA=2", {}).error).toMatch(/set twice/);
  });

  it("allows *** only for a stored key", () => {
    expect(parseEnv("TOKEN=***", { TOKEN: "***" }).error).toBeUndefined();
    expect(parseEnv("NEW=***", { TOKEN: "***" }).error).toMatch(/has none/);
  });
});

describe("imageRefError", () => {
  it.each([
    "argus-worker:dev",
    "ghcr.io/org/app:1.2",
    "localhost:5000/team/app",
    `repo/app@sha256:${"a".repeat(64)}`,
  ])("accepts %s", (ref) => expect(imageRefError(ref)).toBeUndefined());

  it.each(["", "  ", "Has Space:1", "UPPER:1", "bad ref", "-x", "a//b", "x".repeat(501)])(
    "rejects %j",
    (ref) => expect(imageRefError(ref)).toBeTruthy(),
  );
});

const workerPool = {
  name: "native",
  target: "docker",
  runtime: "worker",
  image: "worker:dev",
  capabilities: ["git"],
  agents_per_instance: 1,
  desired_replicas: 1,
  max_replicas: 3,
  env: { TOKEN: "***" },
  cpus: null,
  memory_mb: null,
  allow_mutable_images: false,
  docker: {
    host: null,
    network: "br0",
    extra_networks: [],
    extra_hosts: ["h:host-gateway"],
    runtime: "sysbox-runc",
  },
  kubernetes: null,
  worker: {
    agent_image: "agent:1",
    checkpoint_dir: null,
    keep_alive: true,
    repositories: { p: "https://example.com/r.git" },
    workspace_recovery_dir: null,
    workspaces_root: "/srv/workspaces",
  },
  template: "native-worker",
  version: "v1",
} as unknown as Pool;

describe("buildPool (edit)", () => {
  it("sends nothing for an untouched form", () => {
    const built = buildPool(workerPool, toForm(workerPool));
    expect(built.unchanged).toBe(true);
    expect(built.errors).toEqual({});
  });

  it("changing the agent image keeps every other worker option and leaves worker image alone", () => {
    const form = { ...toForm(workerPool), agentImage: "agent:2" };
    const { body } = buildPool(workerPool, form);
    expect(body).toEqual({ worker: { ...workerPool.worker, agent_image: "agent:2" } });
    expect(body).not.toHaveProperty("image");
  });

  it("changing the worker image sends only image, not worker", () => {
    const { body } = buildPool(workerPool, { ...toForm(workerPool), image: "worker:2" });
    expect(body).toEqual({ image: "worker:2" });
  });

  it("keeps docker.runtime and network when another docker field changes", () => {
    const { body } = buildPool(workerPool, { ...toForm(workerPool), extraHosts: "a:b" });
    expect(body).toEqual({
      docker: {
        host: null,
        network: "br0",
        extra_networks: [],
        extra_hosts: ["a:b"],
        runtime: "sysbox-runc",
      },
    });
  });

  it("never round-trips redacted env: untouched or *** values are not in the body", () => {
    const form = { ...toForm(workerPool), env: "TOKEN=***\nNEW=1", max: "5" };
    const { body } = buildPool(workerPool, form);
    expect(body).toEqual({ max_replicas: 5, env: { NEW: "1" } });
    expect(JSON.stringify(body)).not.toContain("***");
  });

  it("refuses *** for a key with no stored value", () => {
    const form = { ...toForm(workerPool), env: "TOKEN=***\nOTHER=***" };
    const built = buildPool(workerPool, form);
    expect(built.body).toBeUndefined();
    expect(built.errors.env).toMatch(/OTHER/);
  });

  it("keeps a stored image that is not in the catalog, and does not validate it", () => {
    const odd = { ...workerPool, image: "Weird Image" } as Pool;
    const built = buildPool(odd, { ...toForm(odd), max: "4" }, catalog());
    expect(built.errors).toEqual({});
    expect(built.body).toEqual({ max_replicas: 4 });
  });

  it("validates a changed manual image", () => {
    const built = buildPool(workerPool, { ...toForm(workerPool), image: "bad image" });
    expect(built.errors.image).toBeTruthy();
    expect(built.body).toBeUndefined();
  });

  it("refuses equal worker and agent images", () => {
    const same = buildPool(workerPool, { ...toForm(workerPool), agentImage: "worker:dev" });
    expect(same.errors.agentImage).toMatch(/different images/);
  });

  it("checks numbers", () => {
    const built = buildPool(workerPool, { ...toForm(workerPool), desired: "9", max: "3" });
    expect(built.errors.desired).toMatch(/cannot exceed/);
    expect(buildPool(workerPool, { ...toForm(workerPool), cpus: "0" }).errors.cpus).toBeTruthy();
  });
});

describe("buildPool (create)", () => {
  it("builds a plain pool with the full body and no redacted values", () => {
    const form = { ...toForm(), name: "p1", image: "echo:1", env: "A=1" };
    const { body, errors } = buildPool(undefined, form);
    expect(errors).toEqual({});
    expect(body).toMatchObject({
      target: "docker",
      image: "echo:1",
      env: { A: "1" },
      desired_replicas: 0,
      max_replicas: 3,
      docker: { host: null, network: null, extra_hosts: ["host.docker.internal:host-gateway"] },
    });
    expect(body).not.toHaveProperty("worker");
  });

  it("refuses a missing image, a bad name and *** values", () => {
    const { errors } = buildPool(undefined, { ...toForm(), name: "Bad Name", env: "A=***" });
    expect(Object.keys(errors).sort()).toEqual(["env", "image", "name"]);
  });
});

describe("imageChoices", () => {
  const plain = { runtime: "plain", target: "docker", dockerHost: "" } as const;

  it("offers verified Argus worker images for a plain docker pool, and no agent image", () => {
    const cat = catalog({ images: ["echo:1", "py:2"] });
    const host = imageChoices(cat, "host", plain);
    expect(host.kind === "options" && host.options.map((o) => o.value)).toEqual(["echo:1", "py:2"]);
    expect(imageChoices(cat, "agent", plain).kind).toBe("manual-only");
  });

  it("is empty when the catalog has nothing for the node", () => {
    const cat = catalog({ images: [] });
    const r = imageChoices(cat, "host", plain);
    expect(r.kind).toBe("empty");
  });

  it("is manual only on kubernetes and for an unknown Docker host", () => {
    const cat = catalog();
    expect(imageChoices(cat, "host", { ...plain, target: "kubernetes" }).kind).toBe("manual-only");
    expect(imageChoices(cat, "host", { ...plain, dockerHost: "ssh://x@y" }).kind).toBe(
      "manual-only",
    );
  });

  it("says so when the node is unreachable", () => {
    const cat = catalog();
    const [node] = cat.nodes;
    if (node) Object.assign(node, { available: false, error: "daemon down" });
    const r = imageChoices(cat, "host", plain);
    expect(r.kind === "empty" && r.reason).toMatch(/daemon down/);
  });
});

describe("poolErrors", () => {
  it("maps API field paths onto form fields", () => {
    const err = new ApiError(422, "validation_error", "rejected", [
      "worker.agent_image: String should have at least 1 character",
      "docker.extra_hosts.0: bad",
      "env.TOKEN: bad",
    ]);
    expect(poolErrors(err)).toEqual({
      agentImage: "String should have at least 1 character",
      extraHosts: "bad",
      env: "bad",
    });
  });

  it("falls back to a form-level message", () => {
    const err = new ApiError(403, "docker_socket_not_allowed", "needs opt-in");
    expect(poolErrors(err)).toEqual({ form: "needs opt-in" });
  });
});
