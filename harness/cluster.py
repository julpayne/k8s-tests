"""The Kind cluster: create it, wake it up, delete it, and run kubectl against it."""

from __future__ import annotations

import contextlib
import json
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

# Installation evidence only. A traffic probe is needed to verify enforcement. The only
# CNIs the harness knows are Kind's kindnet DaemonSet, Calico's calico-node DaemonSet
# (created by the pinned manifest) and Cilium's cilium DaemonSet. Evidence is matched
# against these names exactly; a pod counts only when a DaemonSet with one of these names
# owns it in the pod's ownerReferences, so an unrelated workload in kube-system cannot
# sway the decision.
KINDNET_DAEMONSET = "kindnet"
CALICO_DAEMONSET = "calico-node"
CILIUM_DAEMONSET = "cilium"
CNI_DAEMONSETS = (KINDNET_DAEMONSET, CALICO_DAEMONSET, CILIUM_DAEMONSET)
POLICY_CNI_DAEMONSETS = (CALICO_DAEMONSET, CILIUM_DAEMONSET)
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


_DIGITS = frozenset("0123456789")
_UNIT_NS = {"ns": 1, "us": 1000, "µs": 1000, "μs": 1000, "ms": 10**6, "s": 10**9, "m": 60 * 10**9, "h": 3600 * 10**9}
# time.ParseDuration accepts at most math.MaxInt64 nanoseconds for a nonnegative duration.
_MAX_DURATION_NS = 2**63 - 1
# The bound Go's own accumulation compares against before the final int64 check.
_HALF_UINT64 = 1 << 63
_HALF_UINT64_MINOR = _HALF_UINT64 // 10


def _go_leading_int(value: str, pos: int) -> tuple[int, int] | None:
    """Go's leadingInt: consume [0-9]* into a uint64 bounded at 1<<63.

    Returns (integer, next position), or None when Go reports an overflow.
    """
    integer = 0
    index = pos
    while index < len(value) and value[index] in _DIGITS:
        if integer > _HALF_UINT64_MINOR:
            return None
        integer = integer * 10 + (ord(value[index]) - ord("0"))
        if integer > _HALF_UINT64:
            return None
        index += 1
    return integer, index


def _go_leading_fraction(value: str, pos: int) -> tuple[int, float, int]:
    """Go's leadingFraction: consume [0-9]*, stopping accumulation on overflow.

    Returns (fraction, scale, next position). Like Go, an overflowing fraction
    keeps consuming digits without growing the value, instead of failing.
    """
    fraction = 0
    scale = 1.0
    index = pos
    overflow = False
    while index < len(value) and value[index] in _DIGITS:
        digit = ord(value[index]) - ord("0")
        if overflow:
            index += 1
            continue
        if fraction > (_HALF_UINT64 - 1) // 10:
            overflow = True
            index += 1
            continue
        y = fraction * 10 + digit
        if y > _HALF_UINT64:
            overflow = True
            index += 1
            continue
        fraction = y
        scale *= 10.0
        index += 1
    return fraction, scale, index


