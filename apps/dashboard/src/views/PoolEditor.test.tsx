// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Pool, TemplateCatalog } from "../api";
import { catalog } from "../catalogFixture";
import { PoolEditor, resetSessionCatalogForTests } from "./PoolEditor";

const net = vi.hoisted(() => {
  const net = { handler: (_: Request): Response | Promise<Response> => new Response("{}") };
  globalThis.fetch = (async (input: Request) => net.handler(input)) as typeof fetch;
  const Base = globalThis.Request;
  globalThis.Request = class extends Base {
    constructor(input: RequestInfo | URL, init?: RequestInit) {
      // openapi-fetch passes AbortSignal from React effects; jsdom rejects cross-realm signals.
      const next = init?.signal ? { ...init, signal: undefined } : init;
      super(
        typeof input === "string" && input.startsWith("/") ? `http://localhost${input}` : input,
        next,
      );
    }
  } as typeof Request;
  return net;
});

afterEach(() => {
  cleanup();
  resetSessionCatalogForTests();
});

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

const plainPool = {
  name: "plain-1",
  target: "docker",
  runtime: "plain",
  image: "echo:1",
  capabilities: [],
  agents_per_instance: 1,
  desired_replicas: 1,
  max_replicas: 3,
  env: { TOKEN: "***" },
  cpus: 2,
  memory_mb: 512,
  allow_mutable_images: false,
  docker: {
    host: null,
    network: "br0",
    extra_networks: [],
    extra_hosts: ["h:host-gateway"],
    runtime: null,
  },
  kubernetes: null,
  worker: null,
  template: "argus-worker",
  status: "ok",
  last_error: null,
  live_instances: 0,
  version: "v1",
} as unknown as Pool;

const workerPool = {
  ...plainPool,
  name: "native",
  runtime: "worker",
  image: "argus-worker:dev",
  worker: {
    agent_image: "worker-agent:1",
    checkpoint_dir: null,
    keep_alive: true,
    repositories: {},
    workspace_recovery_dir: null,
    workspaces_root: "/srv/workspaces",
  },
  template: "native-worker",
} as unknown as Pool;

/** Serve the catalog for GET /api/fleet/templates; hand every other request to `other`. */
function serve(
  cat: TemplateCatalog | Response,
  other: (req: Request) => Response | Promise<Response> = () => json(plainPool),
) {
  const seen: Request[] = [];
  net.handler = (input) => {
    seen.push(input.clone());
    if (input.url.includes("/api/fleet/templates")) {
      return cat instanceof Response ? cat.clone() : json(cat);
    }
    return other(input);
  };
  return seen;
}
const writes = (seen: Request[]) => seen.filter((r) => r.method !== "GET");
const open = (p: Pool | undefined = plainPool) =>
  render(<PoolEditor pool={p} onClose={() => {}} />);
const ready = () => screen.findByRole("option", { name: "echo:1" });
const save = () => userEvent.click(screen.getByRole("button", { name: "Save" }));

