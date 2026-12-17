"""Put another checkout on a running stack: the upgrade step of an upgrade run.

`up` deploys a checkout on a fresh cluster; `upgrade` replaces it with *another*
checkout, in place, without touching what the first one created. That is what makes an
upgrade run possible:

    k8s-tests up --operator-repo <previous checkout>
    k8s-tests test --keep-resources                      # the operands stay behind
    k8s-tests test --upgrade --operator-repo <new checkout> --release <release>

The last command reads the cluster, writes what it found to the upgrade snapshot,
builds the new checkout under a tag derived from its commit, loads it, and applies it
over the running stack. Then it runs the checks marked `upgrade`: the ones that prove
the operators moved to the new images and everything the previous operator created is
still there, still the same object, and still healthy.

The tag is derived from the commit rather than reused because a Kubernetes Deployment
rolls when the image *reference* changes: rebuilding over the tag that is running
replaces the image in every node's store and leaves the pods alone.

Nothing here deletes a namespace, a custom resource or a workload. The CRDs are
re-applied from the new checkout - that is how their conversion webhooks are upgraded -
and the operands those CRDs hold are what the upgrade checks are about.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harness import deploy as deploy_ops
from harness import images as image_ops
from harness.arch import deploys_module_operator, operator_arch, operator_repo, require_operator_repo
from harness.cluster import kube, kube_result
from harness.config import DEFAULT_IMAGE_TAG, Settings
from harness.shell import HarnessError, info, output, warn
from utilities.trustyai import MODULE_OPERATOR_DEPLOYMENT, WORKLOAD_OPERATOR_DEPLOYMENT
from utilities.upgrade import Operator, Resource, Snapshot, Workload, describe_resource, describe_workload

# The operators an upgrade moves. The module operator exists only on a modular layout,
# so which of these is expected afterwards depends on the checkout being upgraded to.
OPERATOR_DEPLOYMENTS = (MODULE_OPERATOR_DEPLOYMENT, WORKLOAD_OPERATOR_DEPLOYMENT)

# The CRDs whose objects a previous operator created, and whether the resource is
# namespaced. Reading them back goes through the conversion webhooks the new CRDs
# install, so a snapshot is also what the upgrade checks compare identities against.
OPERAND_RESOURCES = (
    ("trustyais.components.platform.opendatahub.io", False),
    ("trustyaiservices.trustyai.opendatahub.io", True),
    ("evalhubs.trustyai.opendatahub.io", True),
    ("lmevaljobs.trustyai.opendatahub.io", True),
)

# What the operators create for their operands. The operators' own Deployments are
# excluded from this list and reported separately, because they are expected to move.
WORKLOAD_KINDS = ("deployments", "statefulsets")

# The namespace a run needs when the operand resources name none of their own.
DEFAULT_NAMESPACE = "system"


def _items(
    settings: Settings,
    resource: str,
    *,
    namespace: str | None = None,
    everywhere: bool = False,
) -> list[dict[str, Any]]:
    """The objects of a resource, read as JSON.

    JSON rather than custom columns: a column whose value is absent collapses, which
    turns a list into rows of different widths. Reading the objects leaves nothing to
    guess about which identity field is where.
    """
    args: list[object] = ["get", resource]
    if everywhere:
        args.append("-A")
    elif namespace is not None:
        args += ["-n", namespace]
    args += ["-o", "json"]
    payload = _read_json(settings, resource, *args)
    if payload is None:
        return []
    items = payload.get("items")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


#: What kubectl says when the object or the resource type is confirmed absent. Anything
#: else - a connection the cluster refused, a permission the client lacks, a conversion
#: the webhook rejects - is a failed read, not an empty cluster.
ABSENT_ERRORS = ("(NotFound)", "doesn't have a resource type")


def _read_json(settings: Settings, what: str, *args: object) -> dict[str, Any] | None:
    """One kubectl get as parsed JSON, or None when the cluster confirms absence.

    A get that fails because the object or the resource type is not there is an answer:
    the module CRD does not exist on a pre-module layout, and a Deployment that was never
    deployed reads back the same way. Any other failure stops the capture, because
    reading it as absence would silently shrink the snapshot the survival checks compare
    against - a listing that could not run is not proof the objects are not there.
    """
    result = kube_result(settings, *args)
    error = (result.stderr or "").strip()
    if result.returncode != 0:
        if any(reason in error for reason in ABSENT_ERRORS):
            return None
        raise HarnessError(
            f"reading {what} on {settings.kube_context} failed with exit status {result.returncode}: {error[:400]}"
        )
    try:
        return json.loads(result.stdout or "")
    except json.JSONDecodeError as exc:
        raise HarnessError(f"reading {what} on {settings.kube_context} produced unreadable JSON: {exc}") from exc


def _metadata(item: dict[str, Any]) -> dict[str, Any]:
    metadata = item.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _first_image(item: dict[str, Any]) -> str:
    """The image the pod template's first container runs, or "" when it states none."""
    template = ((item.get("spec") or {}).get("template") or {}).get("spec") or {}
    containers = template.get("containers") or []
    if not containers or not isinstance(containers[0], dict):
        return ""
    return str(containers[0].get("image") or "")


