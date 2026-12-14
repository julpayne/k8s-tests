"""The Kind cluster: create it, wake it up, delete it, and run kubectl against it."""

from __future__ import annotations

import subprocess
import time

from harness import resources
from harness.config import Settings
from harness.engine import cluster_owner_engine, container_engine, container_state, start_container
from harness.shell import HarnessError, environment, info, output, require_tool, run, warn

NODE_LABEL = "io.x-k8s.kind.cluster"

# How long a just-started node gets before the API server has to answer.
DEFAULT_API_TIMEOUT = 300

# Pinned Calico manifest, applied after cluster creation when CNI=calico. Pinned
# to an explicit patch release; never a `latest` URL, so a recreated cluster gets
# the same CNI every time.
CALICO_MANIFEST = "https://raw.githubusercontent.com/projectcalico/calico/v3.29.1/manifests/calico.yaml"

# What pods in kube-system prove the cluster can enforce a NetworkPolicy. Kind's
# kindnet is not on this list: it accepts NetworkPolicy objects and ignores them.
POLICY_CNI_MARKERS = ("calico-node", "cilium")


def kind_environment(settings: Settings, provider: str = "") -> dict[str, str]:
    """The environment Kind runs in, with the provider the cluster was created with.

    Without it Kind asks its default (docker) provider and reports a podman cluster as
    missing.
    """
    chosen = provider or settings.kind_provider or cluster_owner_engine(settings)
    return environment({"KIND_EXPERIMENTAL_PROVIDER": chosen})


def kube(
    settings: Settings,
    *args: object,
    check: bool = True,
    capture: bool = False,
    input_text: str | None = None,
) -> str:
    """Run kubectl pinned to the Kind context, returning its standard output."""
    result = run(
        [settings.kubectl, "--context", settings.kube_context, *args],
        check=check,
        capture=capture,
        input_text=input_text,
    )
    return (result.stdout or "").strip()


