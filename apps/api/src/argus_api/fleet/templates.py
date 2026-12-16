"""Worker templates: the supported, vetted ways to get a worker (worker launch 3).

A template is a small explicit definition of a supported integration. What it
needs comes from operator configuration of this process (`Settings`) and from
read-only facts about the node; a template is `ready` on a node only when every
prerequisite is verified true. The client never supplies image or runtime:
`build_pool` rebuilds them from the template.
"""

import re
from dataclasses import dataclass

from argus_core.fleet import (
    TEMPLATE_DEFAULT_MAX_REPLICAS,
    WORKER_CAPABILITIES,
    Check,
    CreateWorkerRequest,
    DockerOptions,
    ImageChoice,
    NodeOption,
    Pool,
    PoolUpsert,
    Readiness,
    RuntimeKind,
    TargetKind,
    TemplateCatalog,
    TemplateDefaults,
    WorkerTemplate,
)

from argus_api.config import Settings
from argus_api.errors import ConflictError, ValidationFailedError
from argus_api.fleet import capabilities
from argus_api.fleet.names import suggest
from argus_api.fleet.policy import ROUTE_TOPOLOGY_ENV
from argus_api.fleet.runtimes import (
    WORKER_LAUNCH_HOST_ONLY,
    WORKER_LAUNCH_HOST_ONLY_MESSAGE,
)
from argus_api.fleet.targets import TargetError, TargetInfo, TargetRegistry

LABEL = "argus.worker"  # value "plain": the image speaks the Argus API
CAPABILITIES_LABEL = "argus.worker.capabilities"
EXTRA_HOSTS = ["host.docker.internal:host-gateway"]
LOCAL = "local"
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class TemplateDef:
    id: str
    name: str
    description: str
    runtime: RuntimeKind
    notes: tuple[str, ...]
    warning: str | None
    setup: tuple[str, ...]


ARGUS_WORKER = TemplateDef(
    id="argus-worker",
    name="Argus API worker",
    description="A container image that speaks the Argus worker API itself.",
    runtime=RuntimeKind.PLAIN,
    warning=None,
    notes=("Only images marked as Argus workers are offered, not every image.",),
    setup=(
        "Label an installed image with argus.worker=plain (optionally"
        " argus.worker.capabilities=a,b), e.g. examples/echo-worker, or list trusted"
        " images in ARGUS_WORKER_IMAGES. The image must already be on the node.",
    ),
)
NATIVE_WORKER = TemplateDef(
    id="native-worker",
    name="Native worker",
    description="Argus's own native worker, with Credential Proxy access and no"
    " OneCLI or PostgreSQL. Launched by the host launcher only.",
    runtime=RuntimeKind.WORKER,
    warning=None,
    notes=(
        "Launched by the host launcher only: create_worker and launch_worker refuse"
        " it (worker_launch_host_only); the pool shows its status and can be removed.",
    ),
    setup=(
        "Run `argus worker setup --native` on the machine running Argus; keep"
        " ARGUS_PUBLIC_URL set to the address workers use to reach Argus.",
    ),
)
TEMPLATES = (ARGUS_WORKER, NATIVE_WORKER)
ALL_TEMPLATES = TEMPLATES

# On a launcher install (local workers spec 3.6) the fix is a command, not settings.
LAUNCHER_PUBLIC_URL = (
    "Run `argus worker setup` (native worker) or `argus up --docker` (other"
    " workers) on the machine running Argus"
)


class _Facts:
    """One node's option, probe result, and readiness for each template."""

    def __init__(self, option: NodeOption, host: str | None, info: TargetInfo | None):
        self.option, self.host, self.info = option, host, info


def _node_id(host: str | None) -> str:
    return host or LOCAL


async def _nodes(
    settings: Settings,
    pools: list[Pool],
    targets: TargetRegistry,
) -> list[_Facts]:
    """Every Docker node: local first, then configured and existing-pool hosts."""
    hosts: list[str | None] = [None]
    for h in settings.docker_hosts:
        if h and h not in hosts:
            hosts.append(h)
    for p in pools:
        if (
            p.target == TargetKind.DOCKER
            and p.docker.host
            and p.docker.host not in hosts
        ):
            hosts.append(p.docker.host)
    facts: list[_Facts] = []
    for host in hosts:
        nid = _node_id(host)
        label = "This machine (local Docker)" if host is None else host
        try:
            info = await targets.get("docker", host).probe()
            option = NodeOption(
                id=nid,
                label=label,
                default=host is None,
                available=True,
                error=None,
                version=info.version,
                runtimes=info.runtimes,
                cpus=info.cpus,
                memory_mb=info.memory_mb,
                shares_filesystem=info.shares_filesystem,
            )
            facts.append(_Facts(option, host, info))
        except TargetError as exc:
            option = NodeOption(
                id=nid,
                label=label,
                default=host is None,
                available=False,
                error=str(exc),
                version=None,
                runtimes=[],
                cpus=None,
                memory_mb=None,
                shares_filesystem=False,
            )
            facts.append(_Facts(option, host, None))
    return facts