def operator_state(settings: Settings, name: str) -> Operator | None:
    """The named operator Deployment as it runs now, or None when it is not deployed."""
    item = _read_json(
        settings,
        f"deployment {name}",
        "-n",
        settings.namespace,
        "get",
        "deployment",
        name,
        "-o",
        "json",
    )
    if not isinstance(item, dict):
        return None
    image = _first_image(item)
    if not image:
        return None
    return Operator(name=name, image=image, uid=str(_metadata(item).get("uid") or ""))


def _operators(settings: Settings) -> tuple[Operator, ...]:
    found = (operator_state(settings, name) for name in OPERATOR_DEPLOYMENTS)
    return tuple(operator for operator in found if operator is not None)


def _resource_states(settings: Settings) -> list[Resource]:
    """Every object of the CRDs the operators own, wherever it lives."""
    found: list[Resource] = []
    for resource, namespaced in OPERAND_RESOURCES:
        items = _items(settings, resource, everywhere=True) if namespaced else _items(settings, resource)
        for item in items:
            found.append(describe_resource({**item, "kind": item.get("kind") or resource.partition(".")[0]}))
    return found


def _workload_states(settings: Settings, namespaces: tuple[str, ...]) -> list[Workload]:
    """The Deployments and StatefulSets the operators created for their operands."""
    found: list[Workload] = []
    for namespace in namespaces:
        for kind in WORKLOAD_KINDS:
            for item in _items(settings, kind, namespace=namespace):
                name = str(_metadata(item).get("name") or "")
                # The operators' own Deployments are reported with the images they run.
                if namespace == settings.namespace and name in OPERATOR_DEPLOYMENTS:
                    continue
                found.append(describe_workload(item, namespace=namespace))
    return found


def _pod_counts(settings: Settings, namespaces: tuple[str, ...]) -> dict[str, int]:
    """How many pods each namespace held, whatever their phase.

    A phase is not a survival signal: an `LMEvalJob` check holds its Pod out of the
    scheduler on purpose, so a `Pending` pod is as much a kept workload as a `Running`
    one. What an upgrade must not lose is the pod the operator made.
    """
    return {namespace: len(_items(settings, "pods", namespace=namespace)) for namespace in namespaces}


def capture(settings: Settings, *, tag: str = "", targets: dict[str, str] | None = None) -> Snapshot:
    """Read the running stack and the operands the previous operator created.

    `targets` is what the upgrade is about to apply; it is recorded with the before-state
    so the checks that run afterwards compare against the intent even when the caller's
    environment no longer names those images.
    """
    resources = _resource_states(settings)
    operands = tuple(sorted({resource.namespace for resource in resources if resource.namespace}))
    # The operators create an operand in the namespace of the resource they read, so the
    # namespaces of those resources are the ones an upgrade has to look at - plus the
    # harness namespace, which always holds the emulator and may hold operands of its own.
    namespaces = tuple(sorted({settings.namespace or DEFAULT_NAMESPACE, *operands}))
    return Snapshot(
        captured_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        tag=tag,
        context=settings.kube_context,
        namespace=settings.namespace,
        targets=dict(targets or {}),
        operators=_operators(settings),
        resources=tuple(resources),
        workloads=tuple(_workload_states(settings, namespaces)),
        pods=_pod_counts(settings, namespaces),
    )


