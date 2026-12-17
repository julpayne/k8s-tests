"""Health checks for the TrustyAI modular operator stack.

The module CRD, both operator Deployments, the singleton TrustyAI resource and
the module operator image, all read through the Kubernetes Python client. Both
managers are also checked against their own probes: a probe has to target a port
the container declares, which the API server does not check for it.

There is no manifest for the module resource: `k8s-tests deploy` applies it through
`utilities.stack`, and the `trustyai_module` fixture creates it when a cluster has
none, then waits for the workload operator the module operator deploys.

The module operator was split out of the operator for 3.6: an rhoai-3.5 checkout
deploys one operator directly and has no module to reconcile, so these checks apply
from 3.6 on and are skipped on an older release.

The module operator is deployed here on its own, without a platform operator, so
the check for the ConfigMaps a platform operator writes (`odh-trustyai-config`
and `trustyai-dsc-config`) has no subject on this harness and is not made.
"""

from __future__ import annotations

import logging

import pytest
from kubernetes import client
from kubernetes.dynamic import DynamicClient

from utilities.kube import assert_deployment_healthy, assert_probe_ports_declared, read_deployment
from utilities.kube import container_images as deployment_images
from utilities.release import release
from utilities.serving import (
    MODULE_CONDITION,
    REASON_AVAILABLE,
    SERVING_CRD_NAME,
    describe,
    serving_api_installed,
)
from utilities.trustyai import (
    MODULE_CRD_NAME,
    MODULE_IMAGE_VAR,
    MODULE_OPERATOR_DEPLOYMENT,
    WORKLOAD_OPERATOR_DEPLOYMENT,
    assert_module_observed_generation,
    assert_module_provisioning_succeeded,
    assert_module_ready,
    crd_exists,
    expected_image_from_env,
    module_api_version,
    module_conditions,
    wait_for_module_condition,
)

LOGGER = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.module,
    release(min="3.6"),
    pytest.mark.usefixtures("modular_trustyai_architecture", "trustyai_module"),
]

# The individual checks that are worth running after an upgrade carry `upgrade`; the ones
# whose assertion depends on which operands exist do not. `test_trustyai_module_cr_ready`
# is the reason for the distinction: the module's `Ready` aggregates the health of every
# enabled service's operand, so it is False whenever a TrustyAIService is on the cluster -
# which on Kind one always is, because it wants a Route. An upgrade run keeps exactly such
# an operand, so that check belongs to a fresh install and not to an upgrade.


@pytest.mark.upgrade
def test_trustyai_module_crd_exists(api_client: client.ApiClient) -> None:
    """Given TrustyAI is enabled, the module CRD is installed."""
    assert crd_exists(api_client, MODULE_CRD_NAME), f"CRD {MODULE_CRD_NAME} does not exist on the cluster"


@pytest.mark.upgrade
def test_trustyai_module_operator_deployment_available(
    apps_client: client.AppsV1Api, core_client: client.CoreV1Api, namespace: str
) -> None:
    """Given modular TrustyAI is enabled, the module operator Deployment is Available."""
    assert_deployment_healthy(
        apps_client=apps_client,
        core_client=core_client,
        name=MODULE_OPERATOR_DEPLOYMENT,
        namespace=namespace,
    )


@pytest.mark.upgrade
def test_trustyai_workload_operator_deployment_available(
    apps_client: client.AppsV1Api, core_client: client.CoreV1Api, namespace: str
) -> None:
    """Given the module operator reconciled, the workload operator Deployment is Available."""
    assert_deployment_healthy(
        apps_client=apps_client,
        core_client=core_client,
        name=WORKLOAD_OPERATOR_DEPLOYMENT,
        namespace=namespace,
    )


