import type { TemplateCatalog } from "./api";

const check = (name: string, ok: boolean | null, detail = name) => ({ name, ok, detail });
const WORKER_CAPABILITIES = ["repository:write", "task-inputs"];
const defaults = (name: string, capabilities: string[] = []) => ({
  name,
  quantity: 1,
  max_replicas: 3,
  capabilities,
  extra_hosts: ["host.docker.internal:host-gateway"],
});

const HOST_ONLY =
  "worker pools are launched only by the host launcher: run `argus worker setup --native` on the machine running Argus";

export function catalog(over: { worker?: boolean; images?: string[] } = {}): TemplateCatalog {
  const images = (over.images ?? ["echo:1"]).map((image) => ({
    image,
    capabilities: ["python"],
    source: "label",
  }));
  const worker = over.worker ?? true;
  return {
    public_url_configured: true,
    default_node: "local",
    pools: 0,
    nodes: [
      {
        id: "local",
        label: "This machine (local Docker)",
        default: true,
        available: true,
        error: null,
        version: "27",
        runtimes: ["runc"],
        cpus: 4,
        memory_mb: 8192,
        shares_filesystem: true,
      },
    ],
    templates: [
      {
        id: "argus-worker",
        name: "Argus API worker",
        description: "An image that speaks the Argus API",
        runtime: "plain",
        notes: [],
        warning: null,
        setup: ["Label an image"],
        defaults: defaults("worker"),
        ready: worker,
        readiness: [
          {
            node: "local",
            ready: worker,
            checks: [check("x", worker)],
            missing: worker ? [] : ["Label an installed image argus.worker=plain"],
            images: worker ? images : [],
          },
        ],
      },
      {
        id: "native-worker",
        name: "Native worker",
        description:
          "Argus's own native worker, with Credential Proxy access and no OneCLI or PostgreSQL. Launched by the host launcher only.",
        runtime: "worker",
        notes: [
          "Launched by the host launcher only: create_worker and launch_worker refuse it (worker_launch_host_only); the pool shows its status and can be removed.",
        ],
        warning: null,
        setup: [
          "Run `argus worker setup --native` on the machine running Argus; keep ARGUS_PUBLIC_URL set to the address workers use to reach Argus.",
        ],
        defaults: defaults("native-worker", WORKER_CAPABILITIES),
        ready: false,
        readiness: [
          {
            node: "local",
            ready: false,
            checks: [check("host_launcher", false, HOST_ONLY)],
            missing: [HOST_ONLY],
            images: [],
          },
        ],
      },
    ],
  } as TemplateCatalog;
}