class _Report:
    def __init__(self) -> None:
        self.checks: list[Check] = []
        self.missing: list[str] = []

    def add(
        self, name: str, ok: bool | None, detail: str, fix: str | None = None
    ) -> None:
        self.checks.append(Check(name=name, ok=ok, detail=detail))
        if ok is not True:
            self.missing.append(
                f"{detail}; {fix}" if ok is None and fix else (fix or detail)
            )

    def merge(self, check: Check, fix: str | None = None) -> None:
        self.add(check.name, check.ok, check.detail, fix)


async def _image(
    targets: TargetRegistry, host: str | None, image: str, name: str, fix: str
) -> Check:
    _ = fix
    check = await capabilities._image_check(
        targets, ("docker", host, None), image, name
    )
    if check.ok is None and "pulled on start" in check.detail:
        # Whether it can be pulled is not probed: absent means not ready.
        return Check(name=name, ok=False, detail=f"{image} is not on the node")
    return check


async def _judge_worker(
    settings: Settings, f: _Facts, targets: TargetRegistry, r: _Report
) -> list[ImageChoice]:
    choices: dict[str, ImageChoice] = {}
    try:
        labeled = await targets.get("docker", f.host).labeled_images(LABEL)
    except TargetError as exc:
        labeled = []
        r.add("images", False, f"could not list images: {exc}")
    for img in labeled:
        if img.labels.get(LABEL) == "plain":
            caps = [
                c.strip()
                for c in img.labels.get(CAPABILITIES_LABEL, "").split(",")
                if c.strip()
            ]
            choices.setdefault(
                img.tag, ImageChoice(image=img.tag, capabilities=caps, source="label")
            )
    for tag in settings.worker_images:
        check = await _image(targets, f.host, tag, "image", "")
        if check.ok:
            choices.setdefault(
                tag, ImageChoice(image=tag, capabilities=[], source="config")
            )
    r.add(
        "worker_image",
        bool(choices),
        f"{len(choices)} Argus worker image(s) on this node"
        if choices
        else "no Argus worker image on this node",
        "Label an installed image argus.worker=plain (e.g. build examples/echo-worker"
        " with --label argus.worker=plain) or list a present image in ARGUS_WORKER_IMAGES",
    )
    return list(choices.values())


async def _judge(
    settings: Settings, tpl: TemplateDef, f: _Facts, targets: TargetRegistry
) -> Readiness:
    r = _Report()
    r.add(
        "public_url",
        settings.public_url is not None,
        "ARGUS_PUBLIC_URL is set"
        if settings.public_url
        else "ARGUS_PUBLIC_URL is not set",
        LAUNCHER_PUBLIC_URL
        if settings.launcher
        else "Set ARGUS_PUBLIC_URL to the address containers use to reach Argus",
    )
    r.add(
        "node",
        f.option.available,
        "Docker reachable"
        if f.option.available
        else f"Docker unreachable: {f.option.error}",
        f"Start or fix the Docker daemon: {f.option.error}",
    )
    images: list[ImageChoice] = []
    if f.info is not None:
        if tpl.id == NATIVE_WORKER.id:
            r.add("host_launcher", False, WORKER_LAUNCH_HOST_ONLY_MESSAGE)
        else:
            images = await _judge_worker(settings, f, targets, r)
    return Readiness(
        node=f.option.id,
        ready=not r.missing,
        checks=r.checks,
        missing=r.missing,
        images=images,
    )