def require_stack(settings: Settings, before: Snapshot) -> None:
    """Stop before anything is built when there is no running stack to upgrade."""
    if before.operators:
        return
    raise HarnessError(
        f"nothing to upgrade: neither the module operator nor the workload operator is deployed in "
        f"{settings.namespace} on context {settings.kube_context}. Deploy the previous checkout first: "
        f"'k8s-tests up --operator-repo <checkout>' and then 'k8s-tests test --section upgrade-seed'"
    )


def warn_on_an_empty_inventory(before: Snapshot) -> None:
    """Say that the survival checks have nothing to compare, rather than passing quietly.

    A run whose operands were all removed - a pre-upgrade run without `--keep-resources`,
    or one whose selection created none - leaves a cluster that upgrades perfectly and
    proves nothing about what the previous operator created.
    """
    if before.resources or before.workloads:
        return
    warn(
        "the cluster holds no operand to compare: run 'k8s-tests test --section upgrade-seed' (which keeps "
        "what it creates) before the upgrade, or the survival checks have nothing to check"
    )


def _checkout_revision(repo: Path) -> str | None:
    """The checkout's commit, when it is a git checkout."""
    revision = output(["git", "-C", str(repo), "rev-parse", "--short=7", "HEAD"], check=False)
    return revision or None


def upgrade_tag(settings: Settings) -> str:
    """The tag the upgrade builds under: the checkout's commit, unless TAG names one."""
    if settings.tag != DEFAULT_IMAGE_TAG:
        return settings.tag
    revision = _checkout_revision(operator_repo(settings))
    if revision:
        return f"upgrade-{revision}"
    return f"upgrade-{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}"


def target_images(settings: Settings) -> dict[str, str]:
    """The operator images the cluster runs once the upgrade is applied."""
    images = {WORKLOAD_OPERATOR_DEPLOYMENT: settings.workload_img}
    if deploys_module_operator(settings):
        images[MODULE_OPERATOR_DEPLOYMENT] = settings.module_img
    return images


def refuse_a_no_op(settings: Settings, before: Snapshot) -> None:
    """Stop when every image the upgrade would apply is the one already running.

    A Deployment rolls when its image reference changes, so an upgrade under the tag
    that is running would apply the new manifests and leave the old pods up - a run that
    looks like a successful upgrade and proves nothing.
    """
    targets = target_images(settings)
    running = {name: (before.operator(name) or Operator(name, "")).image for name in targets}
    unchanged = [name for name, image in targets.items() if running[name] == image]
    if len(unchanged) != len(targets):
        return
    running = before.operator(WORKLOAD_OPERATOR_DEPLOYMENT)
    raise HarnessError(
        f"the cluster already runs {running.image if running else settings.workload_img}: an upgrade needs a "
        f"different image reference, or Kubernetes has nothing to roll. Leave TAG unset (the upgrade derives "
        f"{upgrade_tag(settings)!r} from the checkout) or pass --tag <tag>"
    )


def refuse_a_downgrade(settings: Settings, before: Snapshot) -> None:
    """Stop when the target layout is older than the one running.

    The module operator reconciles the workload operator from 3.6 on. Deploying a
    pre-module checkout beside it leaves two owners for one Deployment, and the module
    operator keeps restoring what it renders, so this is not an upgrade in any sense.
    """
    if deploys_module_operator(settings) or before.operator(MODULE_OPERATOR_DEPLOYMENT) is None:
        return
    raise HarnessError(
        f"{settings.namespace} runs the modular layout and {settings.operator_repo} is a pre-module checkout "
        f"({operator_arch(settings)}); the module operator would keep reconciling the workload operator. "
        f"This is a downgrade: run 'k8s-tests down' and then 'k8s-tests up --operator-repo {settings.operator_repo}'"
    )