def _duration_total_ns(timeout: str) -> int:
    """Validate a nonnegative Go duration the way time.ParseDuration reads it.

    Go accumulates each component as a uint64, adds the fractional part via a
    float64 conversion, and refuses a positive total above math.MaxInt64. The
    Python-side validation mirrors that arithmetic exactly - rather than exact
    Decimal math - so a TIMEOUT this accepts is always safe for kubectl and
    Helm, including the exact signed 64-bit maximum nanoseconds.
    """
    value = timeout.strip()
    if value.startswith("-"):
        raise HarnessError(f"invalid TIMEOUT {timeout!r}, a leading '-' is not allowed")
    if value.startswith("+"):
        value = value[1:]
    if value.isascii() and value.isdigit():
        # Go requires a unit, so bare seconds are read as integer seconds.
        value += "s"
    if not value:
        raise HarnessError(f"invalid TIMEOUT {timeout!r}, expected a duration such as 300s or 1m30s")

    def overflow() -> HarnessError:
        return HarnessError(f"invalid TIMEOUT {timeout!r}, exceeds the signed 64-bit nanosecond limit")

    total = 0
    pos = 0
    end = len(value)
    while pos < end:
        if value[pos] != "." and value[pos] not in _DIGITS:
            raise HarnessError(f"invalid TIMEOUT {timeout!r}, expected a duration such as 300s or 1m30s")
        start = pos
        parsed = _go_leading_int(value, pos)
        if parsed is None:
            raise overflow()
        integer, pos = parsed
        whole_digits = pos != start
        fraction = 0
        scale = 1.0
        if pos < end and value[pos] == ".":
            pos += 1
            fraction_start = pos
            fraction, scale, pos = _go_leading_fraction(value, pos)
            fraction_digits = pos != fraction_start
        else:
            fraction_digits = False
        if not whole_digits and not fraction_digits:
            raise HarnessError(f"invalid TIMEOUT {timeout!r}, expected a duration such as 300s or 1m30s")
        unit_start = pos
        while pos < end and value[pos] != "." and value[pos] not in _DIGITS:
            pos += 1
        if unit_start == pos:
            raise HarnessError(f"invalid TIMEOUT {timeout!r}, missing unit in duration")
        unit_text = value[unit_start:pos]
        unit = _UNIT_NS.get(unit_text)
        if unit is None:
            raise HarnessError(f"invalid TIMEOUT {timeout!r}, unknown unit {unit_text!r} in duration")
        if integer > _HALF_UINT64 // unit:
            raise overflow()
        integer *= unit
        if fraction:
            # float64 is what Go uses for the fractional part of a component.
            integer += int(float(fraction) * (float(unit) / scale))
            if integer > _HALF_UINT64:
                raise overflow()
        total += integer
        if total > _HALF_UINT64:
            raise overflow()
    if total > _MAX_DURATION_NS:
        # The final signed 64-bit check Go applies to nonnegative durations.
        raise overflow()
    return total


def timeout_seconds(timeout: str) -> float:
    """Parse a nonnegative kubectl duration, including 1m30s and +300s, or bare seconds.

    Go durations allow one leading `+`, and kubectl and Helm accept it, so the shared
    parser does too; a leading `-` is still refused, and so is a second sign.
    """
    return _duration_total_ns(timeout) / 10**9


def duration_arg(timeout: str) -> str:
    """A duration kubectl and Helm accept: bare seconds gain an `s` suffix.

    `timeout_seconds` reads bare seconds for the Python-side deadlines, but
    kubectl's `--timeout` and Helm's `--timeout` parse Go durations, where a
    bare `300` is "missing unit in duration". Normalize bare values to `<n>s`
    before any command runs, so both spellings mean the same thing everywhere;
    suffixed durations such as `20s` and `1m30s` are passed through unchanged,
    as is a leading `+`, which Go durations allow. Suffixes are safe to pass
    through because the validation mirrors Go's own arithmetic, so a TIMEOUT it
    accepts parses identically under kubectl and Helm.
    """
    value = timeout.strip()
    _duration_total_ns(value)  # refuse an invalid TIMEOUT before any command runs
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


def _owned_cni_daemonsets(listing: str) -> set[str]:
    """The expected CNI DaemonSets that own a pod in an API listing.

    A pod's name says nothing about what created it, so only the ownerReferences decide:
    a pod counts for a CNI only when a DaemonSet ownerReference names one of the expected
    DaemonSets. A listing that cannot be parsed is an error, not "no pods": reading a
    broken response as an empty cluster is how a second CNI lands on an existing one.
    """
    try:
        items = json.loads(listing)["items"]
    except (ValueError, KeyError, TypeError) as exc:
        raise HarnessError("cannot parse the kube-system pods to pick a CNI") from exc
    if not isinstance(items, list):
        raise HarnessError("cannot parse the kube-system pods to pick a CNI")
    owned: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        metadata = item.get("metadata")
        if not isinstance(metadata, dict):
            continue
        owners = metadata.get("ownerReferences")
        if not isinstance(owners, list):
            continue
        for owner in owners:
            if not isinstance(owner, dict):
                continue
            name = owner.get("name")
            if owner.get("kind") == "DaemonSet" and name in CNI_DAEMONSETS:
                owned.add(str(name))
    return owned


