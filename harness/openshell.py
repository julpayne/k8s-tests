"""The OpenShell gateway, installed optionally on the Kind cluster.

Phase 1 of the sandboxed agent evaluation work (see the "OpenShell gateway (optional)"
section of the README, `README.md#openshell-gateway-optional`, and the RHAI-151961
epic). Kind's default kindnet ignores NetworkPolicy. Verify enforcement with a
traffic probe even when Calico is installed. Kind supports local Pod Security
Admission (PSA) checks using namespace labels and Pod Security Standards. It
does not provide OpenShift Security Context Constraints (SCC) or reproduce the
target cluster's admission policy, SELinux/MCS, OVN, audit or UID allocation.

`install_openshell` applies the pinned Agent Sandbox manifest, creates the sandbox
namespace, and `helm upgrade --install`s the pinned OpenShell gateway chart
(`oci://quay.io/ai-openshell/charts/openshell` at OPENSHELL_CHART_VERSION) with
`workspaceMode=shared`, the release namespace as the sandbox namespace, and a
StatefulSet workload. Idempotent: re-running performs the upgrade and re-verifies.
`--dry-run` renders the install commands without a cluster or Helm.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import selectors
import shlex
import shutil
import socket
import subprocess
import time
import urllib.parse
from collections.abc import Sequence

from harness.cluster import duration_arg, kube, require_kind_context, timeout_seconds, warn_on_policy_cni
from harness.config import Settings
from harness.shell import HarnessError, info, require_tool, run, warn

AGENT_SANDBOX_NAMESPACE = "agent-sandbox-system"
AGENT_SANDBOX_DEPLOYMENT = "agent-sandbox-controller"
# The chart's default `service.healthPort`; the health listener is not on the
# Service, so the readiness poll forwards to the StatefulSet's health port.
GATEWAY_HEALTH_PORT = 8081
HTTP_TIMEOUT = 5
# How long one gateway probe may take, independent of the poll's overall budget:
# a response slower than HTTP_TIMEOUT still succeeds when it finishes within the
# attempt, while a stalled one is cut loose with budget left for the poll to try again.
ATTEMPT_TIMEOUT = 20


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


_VERSION_TOKEN = r"[vV]?\d+\.\d+\.\d+(?:[-+][\w.+-]+)?"
_VERSION_TOKEN_RE = re.compile(rf"(?<![\w.+-]){_VERSION_TOKEN}(?![\w.+-])")
_FULL_VERSION_TOKEN_RE = re.compile(_VERSION_TOKEN)


def _normalized_key(key: str) -> str:
    """A JSON key reduced to its letters and digits, so `version`, `Version` and ` version ` all read as one."""
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _reported_versions(body: str) -> list[str]:
    """Read the gateway's own version fields, or complete version tokens in plain text.

    A structured body reports the gateway's version under a `version` key — any nesting
    depth, any case — whose value is a complete version token. Fields that merely
    contain "version" in their name belong to something else: `goVersion` and
    `sdkVersion` to the toolchain, `kubernetesVersion` and a `serverVersion`/`gitVersion`
    block to the API server, `apiVersion` to the API machinery. They are never read as
    the gateway's version, and a value that is not a complete version token is not one
    either. Plain text has no keys, so every complete version token in it is reported.
    """
    try:
        data = json.loads(body)
    except ValueError:
        return _VERSION_TOKEN_RE.findall(body)
    found: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for key, value in node.items():
                if (
                    isinstance(value, str)
                    and _normalized_key(key) == "version"
                    and _FULL_VERSION_TOKEN_RE.fullmatch(value)
                ):
                    found.append(value)
                else:
                    walk(value)

    walk(data)
    return found


def _remaining(deadline: float) -> float:
    """The time left before `deadline`, or a TimeoutError once it has passed."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("the gateway did not finish its response before the deadline")
    return remaining


