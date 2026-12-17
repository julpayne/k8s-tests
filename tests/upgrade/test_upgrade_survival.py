"""What the previous operator created, after a new one replaced it in place.

These are the checks an upgrade run exists for. The seed half deployed the previous
checkout and left its operands on the cluster (`--section upgrade-seed`, which keeps what
it creates); the upgrade half recorded them in the snapshot, built the new checkout, and
applied it over the running stack. So the question here is not "does a fresh install look
healthy" - the component checks answer that, and some operands are never healthy on Kind -
but "did anything get worse": the same object is still there, a condition that was `True`
did not go `False`, no field the previous version wrote was dropped, and no workload lost
a ready replica.

The comparison is `utilities.upgrade`, which is pure: `resource_regressions` and
`workload_regressions` take the recorded state and the current state and return what was
lost. The snapshots are built by `describe_resource`/`describe_workload` from either
kubectl JSON (the harness, before the upgrade) or the Kubernetes client (here, after it),
so the two sides cannot disagree about what a field is called.

Every check skips when the run has no snapshot, which is what a plain `k8s-tests test`
is: nothing was recorded, so there is nothing to compare. The standard section does not
collect this module at all.
"""

from __future__ import annotations

import logging

import pytest
from kubernetes import client
from kubernetes.client.exceptions import ApiException
from kubernetes.dynamic import DynamicClient

from utilities.evalhub import EVALHUB_CRD_NAME
from utilities.kube import assert_deployment_healthy
from utilities.trustyai import (
    MODULE_IMAGE_VAR,
    MODULE_OPERATOR_DEPLOYMENT,
    WORKLOAD_IMAGE_VAR,
    WORKLOAD_OPERATOR_DEPLOYMENT,
    expected_image_from_env,
)
from utilities.trustyai_service import CRD_NAME as SERVICE_CRD_NAME
from utilities.upgrade import (
    Resource,
    Snapshot,
    SnapshotError,
    Workload,
    describe_resource,
    describe_workload,
    load_snapshot,
    resource_regressions,
    snapshot_file,
    workload_regressions,
)

LOGGER = logging.getLogger(__name__)

pytestmark = [pytest.mark.upgrade_survival]

# The operand kinds whose readiness was recorded and whose other served version the
# conversion webhooks have to keep answering for, and the CRD that serves each one.
CONVERTED_CRDS = {
    "EvalHub": EVALHUB_CRD_NAME,
    "TrustyAIService": SERVICE_CRD_NAME,
}

# The reasons a container is not running its image. A `Pending` or `Succeeded` pod is not
# a failure - an LMEvalJob check holds its pod out of the scheduler, and a finished job pod
# is done - but a container that is crash-looping or cannot pull its image is a workload
# the upgrade broke.
NOT_RUNNING_REASONS = ("CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError")


@pytest.fixture(scope="module")
def before() -> Snapshot:
    """The snapshot the upgrade wrote before it applied the new operator.

    A snapshot that is there but cannot be read fails the run rather than skipping it: a
    comparison that silently never happened would report success.
    """
    try:
        state = load_snapshot()
    except SnapshotError as exc:
        pytest.fail(str(exc), pytrace=False)
    if state is None:
        pytest.skip(
            f"no upgrade snapshot at {snapshot_file()}: these checks compare the cluster against what the previous "
            "operator created, so they need 'k8s-tests test --upgrade --operator-repo <checkout>' (or "
            "'k8s-tests upgrade' followed by 'k8s-tests test --section upgrade')"
        )
    LOGGER.info(
        "upgrading from %s to %s: %d resource(s), %d workload(s) recorded",
        state.operator_images() or "no recorded operator",
        state.tag or "an unrecorded tag",
        len(state.resources),
        len(state.workloads),
    )
    return state


def _read(dynamic_client: DynamicClient, resource: Resource, api_version: str = "") -> dict:
    """Read one recorded object through the dynamic client, at one of its served versions."""
    plural = dynamic_client.resources.get(api_version=api_version or resource.api_version, kind=resource.kind)
    return plural.get(name=resource.name, namespace=resource.namespace or None).to_dict()


def _read_workload(apps_client: client.AppsV1Api, workload: Workload) -> dict | None:
    """Read a recorded Deployment or StatefulSet, or None when it is no longer there."""
    reader = (
        apps_client.read_namespaced_stateful_set
        if workload.kind == "StatefulSet"
        else apps_client.read_namespaced_deployment
    )
    try:
        deployment = reader(name=workload.name, namespace=workload.namespace)
    except ApiException as exc:
        if exc.status != 404:
            raise
        LOGGER.info("%s is no longer on the cluster", workload.key)
        return None
    # `to_dict()` names fields the Python way; the snapshot is the API's JSON, so the
    # client serialises it the way kubectl would.
    return apps_client.api_client.sanitize_for_serialization(deployment)


