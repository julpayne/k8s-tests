"""The Kind cluster: create it, wake it up, delete it, and run kubectl against it."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from pathlib import Path

import yaml

from harness import resources
from harness.config import Settings
from harness.engine import cluster_owner_engine, container_engine, container_state, start_container
from harness.shell import HarnessError, environment, info, output, require_tool, run, warn

NODE_LABEL = "io.x-k8s.kind.cluster"

# How long a just-started node gets before the API server has to answer.
DEFAULT_API_TIMEOUT = 300

# The pod-network subnet the pinned Calico manifest pools from. A Kind cluster created
# without a matching `networking.podSubnet` would get Calico's default pool anyway, so
# the effective config always carries this one when Calico is requested.
KIND_CALICO_POOL = "192.168.0.0/16"

# Pinned Calico manifest, applied after cluster creation when CNI=calico. Pinned
# to an explicit patch release; never a `latest` URL, so a recreated cluster gets
# the same CNI every time.
CALICO_MANIFEST = "https://raw.githubusercontent.com/projectcalico/calico/v3.29.1/manifests/calico.yaml"

# What pods or DaemonSets in kube-system prove the cluster can enforce a NetworkPolicy. Kind's
# kindnet is not on this list: it accepts NetworkPolicy objects and ignores them.
POLICY_CNI_MARKERS = ("calico-node", "cilium")
CALICO_BOOTSTRAP = "k8s-tests.trustyai.org/calico-bootstrap"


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


_DURATION_PART = re.compile(r"([0-9]+(?:\.[0-9]*)?|\.[0-9]+)(ns|us|µs|μs|ms|s|m|h)")
_UNIT_SECONDS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "μs": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600}


def timeout_seconds(timeout: str) -> float:
    """Parse a nonnegative kubectl duration, including 1m30s and +300s, or bare seconds.

    Go durations allow one leading `+`, and kubectl and Helm accept it, so the shared
    parser does too; a leading `-` is still refused, and so is a second sign.
    """
    value = timeout.strip()
    if value.startswith("+"):
        value = value[1:]
    if value.isascii() and value.isdigit():
        return float(value)
    offset = 0
    seconds = 0.0
    while part := _DURATION_PART.match(value, offset):
        seconds += float(part[1]) * _UNIT_SECONDS[part[2]]
        offset = part.end()
    if not offset or offset != len(value):
        raise HarnessError(f"invalid TIMEOUT {timeout!r}, expected a duration such as 300s or 1m30s")
    return seconds


def duration_arg(timeout: str) -> str:
    """A duration kubectl and Helm accept: bare seconds gain an `s` suffix.

    `timeout_seconds` reads bare seconds for the Python-side deadlines, but
    kubectl's `--timeout` and Helm's `--timeout` parse Go durations, where a
    bare `300` is "missing unit in duration". Normalize bare values to `<n>s`
    before any command runs, so both spellings mean the same thing everywhere;
    suffixed durations such as `20s` and `1m30s` are passed through unchanged,
    as is a leading `+`, which Go durations allow.
    """
    value = timeout.strip()
    timeout_seconds(value)  # refuse an invalid TIMEOUT before any command runs
    bare = value[1:] if value.startswith("+") else value
    if bare.isascii() and bare.isdigit():
        return f"{bare}s"
    return value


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
    """The names of the pods in kube-system.

    A listing that fails is an error, not an empty list: reading "no CNI pods" from a
    kubectl that could not talk to the API would install a second CNI on an existing
    cluster, which is the one mistake this path must not make.
    """
    result = kube_result(settings, "-n", "kube-system", "get", "pods", "-o", "name")
    if result.returncode != 0:
        detail = ((result.stderr or "") or (result.stdout or "")).strip()
        message = "cannot read the kube-system pods to pick a CNI"
        raise HarnessError(f"{message}: {detail}" if detail else message)
    return (result.stdout or "").strip()


def _kube_system_daemonsets(settings: Settings) -> str:
    """The names of the DaemonSets in kube-system.

    The persistent half of the CNI evidence: a CNI whose pods are deleted, pending, or
    never scheduled on a node that is not Ready still exists as a DaemonSet - Kind
    creates kindnet as one, and the pinned Calico manifest creates calico-node as one.
    A listing that fails is an error, not an empty list, for the same reason the pod
    listing is.
    """
    result = kube_result(settings, "-n", "kube-system", "get", "daemonsets", "-o", "name")
    if result.returncode != 0:
        detail = ((result.stderr or "") or (result.stdout or "")).strip()
        message = "cannot read the kube-system daemonsets to pick a CNI"
        raise HarnessError(f"{message}: {detail}" if detail else message)
    return (result.stdout or "").strip()


def _cni_evidence(settings: Settings) -> str:
    """Pod and DaemonSet names in kube-system: which CNI a cluster carries, if any.

    Either lookup failing raises rather than reporting an empty cluster: without both
    halves there is no way to tell an interrupted bootstrap from a CNI whose pods are
    gone, and guessing "no CNI" is how a second CNI lands on an existing cluster.
    Empty listings alone cannot rule out a CNI installed in another namespace.
    """
    return f"{_kube_system_pods(settings)}\n{_kube_system_daemonsets(settings)}"


def policy_enforced(settings: Settings) -> bool:
    """Whether a policy-enforcing CNI (Calico or Cilium) is present in this cluster."""
    evidence = _cni_evidence(settings)
    return any(marker in evidence for marker in POLICY_CNI_MARKERS)


def warn_on_policy_cni(settings: Settings) -> None:
    """Say loudly when the cluster cannot enforce NetworkPolicy (never silently)."""
    try:
        enforced = policy_enforced(settings)
    except HarnessError as exc:
        warn(
            f"cannot verify whether the cluster enforces NetworkPolicy ({exc}); "
            "treat egress-denial results as unknown, not as isolation evidence"
        )
        return
    if enforced:
        return
    warn(
        "no policy-enforcing CNI (Calico or Cilium) found: the Kind default kindnet accepts "
        "NetworkPolicy objects but does not enforce them, so sandbox egress isolation is not "
        "real on this cluster; record functional results only, never isolation results "
        "(recreate the cluster with CNI=calico for a cluster that enforces them)"
    )


def load_kind_config(path: Path) -> dict:
    """The Kind configuration at `path` as a mapping, or `HarnessError` when it is unusable."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HarnessError(f"cannot read the Kind configuration at {path}: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise HarnessError(f"cannot parse the Kind configuration at {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise HarnessError(f"the Kind configuration at {path} is not a mapping; expected a kind Cluster object")
    return data


def calico_kind_config(base: dict, source: Path) -> dict:
    """The base config with the networking a Calico cluster needs, or `HarnessError` on conflict.

    Other settings in `base` are preserved. A `networking` block that fights the pinned
    Calico manifest - the default CNI left enabled, or a pod subnet the manifest's default
    pool does not cover - is refused before anything is created, rather than discovered as
    a timed-out wait or a cluster two CNIs disagree over. An absent `networking` block, or
    absent keys within it, are filled in; `podSubnet` already set to the pool is kept.
    """
    networking = base.get("networking")
    if networking is None:
        networking = {}
    if not isinstance(networking, dict):
        raise HarnessError(
            f"the Kind configuration at {source} sets `networking` to a non-mapping value; "
            "expected `disableDefaultCNI` and `podSubnet`"
        )
    disable = networking.get("disableDefaultCNI")
    if disable is not None and disable is not True:
        raise HarnessError(
            f"the Kind configuration at {source} sets networking.disableDefaultCNI to {disable!r} "
            "but CNI=calico was requested; set it to true (or drop it and let the harness set it), "
            "or use CNI=kindnet"
        )
    subnet = networking.get("podSubnet")
    if subnet is not None and str(subnet) != KIND_CALICO_POOL:
        raise HarnessError(
            f"the Kind configuration at {source} sets networking.podSubnet to {subnet!r}, but the pinned "
            f"Calico manifest pools {KIND_CALICO_POOL}; set podSubnet to {KIND_CALICO_POOL} "
            "(or drop it and let the harness set it)"
        )
    effective = dict(base)
    effective["networking"] = {**networking, "disableDefaultCNI": True, "podSubnet": KIND_CALICO_POOL}
    return effective


def default_cni_disabled(config: dict) -> bool:
    """Whether the effective config disables Kind's default CNI."""
    networking = config.get("networking")
    return isinstance(networking, dict) and networking.get("disableDefaultCNI") is True


def _write_temp_kind_config(config: dict) -> Path:
    """The effective config written to a temporary file for `kind create cluster --config`."""
    with tempfile.NamedTemporaryFile(
        mode="w", prefix="k8s-tests-kind-", suffix=".yaml", delete=False, encoding="utf-8"
    ) as handle:
        yaml.safe_dump(config, handle)
        return Path(handle.name)


def _require_kind_context(settings: Settings) -> None:
    """Allow aliases only when the API server and CA match Kind's own kubeconfig."""
    # The output contains client keys. Suppress it on command and parse failures.
    result = run(
        [settings.kind, "get", "kubeconfig", "--name", settings.kind_cluster],
        env=kind_environment(settings),
        capture=True,
        check=False,
    )
    if result.returncode:
        raise HarnessError(f"cannot get kubeconfig for Kind cluster {settings.kind_cluster}")
    try:
        cluster = yaml.safe_load(result.stdout or "")["clusters"][0]["cluster"]
        server = cluster["server"]
        ca = cluster["certificate-authority-data"]
    except (yaml.YAMLError, KeyError, IndexError, TypeError):
        raise HarnessError(f"cannot identify Kind cluster {settings.kind_cluster} from its kubeconfig") from None
    identity = kube(
        settings,
        "config",
        "view",
        "--minify",
        "--flatten",
        "--raw",
        "-o",
        r'jsonpath={.clusters[0].cluster.server}{"\n"}{.clusters[0].cluster.certificate-authority-data}',
        capture=True,
    )
    if not server or not ca or identity.splitlines() != [server, ca]:
        raise HarnessError(
            f"context {settings.kube_context} does not match Kind cluster {settings.kind_cluster}. "
            "Check KUBE_CONTEXT and KIND_CLUSTER before installing Calico."
        )


def _node_ready_condition(item: object) -> str | None:
    """The `Ready` condition status of one node from an API listing, or None when it does not carry one."""
    if not isinstance(item, dict):
        return None
    status = item.get("status")
    if not isinstance(status, dict):
        return None
    conditions = status.get("conditions")
    if not isinstance(conditions, list):
        return None
    for condition in conditions:
        if isinstance(condition, dict) and condition.get("type") == "Ready":
            value = condition.get("status")
            return value if isinstance(value, str) else None
    return None


def ensure_calico(settings: Settings, created: bool) -> None:
    """Only bootstrap a new Kind cluster or resume a known Calico installation.

    Other CNIs may live outside kube-system. Record our intent before applying
    the manifest so an interrupted install can be distinguished from an unknown
    network even when no Calico resources have been created yet.
    """
    _require_kind_context(settings)
    if created:
        try:
            kube(settings, "annotate", "namespace", "kube-system", f"{CALICO_BOOTSTRAP}=pending")
        except HarnessError as exc:
            # Without the marker a rerun would refuse to identify the CNI on this
            # cluster, stranding one this invocation created (no kindnet, no Calico
            # yet). Remove only the cluster this invocation created; an existing
            # cluster is never deleted here.
            warn(
                f"cannot record the pending Calico bootstrap annotation ({exc}); "
                "deleting the Kind cluster this run created"
            )
            try:
                delete(settings)
            except HarnessError as cleanup:
                raise HarnessError(
                    f"cannot record the pending Calico bootstrap annotation on kube-system: {exc}; "
                    f"the Kind cluster {settings.kind_cluster} this run created could not be deleted either "
                    f"({cleanup}); run 'k8s-tests down' to remove it"
                ) from exc
            raise HarnessError(
                f"cannot record the pending Calico bootstrap annotation on kube-system: {exc}; "
                f"the Kind cluster {settings.kind_cluster} this run created has been deleted, "
                "so a retry starts clean"
            ) from exc
        pending = True
    else:
        evidence = _cni_evidence(settings)
        kindnet = "kindnet" in evidence
        calico = any(
            name == "daemonset.apps/calico-node" or name.startswith("pod/calico-node-")
            for name in evidence.splitlines()
        )
        other = [marker for marker in POLICY_CNI_MARKERS if marker != "calico-node" and marker in evidence]
        if other:
            raise HarnessError(
                f"CNI=calico was requested but Kind cluster {settings.kind_cluster} already exists with "
                f"a non-Calico policy CNI ({', '.join(other)}); a Kind cluster cannot switch CNI after creation. "
                "Run 'k8s-tests down' and create it again with CNI=calico."
            )
        if calico and kindnet:
            raise HarnessError(
                f"CNI=calico was requested but Kind cluster {settings.kind_cluster} already exists with both "
                "the kindnet and the Calico CNI; a Kind cluster cannot carry or switch CNIs in place. "
                "Run 'k8s-tests down' and create it again with CNI=calico."
            )
        if kindnet:
            raise HarnessError(
                f"CNI=calico was requested but Kind cluster {settings.kind_cluster} already exists and was "
                "created without it; a Kind cluster cannot switch CNI after creation. "
                "Run 'k8s-tests down' and create it again with CNI=calico."
            )
        marker = kube(
            settings,
            "get",
            "namespace",
            "kube-system",
            "-o",
            f'go-template={{{{with .metadata.annotations}}}}{{{{index . "{CALICO_BOOTSTRAP}"}}}}{{{{end}}}}',
            capture=True,
        )
        pending = marker == "pending"
        if not calico:
            if not pending:
                raise HarnessError(
                    f"cannot identify the CNI on {settings.kind_cluster} or verify an interrupted Calico bootstrap. "
                    "Refusing to install a second CNI. Recreate the cluster with CNI=calico."
                )
            listing = kube(settings, "get", "nodes", "-o", "json", capture=True)
            try:
                items = json.loads(listing).get("items")
            except ValueError:
                items = None
            # Every node in this one API response must carry a Ready condition reading
            # False. Reading both nodes and their conditions from the same listing means
            # a second worker registering mid-check cannot slip through, and a node
            # with no Ready condition, an empty list or an unparsable one is not verified.
            verified = isinstance(items, list) and bool(items)
            for item in items if isinstance(items, list) else []:
                if _node_ready_condition(item) != "False":
                    verified = False
                    break
            if not verified:
                raise HarnessError(
                    "cannot resume Calico bootstrap unless every node explicitly reports NotReady (Ready=False)"
                )
    info(f"applying the pinned Calico manifest ({CALICO_MANIFEST})")
    kube(settings, "apply", "-f", CALICO_MANIFEST)
    info("waiting for the Calico node rollout")
    kube(
        settings,
        "-n",
        "kube-system",
        "rollout",
        "status",
        "daemonset/calico-node",
        f"--timeout={duration_arg(settings.timeout)}",
    )
    if pending:
        kube(settings, "annotate", "namespace", "kube-system", f"{CALICO_BOOTSTRAP}-")


def create(settings: Settings) -> None:
    """Create the Kind cluster (idempotent), wake its nodes up, and wait for them."""
    # Refuse an invalid TIMEOUT before Kind runs, so a corrected retry creates the
    # cluster instead of finding one stranded without a CNI by this run.
    duration_arg(settings.timeout)
    require_tool(settings.kind, "install kind, or set KIND to its path")
    require_tool(settings.kubectl, "install kubectl, or set KUBECTL to its path")

    if settings.kind_cluster in clusters(settings):
        info(f"Kind cluster {settings.kind_cluster} already exists")
        created = False
    else:
        base_path = resources.resolve(settings.kind_config, resources.kind_config())
        if not base_path.is_file():
            raise HarnessError(f"no Kind configuration at {base_path}; set KIND_CONFIG to one")
        base = load_kind_config(base_path)
        temporary: Path | None = None
        if settings.cni == "calico":
            # The pinned Calico manifest needs the default CNI off and the pod subnet it
            # pools from; the shipped config has neither, so the effective config is built
            # in code instead of shipped as a second file to drift out of step.
            effective = calico_kind_config(base, base_path)
            if effective != base:
                temporary = _write_temp_kind_config(effective)
                config = temporary
            else:
                config = base_path
            info("CNI=calico: creating the cluster without the default CNI")
        else:
            effective = base
            config = base_path
            if default_cni_disabled(effective):
                warn(
                    "the effective Kind configuration disables the default CNI but CNI is not 'calico'; "
                    "no CNI will be installed and the nodes will not become Ready"
                )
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
        # A cluster without a CNI never becomes Ready, so Kind's own readiness wait can
        # only time out; Calico is applied right after the API answers and the nodes are
        # waited on after that. The wait comes from what the effective config says, not
        # from which file was picked.
        wait = "0s" if default_cni_disabled(effective) else "5m"
        try:
            run([*command, "--wait", wait], env=kind_environment(settings))
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        created = True

    start_nodes(settings)
    start_registry(settings)
    wait_for_api(settings)
    if settings.cni == "calico":
        ensure_calico(settings, created)
    kube(settings, "wait", "--for=condition=Ready", "nodes", "--all", f"--timeout={duration_arg(settings.timeout)}")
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
    "KIND_CALICO_POOL",
    "NODE_LABEL",
    "POLICY_CNI_MARKERS",
    "calico_kind_config",
    "clusters",
    "create",
    "default_cni_disabled",
    "delete",
    "duration_arg",
    "ensure_calico",
    "kind_environment",
    "kube",
    "kube_result",
    "load_kind_config",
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