describe("PoolEditor images", () => {
  it("labels the worker image and the worker agent image separately on a native worker pool", async () => {
    serve(catalog());
    open(workerPool);
    const workerImg = (await screen.findByLabelText("Worker image")) as HTMLInputElement;
    const agent = screen.getByLabelText("Worker agent image") as HTMLInputElement;
    expect(workerImg.value).toBe("argus-worker:dev");
    expect(agent.value).toBe("worker-agent:1");
    expect(
      screen.getByText(/worker image identifier recorded for this native worker pool/),
    ).toBeTruthy();
    expect(screen.getByText(/task agent containers the native worker starts/)).toBeTruthy();
  });

  it("changing only the agent image patches worker whole, with the version, and nothing else", async () => {
    const seen = serve(catalog(), () => json(workerPool));
    open(workerPool);
    const agent = (await screen.findByLabelText("Worker agent image")) as HTMLInputElement;
    await userEvent.clear(agent);
    await userEvent.type(agent, "worker-agent:2");
    await save();
    await waitFor(() => expect(writes(seen).length).toBe(1));
    const [req] = writes(seen);
    expect(req?.method).toBe("PATCH");
    expect(await req?.json()).toEqual({
      expected_version: "v1",
      worker: { ...workerPool.worker, agent_image: "worker-agent:2" },
    });
  });

  it("keeps a stored value that the catalog does not list and sends nothing for it", async () => {
    const odd = { ...plainPool, image: "legacy-worker:9" } as Pool;
    const seen = serve(catalog({ images: ["echo:1"] }));
    open(odd);
    await screen.findByRole("option", { name: /legacy-worker:9/ });
    const host = (await screen.findByLabelText("Host image")) as HTMLSelectElement;
    expect(host.value).toBe("legacy-worker:9");
    expect(
      within(host).getByRole("option", { name: /legacy-worker:9 \(current, not in the catalog\)/ }),
    ).toBeTruthy();
    fireEvent.change(screen.getByLabelText(/Max replicas/), { target: { value: "5" } });
    await save();
    await waitFor(() => expect(writes(seen).length).toBe(1));
    const body = await writes(seen)[0]?.json();
    expect(body).toEqual({ expected_version: "v1", max_replicas: 5 });
  });

  it("shows an error state, keeps the value, and offers manual entry and retry", async () => {
    const seen = serve(json({ detail: "boom" }, 500));
    open(workerPool);
    expect(await screen.findAllByText(/image catalog could not be loaded/)).toHaveLength(2);
    expect((screen.getByLabelText("Worker image") as HTMLInputElement).value).toBe(
      "argus-worker:dev",
    );
    expect((screen.getByLabelText("Worker agent image") as HTMLInputElement).value).toBe(
      "worker-agent:1",
    );
    const reads = seen.length;
    await userEvent.click(screen.getAllByRole("button", { name: "Retry loading the catalog" })[0]!);
    await waitFor(() => expect(seen.length).toBeGreaterThan(reads));
  });

  it("explains an empty catalog and keeps the stored value", async () => {
    serve(catalog({ images: [] }));
    open(plainPool);
    expect(await screen.findByText(/No Argus worker image was found on this node/)).toBeTruthy();
    expect((screen.getByLabelText("Host image") as HTMLInputElement).value).toBe("echo:1");
    expect(screen.queryByLabelText("Worker agent image")).toBeNull();
  });

  it("is manual-only on Kubernetes and says there is no verified list", async () => {
    const k8s = {
      ...plainPool,
      target: "kubernetes",
      kubernetes: { context: "c", namespace: "default" },
      docker: { host: null, network: null, extra_networks: [], extra_hosts: [], runtime: null },
    } as unknown as Pool;
    serve(catalog());
    open(k8s);
    expect(await screen.findByText(/does not list images in a Kubernetes cluster/)).toBeTruthy();
    expect(screen.getByLabelText("Host image").tagName).toBe("INPUT");
  });

  it("refuses equal worker and agent images on a native worker pool", async () => {
    const seen = serve(catalog(), () => json(workerPool));
    open(workerPool);
    const agent = (await screen.findByLabelText("Worker agent image")) as HTMLInputElement;
    await userEvent.clear(agent);
    await userEvent.type(agent, "argus-worker:dev");
    await save();
    expect(
      await screen.findByText(/The worker image and the agent image are different images/),
    ).toBeTruthy();
    expect(writes(seen)).toHaveLength(0);
  });

  it("rejects an invalid typed reference before sending", async () => {
    const seen = serve(catalog({ images: ["echo:1"] }));
    open();
    await ready();
    await userEvent.selectOptions(screen.getByLabelText("Host image"), "Other: type a reference…");
    const typed = screen.getByLabelText("Host image (typed reference)");
    await userEvent.clear(typed);
    await userEvent.type(typed, "not valid");
    await save();
    expect(await screen.findByText(/Not a valid image reference/)).toBeTruthy();
    expect(writes(seen)).toHaveLength(0);
  });
});