async def catalog(
    settings: Settings,
    pools: list[Pool],
    targets: TargetRegistry,
) -> TemplateCatalog:
    facts = await _nodes(settings, pools, targets)
    taken = {p.name for p in pools if p.system is None}
    templates = []
    for tpl in ALL_TEMPLATES:
        readiness = [await _judge(settings, tpl, f, targets) for f in facts]
        templates.append(
            WorkerTemplate(
                id=tpl.id,
                name=tpl.name,
                description=tpl.description,
                runtime=tpl.runtime,
                notes=list(tpl.notes),
                warning=tpl.warning,
                setup=list(tpl.setup),
                defaults=TemplateDefaults(
                    name=suggest(taken),
                    quantity=1,
                    max_replicas=TEMPLATE_DEFAULT_MAX_REPLICAS,
                    capabilities=(
                        list(WORKER_CAPABILITIES)
                        if tpl.runtime == RuntimeKind.WORKER
                        else []
                    ),
                    extra_hosts=list(EXTRA_HOSTS),
                ),
                readiness=readiness,
                ready=any(x.ready for x in readiness),
            )
        )
    return TemplateCatalog(
        public_url_configured=settings.public_url is not None,
        launcher=settings.launcher,
        default_node=LOCAL,
        nodes=[f.option for f in facts],
        templates=templates,
        pools=sum(1 for p in pools if p.system is None),
    )


def validate_advanced(req: CreateWorkerRequest) -> None:
    adv = req.advanced
    if adv is None:
        return
    errors = [
        f"env {k!r} is not a valid variable name"
        for k in (adv.env or {})
        if not _ENV_KEY.match(k)
    ]
    errors += [
        f"env {k!r} is set by the operator's configuration, not a request"
        for k in (adv.env or {})
        if k in ROUTE_TOPOLOGY_ENV
    ]
    errors += [
        f"extra host {h!r} must be name:address"
        for h in (adv.extra_hosts or [])
        if ":" not in h
    ]
    if errors:
        raise ValidationFailedError("invalid advanced options", details=errors)
    if adv.max_replicas is not None and adv.max_replicas < req.quantity:
        raise ValidationFailedError(
            f"max_replicas {adv.max_replicas} is below the quantity {req.quantity}",
            code="invalid_cap",
        )


def build_pool(
    settings: Settings,
    cat: TemplateCatalog,
    req: CreateWorkerRequest,
    pools: list[Pool],
) -> tuple[str, PoolUpsert]:
    """The pool a request stands for, rebuilt from the template alone; raises the
    precise refusal. Shared by REST and MCP, so both validate identically."""
    _ = settings
    tpl_def = next((t for t in TEMPLATES if t.id == req.template), None)
    if tpl_def is None:
        raise ValidationFailedError(
            f"unknown template {req.template!r}; known: {[t.id for t in TEMPLATES]}",
            code="unknown_template",
        )
    if tpl_def.runtime == RuntimeKind.WORKER:
        raise ConflictError(
            WORKER_LAUNCH_HOST_ONLY_MESSAGE, code=WORKER_LAUNCH_HOST_ONLY
        )
    node = next((n for n in cat.nodes if n.id == req.node), None)
    if node is None:
        raise ValidationFailedError(
            f"unknown node {req.node!r}; configured: {[n.id for n in cat.nodes]}",
            code="unknown_node",
        )
    validate_advanced(req)
    tpl = next(t for t in cat.templates if t.id == tpl_def.id)
    readiness = next(x for x in tpl.readiness if x.node == node.id)
    if not readiness.ready:
        raise ConflictError(
            f"template {tpl.id!r} is not ready on node {node.id!r}",
            code="template_not_ready",
            details=readiness.missing,
        )
    name = req.name
    if any(p.name == name for p in pools):
        raise ConflictError(
            f"pool {name!r} already exists; launch a worker in it instead",
            code="pool_exists",
        )
    adv = req.advanced
    desired = req.quantity
    cap = (
        adv.max_replicas
        if adv and adv.max_replicas is not None
        else max(req.quantity, tpl.defaults.max_replicas)
    )
    env = dict(adv.env) if adv and adv.env is not None else {}
    extra_hosts = (
        adv.extra_hosts
        if adv and adv.extra_hosts is not None
        else tpl.defaults.extra_hosts
    )
    host = None if node.id == LOCAL else node.id
    offered = {c.image: c for c in readiness.images}
    image = req.image
    if image is None and len(offered) == 1:
        image = next(iter(offered))
    if image is None:
        raise ValidationFailedError(
            f"choose an image: {sorted(offered)}", code="image_required"
        )
    if image not in offered:
        raise ValidationFailedError(
            f"image {image!r} is not an Argus worker image on node {node.id!r};"
            f" offered: {sorted(offered)}",
            code="unknown_image",
        )
    return name, PoolUpsert(
        runtime=RuntimeKind.PLAIN,
        image=image,
        capabilities=adv.capabilities
        if adv and adv.capabilities is not None
        else offered[image].capabilities,
        docker=DockerOptions(host=host, extra_hosts=extra_hosts),
        target=TargetKind.DOCKER,
        desired_replicas=desired,
        max_replicas=cap,
        env=env,
        template=tpl.id,
    )