def _kube_system_pods(settings: Settings) -> set[str]:
    """The expected CNI DaemonSets that own a pod in kube-system.

    The pod names alone cannot show what created them, so this reads the listing as
    JSON and keeps a pod only when a DaemonSet with an expected name owns it. A listing
    that fails or cannot be parsed is an error, not an empty list: reading "no CNI pods"
    from a kubectl that could not talk to the API would install a second CNI on an
    existing cluster, which is the one mistake this path must not make.
    """
    result = kube_result(settings, "-n", "kube-system", "get", "pods", "-o", "json")
    if result.returncode != 0:
        detail = ((result.stderr or "") or (result.stdout or "")).strip()
        message = "cannot read the kube-system pods to pick a CNI"
        raise HarnessError(f"{message}: {detail}" if detail else message)
    return _owned_cni_daemonsets(result.stdout or "")


def _kube_system_daemonsets(settings: Settings) -> set[str]:
    """The expected CNI DaemonSets in kube-system.

    The persistent half of the CNI evidence: a CNI whose pods are deleted, pending, or
    never scheduled on a node that is not Ready still exists as a DaemonSet - Kind
    creates kindnet as one, and the pinned Calico manifest creates calico-node as one.
    Only the expected names count, matched exactly, so a DaemonSet such as
    calico-node-debug is not evidence. A listing that fails is an error, not an empty
    list, for the same reason the pod listing is.
    """
    result = kube_result(settings, "-n", "kube-system", "get", "daemonsets", "-o", "name")
    if result.returncode != 0:
        detail = ((result.stderr or "") or (result.stdout or "")).strip()
        message = "cannot read the kube-system daemonsets to pick a CNI"
        raise HarnessError(f"{message}: {detail}" if detail else message)
    names: set[str] = set()
    for line in (result.stdout or "").splitlines():
        name = line.strip().rsplit("/", 1)[-1]
        if name in CNI_DAEMONSETS:
            names.add(name)
    return names


def _cni_evidence(settings: Settings) -> set[str]:
    """Which expected CNI DaemonSets kube-system shows.

    The result is the expected DaemonSets seen either as DaemonSets in kube-system or as
    owners of a pod there; the pod's ownerReference has to name the DaemonSet, so an
    unrelated workload is never evidence. Either lookup failing raises rather than
    reporting an empty cluster: without both halves there is no way to tell an
    interrupted bootstrap from a CNI whose pods are gone, and guessing "no CNI" is how a
    second CNI lands on an existing cluster. Empty listings alone cannot rule out a CNI
    installed in another namespace.
    """
    return _kube_system_pods(settings) | _kube_system_daemonsets(settings)


def policy_cni_detected(settings: Settings) -> bool:
    """Whether kube-system shows Calico or Cilium evidence."""
    return bool(_cni_evidence(settings) & set(POLICY_CNI_DAEMONSETS))


def warn_on_policy_cni(settings: Settings) -> None:
    """Explain which CNI evidence was found and how to verify enforcement."""
    try:
        detected = policy_cni_detected(settings)
    except HarnessError as exc:
        warn(
            f"cannot verify whether the cluster enforces NetworkPolicy ({exc}); "
            "treat egress-denial results as unknown, not as isolation evidence"
        )
        return
    if detected:
        warn(
            "Calico or Cilium resources detected. NetworkPolicy enforcement is unverified. "
            "Use a curl probe pod to check allowed and denied traffic before recording isolation results."
        )
    else:
        warn(
            "No Calico or Cilium resources detected in kube-system. Kind's default kindnet ignores "
            "NetworkPolicy. Record functional results only. For denial tests, create a cluster with "
            "CNI=calico and verify enforcement with a curl probe pod."
        )


def load_kind_config(path: Path) -> dict:
    """The Kind configuration at `path` as a mapping, or `HarnessError` when it is unusable."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HarnessError(f"cannot read the Kind configuration at {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise HarnessError(f"cannot read the Kind configuration at {path} as UTF-8: {exc}") from exc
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
    # Have Kind mark the nodes at registration, before even our first API
    # request can fail. The marker belongs to this cluster, not its reusable name.
    nodes = base.get("nodes")
    if nodes is None or nodes == []:
        nodes = [{"role": "control-plane"}]
    if not isinstance(nodes, list):
        raise HarnessError(f"expected a list of nodes in the Kind configuration at {source}")
    marked = []
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("labels", {}), dict):
            raise HarnessError(f"invalid node or labels in the Kind configuration at {source}")
        labels = node.get("labels", {})
        if labels.get(CALICO_BOOTSTRAP, "pending") != "pending":
            raise HarnessError(f"conflicting {CALICO_BOOTSTRAP} label in the Kind configuration at {source}")
        marked.append({**node, "labels": {**labels, CALICO_BOOTSTRAP: "pending"}})
    effective = {**base, "nodes": marked}
    effective["networking"] = {**networking, "disableDefaultCNI": True, "podSubnet": KIND_CALICO_POOL}
    return effective


def default_cni_disabled(config: dict) -> bool:
    """Whether the effective config disables Kind's default CNI."""
    networking = config.get("networking")
    return isinstance(networking, dict) and networking.get("disableDefaultCNI") is True


