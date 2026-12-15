"""The OpenShell gateway, installed optionally on the Kind cluster.

Phase 1 of the sandboxed agent evaluation work (see the "OpenShell gateway (optional)"
section of the README, `README.md#openshell-gateway-optional`, and the RHAI-151961
epic). This is the development inner loop, not the evidence
source: Kind's default CNI (kindnet) accepts NetworkPolicy objects but does not
enforce them, and Kind has no SCC/PSA, SELinux/MCS, OVN, Audit, or OpenShift
namespace-UID allocation. Record functional results from it, never isolation results,
unless the cluster was created with `CNI=calico`.

`install_openshell` applies the pinned Agent Sandbox manifest, creates the sandbox
namespace, and `helm upgrade --install`s the pinned OpenShell gateway chart
(`oci://quay.io/ai-openshell/charts/openshell` at OPENSHELL_CHART_VERSION) with
`workspaceMode=shared`, the release namespace as the sandbox namespace, and a
StatefulSet workload. Idempotent: re-running performs the upgrade and re-verifies.
`--dry-run` renders every command without a cluster or Helm.
"""

from __future__ import annotations

import http.client
import json
import re
import shlex
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Sequence

from harness.cluster import kube, timeout_seconds, warn_on_policy_cni
from harness.config import Settings
from harness.shell import HarnessError, info, require_tool, run, warn

AGENT_SANDBOX_NAMESPACE = "agent-sandbox-system"
AGENT_SANDBOX_DEPLOYMENT = "agent-sandbox-controller"
# The chart's default `service.healthPort`; the health listener is not on the
# Service, so the readiness poll forwards to the StatefulSet's health port.
GATEWAY_HEALTH_PORT = 8081
HTTP_TIMEOUT = 5


def truthy(value: str) -> bool:
    """Whether a true/false-ish setting reads as true."""
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _command_text(command: Sequence[object]) -> str:
    return "  " + shlex.join(str(part) for part in command)


def _kube_command(settings: Settings, *args: object) -> list[str]:
    return [settings.kubectl, "--context", settings.kube_context, *[str(argument) for argument in args]]


def _kube(
    settings: Settings,
    dry_run: bool,
    *args: object,
    capture: bool = False,
    check: bool = True,
    input_text: str | None = None,
) -> str:
    """kubectl against this run's context, printed instead of executed on a dry run."""
    if dry_run:
        print(_command_text(_kube_command(settings, *args)))
        return ""
    return kube(settings, *args, capture=capture, check=check, input_text=input_text)


def _server_version(version: str) -> tuple[int, int] | None:
    match = re.match(r"v?(\d+)\.(\d+)", version.strip())
    return (int(match.group(1)), int(match.group(2))) if match else None


def require_server_version(settings: Settings) -> None:
    """Fail when the API server is older than the Kubernetes 1.29 OpenShell needs."""
    result = run(
        [settings.kubectl, "--context", settings.kube_context, "version", "-o", "json"], capture=True, check=False
    )
    try:
        data = json.loads(result.stdout or "{}")
        version = str((data.get("serverVersion") or {}).get("gitVersion", ""))
    except ValueError:
        version = ""
    if not version:
        raise HarnessError(f"cannot read the server version for context {settings.kube_context}")
    parsed = _server_version(version)
    if parsed is None:
        warn(f"could not parse the server version {version!r}; OpenShell needs Kubernetes 1.29 or newer")
        return
    if parsed < (1, 29):
        raise HarnessError(
            f"OpenShell needs Kubernetes 1.29 or newer; {settings.kube_context} is {version} "
            "(pin KIND_NODE_IMAGE to a newer node image)"
        )


def require_default_storage_class(settings: Settings) -> None:
    """Warn when nothing can bind the gateway's SQLite volume or sandbox workspaces."""
    names = kube(settings, "get", "storageclass", "-o", "name", check=False, capture=True)
    if not names.strip():
        warn(
            "the cluster has no StorageClass: the gateway's SQLite volume and the sandbox "
            "workspace volumes will stay Pending; install a default StorageClass"
        )
        return
    table = kube(settings, "get", "storageclass", check=False, capture=True)
    if "(default)" not in table:
        warn(
            "no StorageClass is marked default: set server.dataStorageClass and "
            "server.workspaceStorageClass, or make one StorageClass the default"
        )


