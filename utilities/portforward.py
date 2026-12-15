"""`kubectl port-forward` as a context manager, for the API checks.

The harness has no Ingress and no OpenShift Route, so the checks that need to
speak HTTP to a Service forward a local port to it instead.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator

import pytest

LOGGER = logging.getLogger(__name__)

PORT_FORWARD_TIMEOUT = 30.0

# Local ports this session has reserved for forwards. A run can hold several
# forwarded Services at once - a test may create its own workload in its own
# namespace - and two forwards cannot share a local port.
_ALLOCATED_PORTS: set[int] = set()
_PORT_SEARCH_LIMIT = 200


def kubectl_binary() -> str:
    """The kubectl to shell out to, skipped when it is not installed."""
    kubectl = os.environ.get("KUBECTL") or "kubectl"
    if shutil.which(kubectl) is None:
        pytest.skip(f"{kubectl} is not installed, so the Service cannot be reached")
    return kubectl


def _port_is_free(port: int) -> bool:
    """Whether nothing is bound to the port on the loopback interface."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def allocate_local_ports(*bases: int) -> tuple[int, ...]:
    """Reserve free local ports for the forwards, starting at the requested bases.

    The first caller gets the ports the environment names, so a run with one
    forwarded Service keeps the documented pair; a second Service - a check that
    created its own workload - gets the next free pair. A port already reserved for
    this session, or bound by something else on the host, is skipped.
    """
    for offset in range(_PORT_SEARCH_LIMIT):
        candidate = tuple(base + offset for base in bases)
        if any(port in _ALLOCATED_PORTS for port in candidate):
            continue
        if not all(_port_is_free(port) for port in candidate):
            continue
        _ALLOCATED_PORTS.update(candidate)
        LOGGER.info("reserved local ports %s for port-forwards", candidate)
        return candidate
    pytest.fail(
        f"no free local ports near {bases} after {_PORT_SEARCH_LIMIT} attempts; "
        "set TRUSTYAI_SERVICE_API_PORT and TRUSTYAI_SERVICE_HEALTH_PORT to other bases",
        pytrace=False,
    )


def release_local_ports(*ports: int) -> None:
    """Give a reservation back, so a later Service can reuse the ports."""
    _ALLOCATED_PORTS.difference_update(ports)


def _wait_for_local_port(port: int, process: subprocess.Popen[str], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            output = process.stdout.read() if process.stdout else ""
            pytest.fail(f"port-forward exited before serving port {port}:\n{output}", pytrace=False)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            time.sleep(0.2)
    pytest.fail(f"port-forward did not serve port {port} within {timeout}s", pytrace=False)


@contextlib.contextmanager
def port_forward(
    context: str,
    namespace: str,
    target: str,
    local_port: int,
    remote_port: int,
    scheme: str = "http",
    reconnect: bool = False,
) -> Iterator[str]:
    """Forward `local_port` to `target` and yield the local base URL.

    With `reconnect`, a forward whose process exits is restarted against the same
    target until the context closes. `kubectl port-forward` picks one Pod and stops
    when that Pod is replaced, so a session-scoped forward across a rollout - the
    EvalHub instance's Pod is rolled by any section that patches its spec - would
    otherwise die with it and leave every later module sharing it with a dead port.
    The restart windows are short but real: a request sent while nothing serves the
    port fails, which a rollout boundary between modules never races.
    """
    command = [
        kubectl_binary(),
        "--context",
        context,
        "--namespace",
        namespace,
        "port-forward",
        target,
        f"{local_port}:{remote_port}",
    ]
    LOGGER.info("forwarding 127.0.0.1:%d to %s/%s:%d over %s", local_port, namespace, target, remote_port, scheme)
    stop = threading.Event()
    current: dict[str, subprocess.Popen[str]] = {}

    def launch() -> subprocess.Popen[str]:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        current["process"] = process
        return process

    process = launch()
    _wait_for_local_port(local_port, process, PORT_FORWARD_TIMEOUT)

    def supervise() -> None:
        """Restart the forward when its process exits, until the context closes."""
        while not stop.is_set():
            running = current["process"]
            if running.poll() is None:
                stop.wait(0.5)
                continue
            LOGGER.info("port-forward to %s/%s exited; restarting", namespace, target)
            time.sleep(1.0)
            if stop.is_set():
                return
            # A tolerant wait, unlike the one above: the Service may have no ready Pod
            # to forward to until a rollout finishes, and a failure here has no pytest
            # thread to raise in, so it retries until the process exits or the context
            # closes, and the outer loop relaunches it.
            replacement = launch()
            while replacement.poll() is None and not stop.is_set():
                try:
                    with socket.create_connection(("127.0.0.1", local_port), timeout=1):
                        break
                except OSError:
                    time.sleep(0.5)

    if reconnect:
        supervisor = threading.Thread(target=supervise, daemon=True, name=f"port-forward-{local_port}")
        supervisor.start()
    else:
        supervisor = None
    try:
        yield f"{scheme}://127.0.0.1:{local_port}"
    finally:
        stop.set()
        if supervisor is not None:
            # The supervisor may be mid-relaunch, and cleaning up a process it is
            # about to replace would leak the replacement. Joining without a
            # timeout guarantees cleanup cannot select the old process while a
            # replacement can still be launched: every wait the supervisor takes
            # is bounded (~1.5s) and re-checks `stop`, so it exits within a couple
            # of seconds of `stop` being set; a bounded join that timed out would
            # reintroduce exactly the leak it is here to prevent.
            supervisor.join()
        process = current["process"]
        process.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=10)
        if process.poll() is None:
            process.kill()