@pytest.fixture(scope="module")
def after(dynamic_client: DynamicClient, apps_client: client.AppsV1Api, before: Snapshot) -> Snapshot:
    """The state of everything the previous operator created, read now.

    An object that is gone is left out on purpose: the rules report it as gone rather than
    the fixture failing, so one lost operand names itself in the report instead of stopping
    every check behind it.
    """
    resources: list[Resource] = []
    for recorded in before.resources:
        try:
            current = _read(dynamic_client, recorded)
        except ApiException as exc:
            if exc.status != 404:
                raise
            LOGGER.info("%s is no longer on the cluster", recorded.key)
            continue
        resources.append(describe_resource({**current, "kind": current.get("kind") or recorded.kind}))
    workloads: list[Workload] = []
    for recorded in before.workloads:
        current = _read_workload(apps_client, recorded)
        if current is not None:
            workloads.append(describe_workload(current, kind=recorded.kind))
    return Snapshot(
        tag=before.tag,
        context=before.context,
        namespace=before.namespace,
        resources=tuple(resources),
        workloads=tuple(workloads),
    )


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """One row per object the previous operator created, so the report names each of them."""
    if "recorded" not in metafunc.fixturenames:
        return
    state = load_snapshot()
    entries: list[Resource | Workload] = []
    if state is not None:
        entries = [*state.resources, *state.workloads]
    metafunc.parametrize("recorded", entries, ids=[entry.key for entry in entries] or None)


def _image(apps_client: client.AppsV1Api, namespace: str, name: str) -> str | None:
    """The first container's image on a Deployment, or None when it is not deployed."""
    try:
        deployment = apps_client.read_namespaced_deployment(name=name, namespace=namespace)
    except ApiException as exc:
        if exc.status != 404:
            raise
        return None
    containers = deployment.spec.template.spec.containers or []
    return containers[0].image if containers else None


def test_the_operators_run_the_images_the_upgrade_built(
    before: Snapshot, apps_client: client.AppsV1Api, namespace: str
) -> None:
    """Both operators moved to the images this upgrade built, so the pods behind them are new.

    A Deployment rolls when its image reference changes. An operator that still runs the
    image the snapshot recorded means the upgrade applied new manifests and left the old
    pods up, which is the failure mode an upgrade check exists for: everything else can
    pass while nothing was upgraded.
    """
    wanted = {
        WORKLOAD_OPERATOR_DEPLOYMENT: WORKLOAD_IMAGE_VAR,
        MODULE_OPERATOR_DEPLOYMENT: MODULE_IMAGE_VAR,
    }
    problems: list[str] = []
    for name, variable in wanted.items():
        running = _image(apps_client, namespace, name)
        if running is None:
            continue
        was = before.operator(name)
        # The upgrade recorded what it applied, which survives a rebuild or a TAG that
        # moved on since; the environment only fills in for a snapshot without targets.
        expected = before.target(name) or expected_image_from_env(variable)
        LOGGER.info("%s/%s runs %s (before: %s)", namespace, name, running, was.image if was else "not deployed")
        if expected and running != expected:
            problems.append(f"{name} runs {running}, expected the image this upgrade built ({expected})")
        if was is None:
            LOGGER.info("%s was not deployed before and runs %s", name, running)
        elif was.image == running and expected and expected != was.image:
            # `refuse_a_no_op` accepts an upgrade that retargets only one operator, so an
            # operator whose recorded target is the image it already ran has not failed to
            # move: there was nothing to move it to.
            problems.append(f"{name} still runs {running}, the image the previous operator ran")
        else:
            LOGGER.info("%s runs the image the upgrade recorded for it", name)

    assert not problems, "the upgrade did not move the operators: " + "; ".join(problems)


def test_the_recorded_object_did_not_regress(recorded: Resource | Workload, after: Snapshot) -> None:
    """One row per object the previous operator created: still there, same object, not worse."""
    if isinstance(recorded, Resource):
        current = after.resource(recorded.key)
        problems = resource_regressions(recorded, current)
    else:
        current = after.workload(recorded.key)
        problems = workload_regressions(recorded, current)
    LOGGER.info("%s before: %s", recorded.key, " / ".join(_describe(recorded)))
    LOGGER.info("%s after: %s", recorded.key, " / ".join(_describe(current)) if current else "gone")
    assert not problems, "; ".join(problems)


def _describe(state: Resource | Workload | None) -> list[str]:
    """The recorded state as short lines, so a failure can be read without the snapshot."""
    if state is None:
        return ["gone"]
    if isinstance(state, Workload):
        return [
            f"uid={state.uid}",
            f"ready={state.ready}/{state.desired}",
            *(f"image={image}" for image in state.images),
        ]
    return [
        f"uid={state.uid}",
        *(f"{name}={status}" for name, status in sorted(state.conditions.items())),
    ]