def _reported_version(body: str) -> str | None:
    """A version from a JSON health body, or None when it carries nothing readable."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    found: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(value, str) and "version" in key.lower():
                    found.append(value)
                else:
                    walk(value)

    walk(data)
    return found[0] if found else None


def _set_socket_timeout(response: http.client.HTTPResponse, timeout: float) -> None:
    """Shrink the timeout of the socket under an open response to what is left.

    A socket timeout bounds one read at a time, never the response as a whole,
    so the read loop shrinks it to the remaining budget before every read. The
    socket sits behind CPython's buffered reader; where it cannot be reached,
    each read keeps the timeout the request started with, and the deadline
    check between reads still stops the loop.
    """
    try:
        response.fp.raw._sock.settimeout(timeout)  # CPython internals, best effort
    except (AttributeError, OSError):
        pass


def _read_body(response: http.client.HTTPResponse, deadline: float) -> bytes:
    """Read the body in small chunks, never past `deadline`.

    `read1` performs at most one buffered raw read per call, so setting the
    socket timeout to the remaining budget before each read bounds the whole
    body read, not just each socket operation: a gateway that dribbles the
    response cannot stretch the probe past the deadline the way an unbounded
    `read()` could.
    """
    chunks: list[bytes] = []
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("the gateway did not finish its response before the deadline")
        _set_socket_timeout(response, remaining)
        chunk = response.read1(8192)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _get(url: str, deadline: float) -> tuple[int, str] | None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        # Never more time than is left before the deadline; the per-attempt cap
        # applies only when the budget allows it.
        with urllib.request.urlopen(url, timeout=min(HTTP_TIMEOUT, remaining)) as response:
            body = _read_body(response, deadline)
        return response.status, body.decode("utf-8", "replace")
    except (urllib.error.URLError, OSError):
        # Connection refused while the port-forward is not up yet, a read that
        # did not finish before the deadline, and a gateway answering without a
        # 200: all are "not ready", not a crash.
        return None


def poll_gateway_health(base: str, seconds: int) -> dict[str, str]:
    """Poll /healthz and /readyz until both answer 200, or give up loudly."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        healthz = _get(f"{base}/healthz", deadline)
        if time.monotonic() >= deadline:
            # No /readyz probe begins after the deadline has passed.
            break
        readyz = _get(f"{base}/readyz", deadline)
        if healthz and readyz and healthz[0] == 200 and readyz[0] == 200:
            return {"healthz": healthz[1], "readyz": readyz[1]}
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(2, remaining))
    raise HarnessError(
        f"the OpenShell gateway at {base} did not answer /healthz and /readyz with 200 "
        "within the timeout; check the gateway pod logs"
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _health_port(settings: Settings) -> int:
    printed = kube(
        settings,
        "-n",
        settings.openshell_namespace,
        "get",
        f"statefulset/{settings.openshell_release}",
        "-o",
        "jsonpath={.spec.template.spec.containers[0].ports[?(@.name=='health')].containerPort}",
        check=False,
        capture=True,
    )
    try:
        return int(printed.strip())
    except ValueError:
        return GATEWAY_HEALTH_PORT


def check_reported_version(bodies: dict[str, str], expected: str) -> str:
    """The version the gateway reports, or a refusal naming what it did report.

    Any endpoint reporting a version other than the one the chart pins is an
    error, not a warning: installing v0.1.12 and getting something else is exactly
    the drift the pin exists to catch.
    """
    for name in ("readyz", "healthz"):
        body = bodies.get(name, "")
        version = _reported_version(body)
        if version:
            if version.lstrip("vV") == expected.lstrip("vV"):
                return version
            raise HarnessError(
                f"the OpenShell gateway reports version {version}; expected {expected} "
                "(OPENSHELL_CHART_VERSION pins what is installed)"
            )
        if expected in body:
            return expected
    excerpt = (bodies.get("readyz") or bodies.get("healthz") or "").strip()[:200]
    raise HarnessError(
        f"could not find a version in the gateway's /readyz response ({excerpt!r}); "
        "the health endpoints did not report one"
    )


def wait_for_gateway(settings: Settings) -> str:
    """Wait for the gateway, poll its health endpoints and report the version.

    The health listener is not on the Service, so the poll forwards to the
    StatefulSet's health port directly. Gateway Ready does not prove a sandbox
    starts — exercise one sandbox before trusting sandbox results.
    """
    port = _health_port(settings)
    local = _free_port()
    forward = subprocess.Popen(
        _kube_command(
            settings,
            "-n",
            settings.openshell_namespace,
            "port-forward",
            f"statefulset/{settings.openshell_release}",
            f"{local}:{port}",
        ),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        bodies = poll_gateway_health(f"http://127.0.0.1:{local}", timeout_seconds(settings.timeout))
        version = check_reported_version(bodies, settings.openshell_chart_version)
    finally:
        forward.terminate()
        try:
            forward.wait(timeout=5)
        except subprocess.TimeoutExpired:
            forward.kill()
    info(
        f"OpenShell gateway {settings.openshell_release} is ready in namespace "
        f"{settings.openshell_namespace} (version {version})"
    )
    info(
        f"  port-forward it with: {settings.kubectl} --context {settings.kube_context} "
        f"-n {settings.openshell_namespace} port-forward statefulset/{settings.openshell_release} {port}:{port}"
    )
    if truthy(settings.openshell_allow_unauthenticated):
        info("  it accepts unauthenticated clients (OPENSHELL_ALLOW_UNAUTHENTICATED=true);")
        info("  set that to false to exercise the gateway's authentication")
    return version


def _helm_argv(settings: Settings, helm: str, *args: object) -> list[str]:
    """The helm command for this run's cluster: Helm does not read the harness's KUBE_CONTEXT."""
    return [helm, "--kube-context", settings.kube_context, *[str(argument) for argument in args]]


def _helm_command(settings: Settings, dry_run: bool, helm: str, *args: object) -> None:
    command = _helm_argv(settings, helm, *args)
    if dry_run:
        print(_command_text(command))
        return
    run(command)


def install_openshell(settings: Settings, *, dry_run: bool = False) -> None:
    """Install the Agent Sandbox controller and the pinned OpenShell gateway chart.

    Idempotent: re-running performs the upgrade and re-verifies. On a dry run every
    command is printed and nothing is touched — no cluster, no Helm.
    """
    if dry_run:
        helm = "helm"
        info("dry run: printing the commands without a cluster or Helm")
    else:
        helm = require_tool("helm", "install helm 3 with OCI registry support to install the OpenShell gateway")
        require_tool(settings.kubectl, "install kubectl, or set KUBECTL to its path")
        require_server_version(settings)
        require_default_storage_class(settings)
        warn_on_policy_cni(settings)

    info(f"installing the Agent Sandbox controller and CRDs from {settings.agent_sandbox_manifest}")
    _kube(settings, dry_run, "apply", "-f", settings.agent_sandbox_manifest)
    _kube(
        settings,
        dry_run,
        "-n",
        AGENT_SANDBOX_NAMESPACE,
        "rollout",
        "status",
        f"deployment/{AGENT_SANDBOX_DEPLOYMENT}",
        f"--timeout={settings.timeout}",
    )

    info(f"creating namespace {settings.openshell_namespace}")
    if dry_run:
        print(
            _command_text(
                _kube_command(
                    settings, "create", "namespace", settings.openshell_namespace, "--dry-run=client", "-o", "yaml"
                )
            )
        )
        print(_command_text(_kube_command(settings, "apply", "-f", "-")) + "  # the rendered namespace")
    else:
        manifest = kube(
            settings,
            "create",
            "namespace",
            settings.openshell_namespace,
            "--dry-run=client",
            "-o",
            "yaml",
            capture=True,
        )
        kube(settings, "apply", "-f", "-", input_text=manifest)

    # workspaceMode=shared with one sandbox namespace is the model the sandbox work
    # targets; the gateway StatefulSet keeps its SQLite database on a PVC, and each
    # sandbox gets a workspace PVC, both on the default StorageClass.
    command: list[object] = [
        "upgrade",
        "--install",
        settings.openshell_release,
        settings.openshell_chart,
        "--version",
        settings.openshell_chart_version,
        "--namespace",
        settings.openshell_namespace,
        "--wait",
        "--timeout",
        settings.timeout,
        "--set",
        "server.drivers.kubernetes.workspaceMode=shared",
        "--set",
        f"server.sandboxNamespace={settings.openshell_namespace}",
        "--set",
        "workload.kind=statefulset",
        "--set",
        f"fullnameOverride={settings.openshell_release}",
    ]
    if truthy(settings.openshell_allow_unauthenticated):
        # A local Kind cluster has no OIDC provider or user directory, so the
        # gateway would otherwise reject every client. Turn this off to exercise
        # the gateway's authentication.
        command += ["--set", "server.auth.allowUnauthenticatedUsers=true"]

    info(
        f"installing the OpenShell gateway ({settings.openshell_chart}:{settings.openshell_chart_version}) "
        f"in namespace {settings.openshell_namespace}"
    )
    _helm_command(settings, dry_run, helm, *command)

    _kube(
        settings,
        dry_run,
        "-n",
        settings.openshell_namespace,
        "rollout",
        "status",
        f"statefulset/{settings.openshell_release}",
        f"--timeout={settings.timeout}",
    )

    if dry_run:
        print(
            _command_text(
                _kube_command(
                    settings,
                    "-n",
                    settings.openshell_namespace,
                    "port-forward",
                    f"statefulset/{settings.openshell_release}",
                    f"<local>:{GATEWAY_HEALTH_PORT}",
                )
            )
            + f"  # poll /healthz and /readyz, expect version {settings.openshell_chart_version}"
        )
        info("dry run: nothing was installed")
        return
    wait_for_gateway(settings)


def openshell_status(settings: Settings) -> None:
    """What is running: the Agent Sandbox controller, the gateway and its reported version."""
    namespace = settings.openshell_namespace
    reads = (
        ("-n", AGENT_SANDBOX_NAMESPACE, "get", "deployment,pods", "-l", f"app={AGENT_SANDBOX_DEPLOYMENT}"),
        (
            "-n",
            namespace,
            "get",
            "statefulset,service,pods",
            "-l",
            f"app.kubernetes.io/instance={settings.openshell_release}",
        ),
    )
    for read in reads:
        printed = kube(settings, *read, "--ignore-not-found", check=False)
        if printed:
            print(printed)
    image = kube(
        settings,
        "-n",
        namespace,
        "get",
        f"statefulset/{settings.openshell_release}",
        "-o",
        "jsonpath={.spec.template.spec.containers[*].image}",
        check=False,
        capture=True,
    )
    if image:
        info(f"gateway image: {image}")
    helm = shutil.which("helm")
    if helm is None:
        info("helm is not installed; skipping the chart and app version (install helm 3 with OCI support)")
        return
    listing = run(_helm_argv(settings, helm, "list", "--namespace", namespace), capture=True, check=False)
    if listing.returncode == 0 and listing.stdout.strip():
        print(listing.stdout.strip())


def _release_not_found(result: subprocess.CompletedProcess[str]) -> bool:
    """Whether `helm status` confirmed the release does not exist.

    Helm reports a missing release as `release: not found`; any other failure - an
    unreachable cluster, rejected credentials, a broken context - says nothing about
    whether the release exists.
    """
    combined = f"{result.stdout or ''}\n{result.stderr or ''}"
    return re.search(r"release[^\n]*not found", combined, re.IGNORECASE) is not None


def uninstall_openshell(settings: Settings) -> None:
    """Remove the Helm release only.

    The namespace, its PVCs and the cluster-scoped Agent Sandbox controller and
    CRDs remain; deleting the cluster removes everything.
    """
    helm = require_tool("helm", "install helm 3 with OCI registry support to remove the OpenShell release")
    namespace = settings.openshell_namespace
    status = run(
        _helm_argv(settings, helm, "status", settings.openshell_release, "--namespace", namespace),
        capture=True,
        check=False,
    )
    if status.returncode == 0:
        info(f"uninstalling the OpenShell release {settings.openshell_release} from namespace {namespace}")
        run(
            _helm_argv(
                settings,
                helm,
                "uninstall",
                settings.openshell_release,
                "--namespace",
                namespace,
                "--wait",
                "--timeout",
                settings.timeout,
            )
        )
    elif _release_not_found(status):
        info(f"OpenShell release {settings.openshell_release} is not installed in namespace {namespace}")
    else:
        detail = (status.stderr or status.stdout or "").strip()
        raise HarnessError(
            f"helm status failed for release {settings.openshell_release} in namespace {namespace} "
            f"(exit status {status.returncode})" + (f": {detail}" if detail else "")
        )
    warn(f"namespace {namespace} and its PVCs are left in place; delete the namespace to remove them")
    warn(
        "the Agent Sandbox controller and CRDs are cluster-scoped and left in place; "
        "deleting the cluster removes everything"
    )


__all__ = [
    "AGENT_SANDBOX_DEPLOYMENT",
    "AGENT_SANDBOX_NAMESPACE",
    "GATEWAY_HEALTH_PORT",
    "check_reported_version",
    "install_openshell",
    "openshell_status",
    "poll_gateway_health",
    "require_default_storage_class",
    "require_server_version",
    "truthy",
    "uninstall_openshell",
    "wait_for_gateway",
]