describe("PoolEditor env", () => {
  it("initialises env as *** and never sends it when unchanged or kept", async () => {
    const seen = serve(catalog());
    open();
    const env = screen.getByLabelText(/Environment/) as HTMLTextAreaElement;
    expect(env.value).toBe("TOKEN=***");
    fireEvent.change(env, { target: { value: "TOKEN=***\nNEW=1" } });
    await save();
    await waitFor(() => expect(writes(seen).length).toBe(1));
    const raw = await writes(seen)[0]?.text();
    expect(JSON.parse(raw ?? "")).toEqual({ expected_version: "v1", env: { NEW: "1" } });
    expect(raw).not.toContain("***");
  });

  it("does not save a *** value for a key that has no stored value", async () => {
    const seen = serve(catalog());
    open();
    fireEvent.change(screen.getByLabelText(/Environment/), {
      target: { value: "TOKEN=***\nOTHER=***" },
    });
    await save();
    expect(await screen.findByText(/OTHER has none/)).toBeTruthy();
    expect(writes(seen)).toHaveLength(0);
  });

  it("sends a pure no-op as no request", async () => {
    const seen = serve(catalog());
    const onClose = vi.fn();
    render(<PoolEditor pool={plainPool} onClose={onClose} />);
    await save();
    expect(onClose).toHaveBeenCalled();
    expect(writes(seen)).toHaveLength(0);
  });
});