class _DeadlineResponseReader:
    """The response's file-like `fp`, bounding every read by one absolute deadline.

    http.client parses the status line and the headers through `fp.readline()`
    and reads the body through `fp.read()`/`fp.read1()`. Every operation on this
    file-like object shrinks the socket timeout to the time left before
    `deadline` and raises TimeoutError once it has passed, so a gateway that
    dribbles a byte at a time — fast enough that no socket timeout ever trips —
    still cannot stretch the probe past its deadline, whether the dribble is in
    the headers or in the body. Data already received stays buffered, so lines
    are assembled out of the buffer and only each socket operation is timed.
    """

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline
        self._buffer = bytearray()
        self.closed = False

    def _recv(self, size: int) -> bytes:
        self._sock.settimeout(_remaining(self._deadline))
        return self._sock.recv(size)

    def _take_from_buffer(self, size: int) -> bytes:
        chunk = bytes(self._buffer[:size])
        del self._buffer[:size]
        return chunk

    def _buffered_line(self, limit: int) -> bytes | None:
        index = self._buffer.find(b"\n")
        if index != -1:
            end = index + 1
        elif 0 <= limit <= len(self._buffer):
            # A line at least `limit` bytes long is cut, never awaited forever.
            end = limit
        else:
            return None
        if limit >= 0:
            end = min(end, limit)
        return self._take_from_buffer(end)

    def readline(self, limit: int = -1) -> bytes:
        while True:
            line = self._buffered_line(limit)
            if line is not None:
                return line
            chunk = self._recv(4096)
            if not chunk:
                return self._take_from_buffer(len(self._buffer)) if self._buffer else b""
            self._buffer += chunk

    def read(self, size: int | None = -1) -> bytes:
        if size is None or size < 0:
            out = bytearray()
            while True:
                if self._buffer:
                    out += self._take_from_buffer(len(self._buffer))
                    continue
                chunk = self.read1(65536)
                if not chunk:
                    return bytes(out)
                out += chunk
        out = bytearray()
        while len(out) < size:
            if self._buffer:
                out += self._take_from_buffer(size - len(out))
                continue
            chunk = self._recv(size - len(out))
            if not chunk:
                break
            out += chunk
        return bytes(out)

    def read1(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = 65536
        if self._buffer:
            return self._take_from_buffer(size)
        return self._recv(size)

    def readinto(self, b: bytearray | memoryview) -> int:
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)

    def peek(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = len(self._buffer)
        return bytes(self._buffer[:size])

    def close(self) -> None:
        # The socket's lifetime is the connection's; the probe closes it in its finally block.
        self.closed = True


def _read_body(response: http.client.HTTPResponse, deadline: float) -> bytes:
    """Read the body in small chunks, never past `deadline`.

    `read1` performs at most one buffered read per call, and every read under
    it goes through the deadline-enforcing reader, so a gateway that dribbles
    the response cannot stretch the probe past the deadline the way an
    unbounded `read()` could. A fixed-length body (one with a Content-Length)
    that ends before the declared length is rejected with IncompleteRead;
    chunked and close-delimited responses carry no declared length and end
    where the gateway ends them.
    """
    expected = response.length  # None for chunked and close-delimited responses
    chunks: list[bytes] = []
    received = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("the gateway did not finish its response before the deadline")
        chunk = response.read1(8192)
        if not chunk:
            if expected is not None and received < expected:
                raise http.client.IncompleteRead(b"".join(chunks), expected - received)
            return b"".join(chunks)
        chunks.append(chunk)
        received += len(chunk)


def _get(url: str, deadline: float) -> tuple[int, str] | None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    except ValueError:
        warn(f"cannot probe {url!r}: the URL is not valid")
        return None
    connection_class = {"http": http.client.HTTPConnection, "https": http.client.HTTPSConnection}.get(parsed.scheme)
    if connection_class is None or not parsed.hostname:
        warn(f"cannot probe {url!r}: only http and https URLs with a host are supported")
        return None
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    # One absolute deadline for the whole attempt, from the connect to the
    # last body byte, bounded both by the poll budget and by ATTEMPT_TIMEOUT,
    # so a stalled response cannot consume the entire poll deadline and leaves
    # budget for another attempt. urllib's urlopen could not honour it: the
    # status line and the headers are read inside that one call, with no
    # chance to shrink the socket timeout per operation or to raise when the
    # budget is gone.
    attempt_deadline = min(deadline, time.monotonic() + ATTEMPT_TIMEOUT)
    connection = None
    try:
        budget = attempt_deadline - time.monotonic()
        if budget <= 0:
            # The budget expired between the entry check and here: not a crash.
            return None
        connection = connection_class(parsed.hostname, port, timeout=min(HTTP_TIMEOUT, budget))
        connection.connect()
        _remaining(attempt_deadline)  # the connect itself must not have eaten the attempt budget
        connection.request("GET", target)
        sock = connection.sock
        assert sock is not None  # connect() succeeded, so the request has a socket
        response = http.client.HTTPResponse(sock, method="GET")
        # Drop the makefile reader built in __init__; ours bounds every read by the deadline.
        response.fp.close()
        response.fp = _DeadlineResponseReader(sock, attempt_deadline)  # type: ignore[assignment]
        response.begin()  # the status line and the headers are read under the same deadline
        body = _read_body(response, attempt_deadline).decode("utf-8", "replace")
        _remaining(attempt_deadline)
        return response.status, body
    except (http.client.HTTPException, OSError):
        # Connection refused while the port-forward is not up yet, a read that
        # did not finish before the deadline, and a gateway answering without a
        # readable response: all are "not ready", not a crash.
        return None
    finally:
        if connection is not None:
            connection.close()


def poll_gateway_health(base: str, seconds: float) -> dict[str, str]:
    """Poll /healthz and /readyz until both answer 200, or give up loudly."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        healthz = _get(f"{base}/healthz", deadline)
        if time.monotonic() >= deadline:
            # No /readyz probe begins after the deadline has passed.
            break
        readyz = _get(f"{base}/readyz", deadline)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if healthz and readyz and healthz[0] == 200 and readyz[0] == 200:
            return {"healthz": healthz[1], "readyz": readyz[1]}
        time.sleep(min(2, remaining))
    raise HarnessError(
        f"the OpenShell gateway at {base} did not answer /healthz and /readyz with 200 "
        "within the timeout; check the gateway pod logs"
    )


def _bound_port(forward: subprocess.Popen[bytes], port: int, deadline: float) -> int:
    """Wait for this kubectl to announce its loopback listener without blocking on a partial line."""
    assert forward.stdout is not None
    data = b""
    with selectors.DefaultSelector() as selector:
        selector.register(forward.stdout, selectors.EVENT_READ)
        while (remaining := deadline - time.monotonic()) > 0:
            if not selector.select(min(remaining, 60)):
                continue
            chunk = forward.stdout.read1(4096)
            if not chunk:
                raise HarnessError("kubectl port-forward exited before reporting a bound address")
            data += chunk
            while b"\n" in data:
                line, _, data = data.partition(b"\n")
                match = re.fullmatch(rb"Forwarding from 127[.]0[.]0[.]1:([0-9]{1,5}) -> %d" % port, line.strip())
                if match and 0 < (local := int(match[1])) <= 65535:
                    if forward.poll() is not None:
                        raise HarnessError("kubectl port-forward exited before the gateway check")
                    return local
    raise HarnessError("kubectl port-forward did not report a bound address within the timeout")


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
    the drift the pin exists to catch. Build metadata (`+…`) does not change what
    release a build is, so it is ignored when comparing; a prerelease is not.
    """

    def comparable(version: str) -> str:
        return version.split("+", 1)[0]

    pin = re.sub(r"^[vV]", "", expected)
    expected_versions = {comparable(pin), f"v{comparable(pin)}", f"V{comparable(pin)}"}
    reported = None
    for name in ("readyz", "healthz"):
        for version in _reported_versions(bodies.get(name, "")):
            if comparable(version) not in expected_versions:
                raise HarnessError(
                    f"the OpenShell gateway reports version {version} on /{name}, expected {expected} "
                    "(OPENSHELL_CHART_VERSION pins what is installed)"
                )
            reported = reported or version
    if reported:
        return reported
    excerpt = (bodies.get("readyz") or bodies.get("healthz") or "").strip()[:200]
    raise HarnessError(
        f"could not find a version in the gateway's /readyz response ({excerpt!r}); "
        "the health endpoints did not report one"
    )


def _forward_command(settings: Settings, port: int) -> list[str]:
    return _kube_command(
        settings,
        "-n",
        settings.openshell_namespace,
        "port-forward",
        f"statefulset/{settings.openshell_release}",
        f":{port}",
        "--address=127.0.0.1",
    )


def wait_for_gateway(settings: Settings) -> str:
    """Wait for the gateway, poll its health endpoints and report the version.

    The health listener is not on the Service, so the poll forwards to the
    StatefulSet's health port directly. Gateway Ready does not prove a sandbox
    starts — exercise one sandbox before trusting sandbox results.
    """
    port = _health_port(settings)
    deadline = time.monotonic() + timeout_seconds(settings.timeout)
    with subprocess.Popen(_forward_command(settings, port), stdout=subprocess.PIPE) as forward:
        try:
            local = _bound_port(forward, port, deadline)
            bodies = poll_gateway_health(f"http://127.0.0.1:{local}", deadline - time.monotonic())
            if forward.poll() is not None:
                raise HarnessError("kubectl port-forward exited during the gateway check")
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
        f"  port-forward the gateway API with: {settings.kubectl} --context {settings.kube_context} "
        f"-n {settings.openshell_namespace} port-forward service/{settings.openshell_release} 8080:grpc"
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

    Re-running performs the upgrade and re-verifies. A dry run prints the install
    commands without contacting a cluster or running Helm.
    """
    # Refuse an invalid TIMEOUT before anything is printed or applied, and reuse the
    # validated duration for every wait this install issues.
    timeout = duration_arg(settings.timeout)
    if dry_run:
        helm = "helm"
        info("dry run: printing the commands without a cluster or Helm")
    else:
        helm = require_tool("helm", "install helm with OCI and get metadata support to install the OpenShell gateway")
        require_tool(settings.kubectl, "install kubectl, or set KUBECTL to its path")
        _require_openshell_target(settings, helm)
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
        f"--timeout={timeout}",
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
        timeout,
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
        f"--timeout={timeout}",
    )

    if dry_run:
        print(
            _command_text(_forward_command(settings, GATEWAY_HEALTH_PORT))
            + f"  # poll /healthz and /readyz, expect version {settings.openshell_chart_version}"
        )
        info("dry run: nothing was installed")
        return
    wait_for_gateway(settings)


def openshell_status(settings: Settings) -> None:
    """Show controller and gateway resources, the gateway image and available Helm metadata."""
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
        printed = kube(settings, *read, "--ignore-not-found", capture=True)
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
        "--ignore-not-found",
        capture=True,
    )
    if image:
        info(f"gateway image: {image}")
    helm = shutil.which("helm")
    if helm is None:
        info("helm is not installed; skipping the chart and app version (install helm 3 with OCI support)")
        return
    listing = run(_helm_argv(settings, helm, "list", "--namespace", namespace), capture=True)
    if listing.stdout.strip():
        print(listing.stdout.strip())


def _require_openshell_target(settings: Settings, helm: str) -> bool:
    """Verify the Kind target and return whether the OpenShell release exists."""
    require_kind_context(settings)
    # Helm can override the server even with an explicit --kube-context.
    if os.environ.get("HELM_KUBEAPISERVER"):
        raise HarnessError("unset HELM_KUBEAPISERVER to use the verified Kind context")
    # The verified context is passed as an explicit --kube-context on every Helm call,
    # but refuse an inherited HELM_KUBECONTEXT that names any other context rather than
    # trust flag precedence to keep this release operation on the Kind cluster. A value
    # naming the verified context itself is the same target the harness verified.
    context_override = os.environ.get("HELM_KUBECONTEXT")
    if context_override and context_override != settings.kube_context:
        raise HarnessError(
            f"HELM_KUBECONTEXT is set to {context_override}; unset it or set it to "
            f"{settings.kube_context} to use the verified Kind context"
        )
    release = settings.openshell_release
    namespace = settings.openshell_namespace
    result = run(
        _helm_argv(settings, helm, "get", "metadata", release, "--namespace", namespace, "-o", "json"),
        capture=True,
        check=False,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        if re.search(r"\brelease: not found\s*$", detail, re.IGNORECASE):
            return False
        raise HarnessError(f"helm get metadata failed for release {release} in namespace {namespace}: {detail}")
    try:
        metadata = json.loads(result.stdout)
    except ValueError:
        metadata = None
    expected = {"name": release, "namespace": namespace, "chart": "openshell"}
    if not isinstance(metadata, dict) or any(metadata.get(key) != value for key, value in expected.items()):
        raise HarnessError(f"cannot verify release {release} in namespace {namespace} belongs to the OpenShell chart")
    return True


def uninstall_openshell(settings: Settings) -> None:
    """Remove the Helm release only.

    The namespace, its PVCs and the cluster-scoped Agent Sandbox controller and
    CRDs remain; deleting the cluster removes everything.
    """
    helm = require_tool("helm", "install helm with get metadata support to remove the OpenShell release")
    namespace = settings.openshell_namespace
    timeout = duration_arg(settings.timeout)
    if _require_openshell_target(settings, helm):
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
                timeout,
            )
        )
    else:
        info(f"OpenShell release {settings.openshell_release} is not installed in namespace {namespace}")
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
