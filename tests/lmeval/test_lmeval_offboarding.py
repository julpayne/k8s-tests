"""What the LMES offboarding takes away, checked on the release that takes it away.

RHOAI 3.7 replaces the legacy `LMEvalJob` with EvalHub's native lm-evaluation-harness
adapter and removes the domain that served it: the `LMEvalJob` CRD, the component's
Kustomize tree and the cluster-scoped RBAC it contributed, the `lmeval-tasks` ConfigMap,
and the driver image. 3.6 and earlier still serve all of it, so every row here is gated
by release rather than by what the cluster happens to have: on 3.7 a CRD that is still
installed is a failure, not a reason to skip. A run that declares no release cannot pick
a side, so the module skips with a pointer to `--release` instead of failing whichever
cluster it meets.

The `lmes` service token is the edge worth naming. The module resource keeps accepting
`spec.enabledServices.lmes`, because an operand rollout that still passes the previous
service list has to start instead of failing argument parsing, but the token no longer
names a controller, so the module operator stops passing it to `--enable-services`. The
two halves of that are checked as a pair: the CR still carries `lmes: true`, and the
rendered argument does not name `LMES`. A 3.6 run checks the reverse, because there the
token is a real controller and the CRD it serves is still installed.

Three checks here discriminate by themselves - the CRD, the API answer for a resource
that is no longer served, and the rendered service list - and all three fail against a
3.6 cluster declared as 3.7. The RBAC and ConfigMap checks are layout guards with a
narrower reach: the Kind harness renders the operator Deployment from the module
template and never installs the LMES component's own Kustomize tree, so they hold on the
legacy layout too. They earn their place on a cluster where the component manifests do
install them - an OLM-managed one - and they cost a single API read each.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import pytest
from kubernetes import client
from kubernetes.client.exceptions import ApiException

from utilities import lmeval
from utilities.kube import read_deployment
from utilities.nemo import NEMO_NAME, create_nemo
from utilities.release import RELEASE_OPTION, RELEASE_VAR, declared_release, release
from utilities.trustyai import (
    WORKLOAD_OPERATOR_DEPLOYMENT,
    crd_exists,
    describe_module_conditions,
    module_api_version,
    module_conditions,
    patch_module,
    poke_module,
    read_module,
    wait_for_module_condition,
    wait_for_module_reconciled,
)

LOGGER = logging.getLogger(__name__)

pytestmark = [pytest.mark.lmeval, pytest.mark.usefixtures("trustyai_module")]


@pytest.fixture(autouse=True)
def requires_declared_release() -> None:
    """Every check here is a release boundary, so the run has to name a release.

    An undeclared run is the harness's default and applies to everything, which
    for this module means conflicting expectations: on a cluster that still
    serves LMEvalJob the offboarded-release checks fail, and on one that
    offboarded it the legacy reverse check does. Declining to guess which side
    the cluster is on is the point: the checks compare the cluster against a
    declared release, so without one they skip and name the flag instead of
    failing a healthy install either way.
    """
    if declared_release() is None:
        pytest.skip(
            f"the offboarding checks are release boundaries; pass {RELEASE_OPTION} (or set {RELEASE_VAR}) to run them"
        )


# The release that stops serving LMEvalJob, and the last train that serves it: the
# reverse checks below run on every 3.6 patch release and stop at 3.7, where the
# offboarded-release checks take over. An inclusive `max="3.6"` would stop at 3.6.0.
OFFBOARDED_RELEASE = "3.7"
LEGACY_RELEASE = "3.6"

# Cluster-scoped RBAC the removed component and the Kueue job manager contributed, from
# config/components/{lmes,job-mgr}/rbac. Names rather than labels: these were rendered
# by Kustomize with fixed names, and a leftover role under any of them grants a resource
# no controller reads.
RETIRED_CLUSTER_ROLES = ("lmes-manager-role", "lmeval-user-role", "job-mgr-manager-role")
RETIRED_CLUSTER_ROLE_BINDINGS = (
    "lmes-manager-rolebinding",
    "default-lmeval-user-rolebinding",
    "job-mgr-manager-rolebinding",
)
# The tasks ConfigMap the LMES component shipped; it was the benchmark list the removed
# controller mounted into an evaluation Pod.
RETIRED_CONFIG_MAP = "lmeval-tasks"

SERVICE_ARGUMENT = "--enable-services"


def _is_not_found(call, *args: Any, **kwargs: Any) -> bool:
    """Whether the API server answered 404, rather than the call succeeding or failing otherwise."""
    try:
        call(*args, **kwargs)
    except ApiException as exc:
        if exc.status == 404:
            return True
        raise AssertionError(f"expected 404, got {exc.status}: {exc.reason}") from exc
    return False


@release(min=OFFBOARDED_RELEASE)
def test_lmevaljob_crd_is_not_installed(api_client: client.ApiClient) -> None:
    """The CRD is gone: nothing serves `trustyai.opendatahub.io/v1alpha1 LMEvalJob`."""
    assert not crd_exists(api_client, lmeval.CRD_NAME), (
        f"{lmeval.CRD_NAME} is still installed on a release that offboards it; the CRD, its controller "
        "and its component manifests are removed together, so a surviving CRD means a partial upgrade"
    )


@release(min=OFFBOARDED_RELEASE)
def test_lmevaljob_resource_is_unknown_to_the_api(
    custom_api: client.CustomObjectsApi,
    workload_namespaces,
    request: pytest.FixtureRequest,
) -> None:
    """Creating one is a 404 unknown-kind, not a validation error or a permission denial.

    The distinction matters for the upgrade story: a 404 says the API server has no such
    resource and any manifest still carrying one fails at `kubectl apply` with the same
    answer, while a 403 or a 422 would mean the resource is still served and something
    else rejected the object.
    """
    namespace = workload_namespaces(request, prefix="trustyai-lmeval-retired")
    body = lmeval.job_manifest(namespace=namespace, name="retired")
    assert _is_not_found(
        custom_api.create_namespaced_custom_object,
        group=lmeval.API_GROUP,
        version=lmeval.API_VERSION,
        namespace=namespace,
        plural=lmeval.PLURAL,
        body=body,
    ), f"{lmeval.API_REFERENCE} {lmeval.KIND} is still served on {OFFBOARDED_RELEASE}"


@release(min=OFFBOARDED_RELEASE)
def test_lmes_component_rbac_is_not_installed(api_client: client.ApiClient) -> None:
    """The component's cluster-scoped RBAC is gone, the Kueue job manager's with it."""
    rbac = client.RbacAuthorizationV1Api(api_client)

    leftovers = [name for name in RETIRED_CLUSTER_ROLES if not _is_not_found(rbac.read_cluster_role, name=name)]
    assert not leftovers, f"ClusterRoles still installed on {OFFBOARDED_RELEASE}: {', '.join(leftovers)}"

    leftovers = [
        name for name in RETIRED_CLUSTER_ROLE_BINDINGS if not _is_not_found(rbac.read_cluster_role_binding, name=name)
    ]
    assert not leftovers, f"ClusterRoleBindings still installed on {OFFBOARDED_RELEASE}: {', '.join(leftovers)}"


@release(min=OFFBOARDED_RELEASE)
def test_lmes_task_config_map_is_not_deployed(core_client: client.CoreV1Api) -> None:
    """No namespace carries the benchmark list the removed controller mounted."""
    config_maps = core_client.list_config_map_for_all_namespaces(field_selector=f"metadata.name={RETIRED_CONFIG_MAP}")
    found = [f"{item.metadata.namespace}/{item.metadata.name}" for item in config_maps.items]
    assert not found, f"{RETIRED_CONFIG_MAP} is still deployed on {OFFBOARDED_RELEASE}: {', '.join(found)}"


def _enabled_services(deployment: client.V1Deployment) -> list[str]:
    """The services the workload operator was told to enable, from its arguments."""
    arguments = [
        argument for container in deployment.spec.template.spec.containers for argument in container.args or []
    ]
    for index, argument in enumerate(arguments):
        if argument.startswith(f"{SERVICE_ARGUMENT}="):
            value = argument.split("=", 1)[1]
            break
        if argument == SERVICE_ARGUMENT and index + 1 < len(arguments):
            value = arguments[index + 1]
            break
    else:
        raise AssertionError(f"the operator Deployment carries no {SERVICE_ARGUMENT} argument: {arguments}")
    return [service for service in value.split(",") if service]


def _module_services(trustyai_module: dict[str, Any] | None) -> dict[str, bool]:
    if trustyai_module is None:
        pytest.skip("the cluster has no TrustyAI module resource, so no service list was rendered")
    return (trustyai_module.get("spec") or {}).get("enabledServices") or {}


@release(min=OFFBOARDED_RELEASE)
def test_lmes_token_is_accepted_but_not_enabled(
    apps_client: client.AppsV1Api,
    namespace: str,
    trustyai_module: dict[str, Any] | None,
) -> None:
    """`lmes: true` on the module still starts the operator, and names no controller.

    The token has to stay accepted for one release so an operand rollout that still
    passes the previous service list starts instead of failing argument parsing. What it
    must not do is reach `--enable-services`, where it would name a controller that no
    longer exists.
    """
    services = _module_services(trustyai_module)
    if not services.get("lmes"):
        pytest.skip("the module resource does not enable the lmes service, so there is no token to drop")

    deployment = read_deployment(apps_client, name=WORKLOAD_OPERATOR_DEPLOYMENT, namespace=namespace)
    enabled = _enabled_services(deployment)
    LOGGER.info("module enables %s; operator was told %s", services, enabled)

    assert enabled, "the operator was told to enable no service at all"
    assert "LMES" not in enabled, (
        f"the workload operator is still told {SERVICE_ARGUMENT}={','.join(enabled)} on {OFFBOARDED_RELEASE}; "
        "the service has no controller left, so the token must be dropped when the arguments are rendered"
    )


@release(min=LEGACY_RELEASE, under=OFFBOARDED_RELEASE)
def test_lmes_token_names_a_controller(
    apps_client: client.AppsV1Api,
    namespace: str,
    trustyai_module: dict[str, Any] | None,
    api_client: client.ApiClient,
) -> None:
    """On the last release that serves LMEvalJob the token is a controller, and the CRD proves it."""
    services = _module_services(trustyai_module)
    if not services.get("lmes"):
        pytest.skip("the module resource does not enable the lmes service")

    deployment = read_deployment(apps_client, name=WORKLOAD_OPERATOR_DEPLOYMENT, namespace=namespace)
    enabled = _enabled_services(deployment)
    LOGGER.info("module enables %s; operator was told %s", services, enabled)

    assert "LMES" in enabled, (
        f"{LEGACY_RELEASE} serves LMEvalJob, so its controller is enabled; the operator was told {enabled}"
    )
    assert crd_exists(api_client, lmeval.CRD_NAME), (
        f"{lmeval.CRD_NAME} is not installed on {LEGACY_RELEASE}, which still serves the resource"
    )


# The service selection every LMES-only check converges the module on, and the annotation
# it uses to force a reconcile. An lmes-only spec is the rollout edge the offboarding
# leaves behind: the token is accepted and inert, so the resolved service set must still
# be the defaults - for the rendered arguments *and* for the operand health checks.
LMES_ONLY_SERVICES = {"tas": False, "lmes": True, "evalHub": False, "nemoGuardrails": False}
MODULE_POKE_ANNOTATION = "trustyai.opendatahub.io/offboarding-probe"


@pytest.fixture
def lmes_only_module(
    api_client: client.ApiClient,
    dynamic_client: Any,
    trustyai_module: dict[str, Any] | None,
) -> Iterator[dict[str, Any]]:
    """Run one check with the module selecting only the retired lmes token, then restore the spec.

    The module fixture adopts a resource it did not create without rewriting it, so this
    converges the spec for the duration of one check and restores exactly the selection it
    found in teardown. The wait before the check runs is the reconcile the patch triggers:
    the rendered arguments are only trustworthy once observedGeneration has caught up.
    """
    if trustyai_module is None:
        pytest.skip("no TrustyAI module resource; the lmes-only selection needs the module operator")
    api_version = module_api_version(api_client)
    original = read_module(dynamic_client, api_version)
    if (original.get("spec") or {}).get("mcpGuardrailsMode"):
        pytest.skip(
            "the module runs in mcpGuardrailsMode, which selects only NEMO_GUARDRAILS "
            "regardless of enabledServices (reconciler.go effectiveEnabledServices)"
        )
    original_spec = original.get("spec") or {}
    original_services = original_spec.get("enabledServices") or {}
    if original_services == LMES_ONLY_SERVICES:
        yield original
        return

    module_name = (trustyai_module.get("metadata") or {}).get("name")
    LOGGER.info("converging %s on an lmes-only selection for one check", module_name)
    patch_module(dynamic_client, api_version, {"spec": {"enabledServices": LMES_ONLY_SERVICES}})
    try:
        yield wait_for_module_reconciled(dynamic_client, api_version)
    finally:
        # A merge patch cannot remove a key, so the restore names every key the probe
        # wrote - null deletes it - and lets the original values win. A field that was
        # absent altogether is removed rather than left behind as an empty map.
        restore = {key: original_services.get(key) for key in LMES_ONLY_SERVICES}
        restore.update(original_services)
        restored = None if "enabledServices" not in original_spec else restore
        patch_module(dynamic_client, api_version, {"spec": {"enabledServices": restored}})
        patch_module(dynamic_client, api_version, {"metadata": {"annotations": {MODULE_POKE_ANNOTATION: None}}})
        wait_for_module_reconciled(dynamic_client, api_version)


@release(min=OFFBOARDED_RELEASE)
def test_lmes_only_selection_renders_the_default_services(
    apps_client: client.AppsV1Api,
    namespace: str,
    lmes_only_module: dict[str, Any],
) -> None:
    """An lmes-only selection still renders the default service list, not an empty one.

    `lmes` names no controller any more, so the selection carries no enabled service.
    The resolved set must therefore be the defaults - the operator is told
    `--enable-services=TAS,EVALHUB,NEMO_GUARDRAILS`, never an empty list, and never `LMES`.
    """
    deployment = read_deployment(apps_client, name=WORKLOAD_OPERATOR_DEPLOYMENT, namespace=namespace)
    enabled = _enabled_services(deployment)
    LOGGER.info("module selects only lmes; operator was told %s", enabled)

    assert set(enabled) == {"TAS", "EVALHUB", "NEMO_GUARDRAILS"}, (
        f"an lmes-only selection must resolve to the default services on {OFFBOARDED_RELEASE}; "
        f"the operator was told {SERVICE_ARGUMENT}={','.join(enabled)}"
    )


# The operand this check deploys pulls the NeMo Guardrails server image (~2.7 GB),
# so it carries the nemo marker even though it is an lmeval-section check: the
# standard section excludes nemo to keep the default run from paying for that pull,
# and the lmeval section's own marker still selects it.
@pytest.mark.nemo
@release(min=OFFBOARDED_RELEASE)
def test_lmes_only_selection_health_checks_the_default_service_operands(
    api_client: client.ApiClient,
    apps_client: client.AppsV1Api,
    core_client: client.CoreV1Api,
    dynamic_client: Any,
    namespace: str,
    workload_namespaces,
    request: pytest.FixtureRequest,
    lmes_only_module: dict[str, Any],
) -> None:
    """An lmes-only selection health-checks the operands it deploys, not just the operator.

    The regression this catches: resolving the LMES token to nothing while skipping the
    default set leaves the module reporting Ready from the operator Deployment alone, so
    an operand the stack deployed is never health-checked. The check creates a
    `NemoGuardrails` operand - a default service - and forces a module reconcile while
    the operand is still rolling out, which is a state the health checker must surface:
    `Ready=False` naming the instance. A module that skips operand checks reports
    `Ready=True` instead, which is the failure.
    """
    api_version = module_api_version(api_client)
    operand_namespace = workload_namespaces(request, prefix="trustyai-lmes-health")
    create_nemo(core_client, dynamic_client, operand_namespace)
    poke_module(dynamic_client, api_version, MODULE_POKE_ANNOTATION, operand_namespace)

    module = wait_for_module_condition(
        dynamic_client,
        api_version,
        condition_type="Ready",
        status="False",
        message_contains=("NEMO_GUARDRAILS", operand_namespace),
    )
    ready = module_conditions(module).get("Ready") or {}
    message = ready.get("message") or ""
    LOGGER.info("module Ready message while %s rolls out: %s", NEMO_NAME, message)

    assert "NEMO_GUARDRAILS" in message and operand_namespace in message, (
        f"the module reports Ready=False without naming the {NEMO_NAME} operand it deployed "
        f"({operand_namespace}/{NEMO_NAME}); conditions: {describe_module_conditions(module)}"
    )