describe("PoolEditor concurrency and server errors", () => {
  const stale = () =>
    json(
      {
        detail: {
          code: "stale_version",
          message: "pool changed",
          details: ["v2"],
        },
      },
      409,
    );

  it("on a stale version keeps the draft, explains it, and re-bases on request", async () => {
    let latest = { ...plainPool, version: "v2", max_replicas: 9, desired_replicas: 2 } as Pool;
    let patches = 0;
    const seen = serve(catalog(), (req) => {
      if (req.method === "PATCH") {
        patches += 1;
        return patches === 1 ? stale() : json({ ...latest, version: "v3" });
      }
      return json(latest);
    });
    open();
    fireEvent.change(screen.getByLabelText(/Max replicas/), { target: { value: "5" } });
    await save();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/changed while you were editing \(now at version v2\)/);
    expect(alert.textContent).toMatch(/draft is kept/);
    expect((screen.getByLabelText(/Max replicas/) as HTMLInputElement).value).toBe("5");

    await userEvent.click(
      screen.getByRole("button", { name: "Keep my edits on the latest version" }),
    );
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    // My edit wins; the field I did not touch takes the newer value.
    expect((screen.getByLabelText(/Max replicas/) as HTMLInputElement).value).toBe("5");
    expect((screen.getByLabelText(/Desired replicas/) as HTMLInputElement).value).toBe("2");
    latest = { ...latest, version: "v3" };
    await save();
    await waitFor(() => expect(writes(seen).length).toBe(2));
    expect(await writes(seen)[1]?.json()).toMatchObject({
      expected_version: "v2",
      max_replicas: 5,
    });
  });

  it("sends the version read when the editor opened", async () => {
    const seen = serve(catalog(), () => stale());
    open();
    fireEvent.change(screen.getByLabelText(/Max replicas/), { target: { value: "5" } });
    await save();
    await screen.findByRole("alert");
    expect(await writes(seen)[0]?.json()).toMatchObject({ expected_version: "v1" });
  });

  it("discard-and-reload replaces the draft with the latest pool", async () => {
    const latest = { ...plainPool, version: "v2", max_replicas: 9 } as Pool;
    serve(catalog(), (req) => (req.method === "PATCH" ? stale() : json(latest)));
    open();
    fireEvent.change(screen.getByLabelText(/Max replicas/), { target: { value: "5" } });
    await save();
    await userEvent.click(
      await screen.findByRole("button", { name: "Discard my edits and reload" }),
    );
    await waitFor(() =>
      expect((screen.getByLabelText(/Max replicas/) as HTMLInputElement).value).toBe("9"),
    );
  });

  it("after Discard, the image control matches the restored catalog value, not a stale Other input", async () => {
    const latest = { ...plainPool, version: "v2", image: "echo:1" } as Pool;
    serve(catalog({ images: ["echo:1"] }), (req) =>
      req.method === "PATCH" ? stale() : json(latest),
    );
    open();
    await ready();
    await userEvent.selectOptions(screen.getByLabelText("Host image"), "Other: type a reference…");
    const typed = screen.getByLabelText("Host image (typed reference)");
    await userEvent.clear(typed);
    await userEvent.type(typed, "custom-worker:9");
    await save();
    await userEvent.click(
      await screen.findByRole("button", { name: "Discard my edits and reload" }),
    );
    await waitFor(() => {
      const host = screen.getByLabelText("Host image") as HTMLSelectElement;
      expect(host.tagName).toBe("SELECT");
      expect(host.value).toBe("echo:1");
    });
    expect(screen.queryByLabelText("Host image (typed reference)")).toBeNull();
  });

  it("after Keep, a genuinely custom typed image stays in the Other input", async () => {
    const latest = { ...plainPool, version: "v2", max_replicas: 9, image: "echo:1" } as Pool;
    serve(catalog({ images: ["echo:1"] }), (req) =>
      req.method === "PATCH" ? stale() : json(latest),
    );
    open();
    await ready();
    await userEvent.selectOptions(screen.getByLabelText("Host image"), "Other: type a reference…");
    const typed = screen.getByLabelText("Host image (typed reference)");
    await userEvent.clear(typed);
    await userEvent.type(typed, "custom-worker:9");
    await save();
    await userEvent.click(
      await screen.findByRole("button", { name: "Keep my edits on the latest version" }),
    );
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    expect((screen.getByLabelText("Host image (typed reference)") as HTMLInputElement).value).toBe(
      "custom-worker:9",
    );
    expect((screen.getByLabelText("Host image") as HTMLSelectElement).value).toBe("\u0000custom");
  });

  it("shows API validation errors next to the field and keeps the draft", async () => {
    serve(catalog(), () =>
      json(
        {
          detail: [
            {
              loc: ["body", "worker", "agent_image"],
              msg: "String should have at least 1 character",
              type: "string_too_short",
            },
          ],
        },
        422,
      ),
    );
    open(workerPool);
    const agent = (await screen.findByLabelText("Worker agent image")) as HTMLInputElement;
    await userEvent.clear(agent);
    await userEvent.type(agent, "worker-agent:3");
    await save();
    const message = await screen.findByText(/at least 1 character/);
    expect(message.id).toBe(`${agent.id}-error`);
    expect(agent.value).toBe("worker-agent:3");
  });

  it("shows a policy refusal (403) as a form message and keeps the draft", async () => {
    serve(catalog(), () =>
      json({ detail: { code: "forbidden", message: "admin token required" } }, 403),
    );
    open();
    fireEvent.change(screen.getByLabelText(/Max replicas/), { target: { value: "5" } });
    await save();
    expect((await screen.findByRole("alert")).textContent).toMatch(/admin token required/);
    expect((screen.getByLabelText(/Max replicas/) as HTMLInputElement).value).toBe("5");
  });
});

describe("PoolEditor create", () => {
  it("creates a plain pool with a PUT of the full body and offers verified worker images", async () => {
    const seen = serve(catalog({ images: ["echo:1"] }), () => json({ name: "p1" }));
    render(<PoolEditor onClose={() => {}} />);
    await userEvent.type(screen.getByLabelText("Name"), "p1");
    await userEvent.selectOptions(await screen.findByLabelText("Host image"), "echo:1");
    expect(screen.queryByLabelText("Worker agent image")).toBeNull();
    await save();
    await waitFor(() => expect(writes(seen).length).toBe(1));
    const [req] = writes(seen);
    expect(req?.method).toBe("PUT");
    expect(req?.url).toContain("/api/pools/p1");
    expect(await req?.json()).toMatchObject({
      target: "docker",
      image: "echo:1",
      env: {},
      desired_replicas: 0,
      max_replicas: 3,
    });
  });
});