def kube_result(
    settings: Settings,
    *args: object,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run kubectl pinned to the Kind context and hand back the completed process.

    Both streams are captured and a failure is not raised, so a caller that has to read
    the exit status as well as the output - an apply that may be recoverable - can. A
    server-side apply reports its field conflicts on standard error.
    """
    return run(
        [settings.kubectl, "--context", settings.kube_context, *args],
        check=False,
        capture=True,
        input_text=input_text,
    )


def clusters(settings: Settings) -> list[str]:
    """The Kind clusters this host has, when Kind can list them."""
    result = run([settings.kind, "get", "clusters"], capture=True, check=False, env=kind_environment(settings))
    if result.returncode != 0:
        return []
    return [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]


def node_containers(settings: Settings) -> list[str]:
    """The containers that are this cluster's nodes, which only the engine can list."""
    listed = output(
        [
            container_engine(settings),
            "ps",
            "-a",
            "--filter",
            f"label={NODE_LABEL}={settings.kind_cluster}",
            "--format",
            "{{.Names}}",
        ]
    )
    return [line.strip() for line in listed.splitlines() if line.strip()]


def start_nodes(settings: Settings) -> None:
    """Start the node containers, which a podman machine restart leaves stopped."""
    for node in node_containers(settings):
        if container_state(settings, node) == "running":
            continue
        info(f"starting Kind node {node}")
        start_container(settings, node)


def start_registry(settings: Settings) -> None:
    """Start the local registry container when a previous run left it stopped."""
    from harness.registry import registry_name

    name = registry_name(settings)
    state = container_state(settings, name)
    if state and state != "running":
        info(f"starting local registry {name}")
        start_container(settings, name)


def timeout_seconds(timeout: str) -> int:
    """A kubectl duration - `300s`, `5m`, a bare number - as seconds."""
    value = timeout.strip()
    if value.isdigit():
        return int(value)
    for suffix, scale in (("s", 1), ("m", 60), ("h", 3600)):
        if value.endswith(suffix) and value[: -len(suffix)].isdigit():
            return int(value[: -len(suffix)]) * scale
    return DEFAULT_API_TIMEOUT


def wait_for_api(settings: Settings) -> None:
    """Wait for the API server, which a just-started node needs a moment to answer."""
    deadline = time.monotonic() + timeout_seconds(settings.timeout)
    while time.monotonic() < deadline:
        if (
            run(
                [settings.kubectl, "--context", settings.kube_context, "get", "--raw=/readyz"],
                capture=True,
                check=False,
            ).returncode
            == 0
        ):
            return
        time.sleep(2)
    raise HarnessError(f"the API server for {settings.kube_context} did not become reachable within {settings.timeout}")


def _kube_system_pods(settings: Settings) -> str:
    """The names of the pods in kube-system, or an empty string when the API cannot be read."""
    return kube(settings, "-n", "kube-system", "get", "pods", "-o", "name", check=False, capture=True)


def policy_enforced(settings: Settings) -> bool:
    """Whether a policy-enforcing CNI (Calico or Cilium) runs in this cluster."""
    pods = _kube_system_pods(settings)
    return any(marker in pods for marker in POLICY_CNI_MARKERS)


def warn_on_policy_cni(settings: Settings) -> None:
    """Say loudly when the cluster cannot enforce NetworkPolicy (never silently)."""
    if policy_enforced(settings):
        return
    warn(
        "no policy-enforcing CNI (Calico or Cilium) found: the Kind default kindnet accepts "
        "NetworkPolicy objects but does not enforce them, so sandbox egress isolation is not "
        "real on this cluster; record functional results only, never isolation results "
        "(recreate the cluster with CNI=calico for a cluster that enforces them)"
    )


def ensure_calico(settings: Settings, created: bool) -> None:
    """Apply the pinned Calico manifest and wait for `calico-node`, or refuse the switch.

    A Kind cluster created with kindnet cannot take over the pod network afterwards,
    so an existing kindnet cluster with CNI=calico requested is stopped with the way
    out instead of being quietly left non-enforcing or left to run two CNIs. An
    existing cluster already running a non-Calico policy CNI (Cilium) is stopped the
    same way: a calico-node rollout beside it would still leave Cilium as the network
    CNI, so its readiness cannot be reported as Calico taking over. A cluster with no
    CNI at all - a Calico bootstrap interrupted before the manifest was applied -
    resumes the bootstrap instead of being refused.
    """
    if not created:
        pods = _kube_system_pods(settings)
        other = [marker for marker in POLICY_CNI_MARKERS if marker != "calico-node" and marker in pods]
        if other:
            raise HarnessError(
                f"CNI=calico was requested but Kind cluster {settings.kind_cluster} already exists with "
                f"a non-Calico policy CNI ({', '.join(other)}); a Kind cluster cannot switch CNI after creation. "
                "Run 'k8s-tests down' and create it again with CNI=calico."
            )
        if "calico-node" not in pods and "kindnet" in pods:
            raise HarnessError(
                f"CNI=calico was requested but Kind cluster {settings.kind_cluster} already exists and was "
                "created without it; a Kind cluster cannot switch CNI after creation. "
                "Run 'k8s-tests down' and create it again with CNI=calico."
            )
        # No CNI at all: a Calico bootstrap interrupted before the manifest was
        # applied. Applying it now is what the fresh-create path does next.
    info(f"applying the pinned Calico manifest ({CALICO_MANIFEST})")
    kube(settings, "apply", "-f", CALICO_MANIFEST)
    info("waiting for the Calico node rollout")
    kube(settings, "-n", "kube-system", "rollout", "status", "daemonset/calico-node", f"--timeout={settings.timeout}")


def create(settings: Settings) -> None:
    """Create the Kind cluster (idempotent), wake its nodes up, and wait for them."""
    require_tool(settings.kind, "install kind, or set KIND to its path")
    require_tool(settings.kubectl, "install kubectl, or set KUBECTL to its path")

    if settings.kind_cluster in clusters(settings):
        info(f"Kind cluster {settings.kind_cluster} already exists")
        created = False
    else:
        if settings.cni == "calico" and not settings.kind_config:
            info("CNI=calico: creating the cluster without the default CNI")
            default = resources.kind_calico_config()
        else:
            if settings.cni == "calico":
                warn(
                    "KIND_CONFIG is set; the Calico manifest will still be applied after creation — "
                    "the config has to disable the default CNI for that to make sense"
                )
            default = resources.kind_config()
        config = resources.resolve(settings.kind_config, default)
        if not config.is_file():
            raise HarnessError(f"no Kind configuration at {config}; set KIND_CONFIG to one")
        command: list[object] = [
            settings.kind,
            "create",
            "cluster",
            "--name",
            settings.kind_cluster,
            "--config",
            config,
        ]
        if settings.kind_node_image:
            command += ["--image", settings.kind_node_image]
        info(f"creating Kind cluster {settings.kind_cluster}")
        # A cluster without a CNI never becomes Ready, so Kind's own readiness wait
        # can only time out; Calico is applied right after the API answers and the
        # nodes are waited on after that.
        wait = "0s" if settings.cni == "calico" and not settings.kind_config else "5m"
        run([*command, "--wait", wait], env=kind_environment(settings))
        created = True

    start_nodes(settings)
    start_registry(settings)
    wait_for_api(settings)
    if settings.cni == "calico":
        ensure_calico(settings, created)
    kube(settings, "wait", "--for=condition=Ready", "nodes", "--all", f"--timeout={settings.timeout}")
    warn_on_policy_cni(settings)
    info(f"Kind cluster {settings.kind_cluster} is ready on context {settings.kube_context}")


def delete(settings: Settings) -> None:
    require_tool(settings.kind, "install kind, or set KIND to its path")
    info(f"deleting Kind cluster {settings.kind_cluster}")
    run([settings.kind, "delete", "cluster", "--name", settings.kind_cluster], env=kind_environment(settings))


def logs(settings: Settings) -> None:
    """Tail the module and workload operator logs."""
    warn("tailing the operator logs; Ctrl-C stops the tail")
    run(
        [
            settings.kubectl,
            "--context",
            settings.kube_context,
            "-n",
            settings.namespace,
            "logs",
            "-l",
            "control-plane=controller-manager",
            "--tail=100",
            "-f",
        ]
    )


def status(settings: Settings) -> None:
    """What is running: the module CR, the operators, EvalHub, the emulator and their pods."""
    emulator_namespace = settings.emulator_namespace or settings.namespace
    reads = (
        ("get", "trustyais.components.platform.opendatahub.io"),
        ("-n", settings.namespace, "get", "deployment,pods", "-l", "app.kubernetes.io/name=trustyai-operator-module"),
        ("-n", settings.namespace, "get", "deployment,pods", "-l", "control-plane=trustyai-service-operator"),
        ("get", "evalhubs.trustyai.opendatahub.io", "-A"),
        ("get", "deploy,pods", "-A", "-l", "app=eval-hub"),
        ("-n", emulator_namespace, "get", "deployment,service,pods", "-l", "app=vllm-emulator"),
    )
    for read in reads:
        printed = kube(settings, *read, "--ignore-not-found", check=False)
        if printed:
            print(printed)


__all__ = [
    "CALICO_MANIFEST",
    "DEFAULT_API_TIMEOUT",
    "NODE_LABEL",
    "POLICY_CNI_MARKERS",
    "clusters",
    "create",
    "delete",
    "ensure_calico",
    "kind_environment",
    "kube",
    "kube_result",
    "logs",
    "node_containers",
    "policy_enforced",
    "start_nodes",
    "start_registry",
    "status",
    "timeout_seconds",
    "wait_for_api",
    "warn_on_policy_cni",
]