def retire_previous_operator(settings: Settings, before: Snapshot) -> None:
    """Remove the pre-module operator Deployment a modular upgrade replaces.

    A 3.5 operator Deployment selects its pods on `control-plane` and `part-of`; the one
    the module operator renders adds `app.opendatahub.io/trustyai`, and a Deployment's
    selector cannot be changed in place. A platform upgrade replaces the CSV's Deployment
    the same way, so the Deployment the previous layout owned goes first and the module
    operator creates the one it renders.
    """
    if not deploys_module_operator(settings) or before.operator(MODULE_OPERATOR_DEPLOYMENT) is not None:
        return
    if before.operator(WORKLOAD_OPERATOR_DEPLOYMENT) is None:
        return
    info(f"removing deployment {settings.namespace}/{WORKLOAD_OPERATOR_DEPLOYMENT}: the module operator renders it")
    kube(
        settings,
        "-n",
        settings.namespace,
        "delete",
        "deployment",
        WORKLOAD_OPERATOR_DEPLOYMENT,
        "--ignore-not-found",
        "--wait=true",
    )


def verify_images(settings: Settings) -> None:
    """Confirm the operators run the images this upgrade built, and say which they run."""
    problems: list[str] = []
    for name, image in target_images(settings).items():
        running = operator_state(settings, name)
        if running is None:
            problems.append(f"{name} is not deployed")
            continue
        info(f"{name} runs {running.image}")
        if running.image != image:
            problems.append(f"{name} runs {running.image}, expected {image}")
    if problems:
        raise HarnessError("the upgrade did not roll the operators: " + "; ".join(problems))


def write_snapshot(settings: Settings, before: Snapshot) -> Path:
    """Write what the previous operator ran and created, where the upgrade checks read it."""
    path = before.write(settings.upgrade_snapshot_path)
    info(f"recorded {len(before.resources)} resource(s) and {len(before.workloads)} workload(s) in {path}")
    return path


def upgrade(settings: Settings, *, verify: bool = True) -> Settings:
    """Upgrade the running stack to another checkout, and return the settings it ran with."""
    require_operator_repo(settings)
    planned = settings.with_updates(tag=upgrade_tag(settings))
    before = capture(planned, tag=planned.tag, targets=target_images(planned))
    require_stack(planned, before)
    refuse_a_downgrade(planned, before)
    refuse_a_no_op(planned, before)
    warn_on_an_empty_inventory(before)
    write_snapshot(planned, before)

    info(f"upgrading {planned.namespace} on {planned.kube_context} ({operator_arch(planned)} layout) to {planned.tag}")
    for operator in before.operators:
        info(f"  was: {operator.name} {operator.image}")
    if before.resources:
        info(f"  keeping: {', '.join(resource.key for resource in before.resources)}")

    # The images the checks compare against come from the environment, so anything this
    # run spawns after the tag change has to see the new references.
    planned.export()
    image_ops.build_load_path_images(planned)
    image_ops.load(planned)
    # The previous operator is retired only now, after the images it is replaced by are
    # built and loaded: a build failure must leave the running stack as it was, or a
    # retry finds neither operator and has nothing to upgrade.
    retire_previous_operator(planned, before)
    # The module resource is adopted, not converged: an existing spec (someone's
    # enabledServices choice) is the previous operator's configuration, and the upgrade
    # must replace the operators without reconfiguring what they operate on.
    deploy_ops.deploy(planned, adopt_module=True)
    if verify:
        verify_images(planned)
    info(f"TrustyAI is upgraded in namespace {planned.namespace} to {planned.tag}")
    return planned


__all__ = [
    "DEFAULT_NAMESPACE",
    "OPERAND_RESOURCES",
    "OPERATOR_DEPLOYMENTS",
    "WORKLOAD_KINDS",
    "capture",
    "operator_state",
    "refuse_a_downgrade",
    "refuse_a_no_op",
    "require_stack",
    "retire_previous_operator",
    "target_images",
    "upgrade",
    "upgrade_tag",
    "verify_images",
    "warn_on_an_empty_inventory",
    "write_snapshot",
]