def _write_temp_kind_config(config: dict) -> Path:
    """The effective config written to a temporary file for `kind create cluster --config`.

    A file that was written and closed is left in place for `create` to remove once Kind
    has run. If writing or closing the file fails, it is removed and the failure propagates.
    """
    path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", prefix="k8s-tests-kind-", suffix=".yaml", delete=False, encoding="utf-8"
        ) as handle:
            path = Path(handle.name)
            yaml.safe_dump(config, handle)
            return path
    except BaseException:
        if path is not None:
            # The write or close failure is what the caller needs; an unlink problem must not hide it.
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
        raise


def require_kind_context(settings: Settings) -> None:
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
            "Check KUBE_CONTEXT and KIND_CLUSTER."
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


def _require_pending_bootstrap(settings: Settings, legacy_pending: bool) -> None:
    """Only resume on an explicitly marked cluster with all nodes reporting Ready=False."""
    listing = kube(settings, "get", "nodes", "-o", "json", capture=True)
    try:
        items = json.loads(listing)["items"]
    except (ValueError, KeyError, TypeError):
        items = None
    if not isinstance(items, list) or not items or not all(_node_ready_condition(node) == "False" for node in items):
        raise HarnessError("cannot resume Calico bootstrap unless every node explicitly reports NotReady (Ready=False)")
    if not legacy_pending:
        for node in items:
            metadata = node.get("metadata")
            labels = metadata.get("labels") if isinstance(metadata, dict) else None
            if not isinstance(labels, dict) or labels.get(CALICO_BOOTSTRAP) != "pending":
                raise HarnessError(
                    f"cannot verify an interrupted Calico bootstrap on {settings.kind_cluster}. "
                    "Refusing to install a second CNI. Recreate the cluster with CNI=calico."
                )


def ensure_calico(settings: Settings) -> None:
    """Apply only to an identified Calico cluster or a marked bootstrap, including on first creation."""
    timeout = duration_arg(settings.timeout)
    require_kind_context(settings)
    evidence = _cni_evidence(settings)
    kindnet = KINDNET_DAEMONSET in evidence
    calico = CALICO_DAEMONSET in evidence
    other = sorted(evidence & set(POLICY_CNI_DAEMONSETS) - {CALICO_DAEMONSET})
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
    # Also accept the namespace annotation left by earlier harness versions.
    marker = kube(
        settings,
        "get",
        "namespace",
        "kube-system",
        "-o",
        f'go-template={{{{with .metadata.annotations}}}}{{{{index . "{CALICO_BOOTSTRAP}"}}}}{{{{end}}}}',
        capture=True,
    )
    if not calico:
        _require_pending_bootstrap(settings, marker == "pending")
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
        f"--timeout={timeout}",
    )
    kube(settings, "label", "nodes", "-l", f"{CALICO_BOOTSTRAP}=pending", f"{CALICO_BOOTSTRAP}-")
    if marker == "pending":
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

    start_nodes(settings)
    start_registry(settings)
    info(f"waiting for the API server on context {settings.kube_context}")
    wait_for_api(settings)
    if settings.cni == "calico":
        ensure_calico(settings)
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
    "CALICO_DAEMONSET",
    "CALICO_MANIFEST",
    "CILIUM_DAEMONSET",
    "CNI_DAEMONSETS",
    "DEFAULT_API_TIMEOUT",
    "KINDNET_DAEMONSET",
    "KIND_CALICO_POOL",
    "NODE_LABEL",
    "POLICY_CNI_DAEMONSETS",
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
    "policy_cni_detected",
    "require_kind_context",
    "start_nodes",
    "start_registry",
    "status",
    "timeout_seconds",
    "wait_for_api",
    "warn_on_policy_cni",
]