def test_the_kept_workloads_are_healthy(
    before: Snapshot, apps_client: client.AppsV1Api, core_client: client.CoreV1Api
) -> None:
    """Each kept Deployment that was healthy stays Available, at its replicas, every container ready.

    The regression rules compare every recorded Deployment for lost ready replicas - a
    short-of-replicas one included - so this absolute check is pointed only at the ones
    that were healthy before the upgrade: a Deployment the previous operator never got
    ready on Kind is the cluster's state, and unchanged would fail a check that asks for
    more than the upgrade started with.
    """
    deployments = [workload for workload in before.workloads if workload.kind == "Deployment"]
    if not deployments:
        pytest.skip("the previous operator created no operand Deployment, so there is nothing to compare")
    already_unhealthy = [workload for workload in deployments if not workload.healthy]
    if already_unhealthy:
        LOGGER.warning(
            "not asserting health for %s: they were already short of a ready replica before the upgrade",
            ", ".join(workload.key for workload in already_unhealthy),
        )
    healthy = [workload for workload in deployments if workload.healthy]
    if not healthy:
        pytest.skip("no kept Deployment was healthy before the upgrade, so there is nothing to compare")
    LOGGER.info("checking %d kept Deployment(s) that were healthy", len(healthy))
    for workload in healthy:
        assert_deployment_healthy(
            apps_client=apps_client,
            core_client=core_client,
            name=workload.name,
            namespace=workload.namespace,
        )


@pytest.mark.parametrize("kind", sorted(CONVERTED_CRDS))
def test_the_reapplied_crds_still_convert_the_kept_operands(
    before: Snapshot, kind: str, dynamic_client: DynamicClient, api_client: client.ApiClient
) -> None:
    """The operands still read back through `v1alpha1`, so the upgraded conversion webhooks work.

    An upgrade replaces both the CRD and the operator that serves its conversion webhook,
    and a webhook pointed at a certificate the new pods do not trust answers every read
    with an error. Reading a kept object through the second served version is what
    catches that, and it is the read a conversion webhook exists for. A replacement CRD
    that stops serving v1alpha1 is a failure, not a skip: the component checks require
    both versions of every supported release, so an upgrade that drops one has lost
    API the previous operator's clients still speak.
    """
    kept = [resource for resource in before.resources if resource.kind == kind]
    if not kept:
        pytest.skip(f"the previous operator created no {kind}, so there is nothing to compare")
    crd_name = CONVERTED_CRDS[kind]
    crd = client.ApiextensionsV1Api(api_client).read_custom_resource_definition(name=crd_name)
    served = sorted(version.name for version in crd.spec.versions or [] if version.served)
    LOGGER.info("%s serves %s", crd_name, served)
    assert "v1alpha1" in served, (
        f"{crd_name} stopped serving v1alpha1: served versions are {served}, and the kept operands "
        "can no longer be read through the version their conversion webhook exists for"
    )
    problems: list[str] = []
    for resource in kept:
        as_alpha = _read(dynamic_client, resource, api_version="trustyai.opendatahub.io/v1alpha1")
        uid = str((as_alpha.get("metadata") or {}).get("uid") or "")
        if resource.uid and uid != resource.uid:
            problems.append(f"{resource.key} reads back as uid {uid} through v1alpha1")
        LOGGER.info("%s reads back through v1alpha1", resource.key)

    assert not problems, "the conversion webhooks do not serve the kept operands: " + "; ".join(problems)


def _waiting_reasons(pod: client.V1Pod) -> list[str]:
    """Why the pod's containers are not running, from both container lists.

    An image that cannot be pulled shows up in `init_container_statuses` while
    `container_statuses` is empty or reports `PodInitializing`, and standalone and Job
    pods have no recorded Deployment whose readiness would catch it.
    """
    reasons: list[str] = []
    for statuses in (pod.status.container_statuses or [], pod.status.init_container_statuses or []):
        for status in statuses or []:
            if (
                status.state is not None
                and status.state.waiting is not None
                and status.state.waiting.reason in NOT_RUNNING_REASONS
            ):
                reasons.append(status.state.waiting.reason)
    return reasons


def test_a_namespace_that_had_pods_still_has_running_ones(before: Snapshot, core_client: client.CoreV1Api) -> None:
    """Every namespace that held pods still holds them, and none is stuck pulling or crashing."""
    namespaces = {namespace: count for namespace, count in before.pods.items() if count}
    if not namespaces:
        pytest.skip("the previous run left no pod behind, so there is nothing to compare")
    problems: list[str] = []
    for namespace, count in sorted(namespaces.items()):
        pods = core_client.list_namespaced_pod(namespace=namespace).items
        LOGGER.info("%s held %d pod(s) and holds %d", namespace, count, len(pods))
        if not pods:
            problems.append(f"{namespace} had {count} pod(s) and has none")
        for pod in pods:
            if pod.metadata.deletion_timestamp is not None:
                continue
            reasons = _waiting_reasons(pod)
            if reasons:
                problems.append(f"pod {namespace}/{pod.metadata.name} is waiting: {', '.join(reasons)}")

    assert not problems, "the upgrade left workloads that are not running: " + "; ".join(problems)