@release(min="3.7")
def test_module_operator_probe_ports_are_declared(apps_client: client.AppsV1Api, namespace: str) -> None:
    """The module operator's probes target ports its container declares.

    Kubernetes does not compare the two - a numeric probe port is dialed as given, and a
    named one is resolved against the declarations - so the declaration is what makes the
    target reviewable, and the only way a probe may name a port. Both managers declare
    theirs from 3.7 on.
    """
    assert_probe_ports_declared(read_deployment(apps_client, name=MODULE_OPERATOR_DEPLOYMENT, namespace=namespace))


@release(min="3.7")
def test_workload_operator_probe_ports_are_declared(apps_client: client.AppsV1Api, namespace: str) -> None:
    """The workload operator's probes target ports its container declares.

    The module operator renders the workload operator from the manifests in its image,
    so a declaration lost in that render is what this reads.
    """
    assert_probe_ports_declared(read_deployment(apps_client, name=WORKLOAD_OPERATOR_DEPLOYMENT, namespace=namespace))


def test_trustyai_module_cr_ready(dynamic_client: DynamicClient, api_client: client.ApiClient) -> None:
    """Given both operators reconciled, the singleton module resource is Ready."""
    api_version = module_api_version(api_client)
    LOGGER.info("waiting for %s to report Ready", MODULE_CRD_NAME)
    module = assert_module_ready(dynamic_client=dynamic_client, api_version=api_version)

    assert_module_provisioning_succeeded(module)
    assert_module_observed_generation(module)


@release(min="3.7")
def test_module_reports_an_installed_serving_api(dynamic_client: DynamicClient, api_client: client.ApiClient) -> None:
    """The other side of the optional API: where KServe is installed, the same condition says so.

    The absence is what `--section isvc-free` covers; this is the state a platform that
    does install serving reports, and it is skipped on the clusters that section runs on.

    The condition is waited for rather than `Ready`: `Ready` aggregates the health of every
    enabled service's operand instances, so it is `False` while any `TrustyAIService` is
    unready - and on Kind one always is, because it wants a Route - which has nothing to do
    with whether the serving API was noticed.
    """
    if not serving_api_installed(api_client):
        pytest.skip(f"{SERVING_CRD_NAME} is not installed; the serving integration is inactive on this cluster")

    module = wait_for_module_condition(
        dynamic_client=dynamic_client,
        api_version=module_api_version(api_client),
        condition_type=MODULE_CONDITION,
        status="True",
    )
    reported = module_conditions(module).get(MODULE_CONDITION)
    LOGGER.info("%s reports %s: %s", MODULE_CRD_NAME, MODULE_CONDITION, describe(reported))

    assert reported is not None, (
        f"{MODULE_CRD_NAME} reports no {MODULE_CONDITION} condition with {SERVING_CRD_NAME} installed; "
        f"conditions: {', '.join(sorted(module_conditions(module)))}"
    )
    assert reported.get("status") == "True", (
        f"{MODULE_CONDITION} is {reported.get('status')} with {SERVING_CRD_NAME} installed: {describe(reported)}"
    )
    assert reported.get("reason") == REASON_AVAILABLE, (
        f"{MODULE_CONDITION} reason is {reported.get('reason')!r}, expected {REASON_AVAILABLE!r}: {describe(reported)}"
    )


@pytest.mark.upgrade
def test_module_operator_runs_the_built_image(apps_client: client.AppsV1Api, namespace: str) -> None:
    """The module operator runs the image the harness built, when the run came through `k8s-tests test`."""
    expected = expected_image_from_env(MODULE_IMAGE_VAR)
    if expected is None:
        pytest.skip(f"{MODULE_IMAGE_VAR} is not set, so there is no built image to compare against")

    deployment = read_deployment(apps_client, name=MODULE_OPERATOR_DEPLOYMENT, namespace=namespace)
    images = deployment_images(deployment)
    LOGGER.info("%s/%s runs %s, expected %s", namespace, MODULE_OPERATOR_DEPLOYMENT, images, expected)

    assert expected in images, (
        f"deployment {namespace}/{MODULE_OPERATOR_DEPLOYMENT} runs {images}, expected the built image {expected}"
    )
