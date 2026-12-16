"""The OpenShell gateway path: settings, dry-run rendering, the CNI warning, CLI wiring."""

from __future__ import annotations

import http.client
import http.server
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
import yaml
from click.testing import CliRunner

from harness import cli, cluster, deploy, openshell, resources
from harness.cluster import CALICO_MANIFEST
from harness.config import DEFAULT_AGENT_SANDBOX_MANIFEST, SETTINGS, Settings
from harness.shell import HarnessError


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def invoke(runner: CliRunner, *arguments: str, env: dict[str, str] | None = None):
    return runner.invoke(cli.cli, [str(argument) for argument in arguments], obj=None, catch_exceptions=False, env=env)


def test_defaults():
    settings = Settings()
    assert settings.openshell is False
    assert settings.openshell_namespace == "openshell"
    assert settings.openshell_release == "openshell"
    assert settings.openshell_chart == "oci://quay.io/ai-openshell/charts/openshell"
    assert settings.openshell_chart_version == "0.1.12"
    assert settings.openshell_allow_unauthenticated == "true"
    assert settings.cni == "kindnet"
    assert "v1.0.14" in settings.agent_sandbox_manifest
    assert "latest/download" not in settings.agent_sandbox_manifest


def test_the_openshell_settings_are_a_flag_and_variables_like_the_rest():
    openshell_settings = [
        setting for setting in SETTINGS if setting.envvar.startswith(("OPENSHELL", "AGENT_SANDBOX", "CNI"))
    ]
    assert len(openshell_settings) == 8
    for setting in openshell_settings:
        assert setting.option.startswith("--")
        assert setting.envvar


def test_cni_is_a_choice_between_kindnet_and_calico():
    choice = next(setting for setting in SETTINGS if setting.envvar == "CNI")
    assert choice.choices == ("kindnet", "calico")


def test_the_calico_manifest_is_pinned():
    assert CALICO_MANIFEST.startswith("https://")
    assert "v3.29" in CALICO_MANIFEST
    assert "latest" not in CALICO_MANIFEST


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("true", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        ("TRUE", True),
        ("false", False),
        ("0", False),
        ("", False),
    ],
)
def test_truthy(value, expected):
    assert openshell.truthy(value) is expected


def test_a_dry_run_prints_every_command_and_touches_nothing(monkeypatch, capsys):
    def explode(*args, **kwargs):
        raise AssertionError("a dry run must not run anything")

    monkeypatch.setattr(openshell, "run", explode)
    monkeypatch.setattr(openshell, "require_tool", explode)
    monkeypatch.setattr(openshell, "kube", explode)
    monkeypatch.setattr(openshell.subprocess, "Popen", explode)

    openshell.install_openshell(Settings(), dry_run=True)
    out = capsys.readouterr().out

    assert f"apply -f {DEFAULT_AGENT_SANDBOX_MANIFEST}" in out
    assert "rollout status deployment/agent-sandbox-controller --timeout=300s" in out
    assert "create namespace openshell --dry-run=client -o yaml" in out
    assert "apply -f -" in out
    assert (
        "helm --kube-context kind-trustyai upgrade --install openshell oci://quay.io/ai-openshell/charts/openshell "
        "--version 0.1.12 --namespace openshell --wait --timeout 300s" in out
    )
    assert "server.drivers.kubernetes.workspaceMode=shared" in out
    assert "server.sandboxNamespace=openshell" in out
    assert "workload.kind=statefulset" in out
    assert "fullnameOverride=openshell" in out
    assert "server.auth.allowUnauthenticatedUsers=true" in out
    assert "rollout status statefulset/openshell --timeout=300s" in out
    assert "port-forward statefulset/openshell" in out
    assert "nothing was installed" in out


def test_the_install_refuses_an_invalid_timeout_before_printing_anything(monkeypatch, capsys):
    def explode(*args, **kwargs):
        raise AssertionError("nothing may be printed or applied")

    monkeypatch.setattr(openshell, "require_tool", explode)
    monkeypatch.setattr(openshell, "kube", explode)
    monkeypatch.setattr(openshell, "run", explode)
    with pytest.raises(HarnessError, match="TIMEOUT"):
        openshell.install_openshell(Settings(timeout="1m 30s"), dry_run=True)
    assert capsys.readouterr().out == ""


def test_a_dry_run_omits_the_auth_flag_when_authentication_is_wanted(monkeypatch, capsys):
    monkeypatch.setattr(openshell, "run", lambda *args, **kwargs: None)
    openshell.install_openshell(Settings(openshell_allow_unauthenticated="false"), dry_run=True)
    assert "allowUnauthenticatedUsers" not in capsys.readouterr().out


def test_a_dry_run_renders_the_pin_the_caller_chose(capsys):
    openshell.install_openshell(Settings(openshell_chart_version="0.1.13", openshell_release="gateway"), dry_run=True)
    out = capsys.readouterr().out
    assert "--version 0.1.13" in out
    assert "fullnameOverride=gateway" in out


def test_helm_missing_stops_the_install_before_any_command(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(HarnessError, match="helm is not installed"):
        openshell.install_openshell(Settings())


def test_the_cli_reports_a_missing_helm_without_a_traceback(runner, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    result = invoke(runner, "openshell")
    assert result.exit_code == 1
    assert "helm is not installed" in result.output


def test_a_reported_version_matching_the_pin_is_accepted():
    assert openshell.check_reported_version({"readyz": '{"status": "ok", "version": "v0.1.12"}'}, "0.1.12") == "v0.1.12"
    assert openshell.check_reported_version({"readyz": '{"version": "0.1.12"}'}, "v0.1.12") == "0.1.12"


def test_a_reported_version_that_is_not_the_pin_is_refused():
    with pytest.raises(HarnessError, match="reports version 0.1.13"):
        openshell.check_reported_version({"readyz": '{"version": "0.1.13"}'}, "0.1.12")


def test_a_version_nested_in_the_json_is_found():
    body = '{"status": {"gateway": {"version": "0.1.12"}}}'
    assert openshell.check_reported_version({"readyz": body}, "0.1.12") == "0.1.12"


def test_a_plain_text_body_mentioning_the_pin_is_accepted():
    assert openshell.check_reported_version({"readyz": "ready, openshell 0.1.12"}, "0.1.12") == "0.1.12"


@pytest.mark.parametrize(
    "bodies",
    [
        {"readyz": '{"version":"0.1.12"}', "healthz": '{"version":"0.1.13"}'},
        {"readyz": "ready, openshell 0.1.120"},
        {"readyz": "ready, openshell 0.1.12-rc1"},
        {"readyz": '{"message":"expected 0.1.12"}'},
    ],
)
def test_version_check_rejects_conflicts_and_partial_matches(bodies):
    with pytest.raises(HarnessError):
        openshell.check_reported_version(bodies, "0.1.12")


def test_an_unreadable_body_is_refused():
    with pytest.raises(HarnessError, match="could not find a version"):
        openshell.check_reported_version({"readyz": "nope"}, "0.1.12")


def test_unrelated_version_named_fields_do_not_fail_a_correct_install():
    body = (
        '{"version": "0.1.12", "goVersion": "go1.22.5", "kubernetesVersion": "v1.29.0", '
        '"sdkVersion": "1.4.0", "apiVersion": "v1", "gitVersion": "v1.29.0", '
        '"helmVersion": "v3.14.0", "release": "0.1.12"}'
    )
    assert openshell.check_reported_version({"readyz": body}, "0.1.12") == "0.1.12"


def test_a_kubernetes_style_server_version_block_is_not_the_gateways_version():
    body = '{"serverVersion": {"gitVersion": "v1.29.0", "platform": "linux/amd64"}, "version": "0.1.12"}'
    assert openshell.check_reported_version({"readyz": body}, "0.1.12") == "0.1.12"


def test_only_unrelated_version_named_fields_reports_nothing():
    body = '{"goVersion": "go1.22.5", "kubernetesVersion": "v1.29.0"}'
    with pytest.raises(HarnessError, match="could not find a version"):
        openshell.check_reported_version({"readyz": body}, "0.1.12")


def test_a_version_key_whose_value_is_not_a_version_token_reports_nothing():
    with pytest.raises(HarnessError, match="could not find a version"):
        openshell.check_reported_version({"readyz": '{"version": "latest"}'}, "0.1.12")


def test_the_version_key_is_matched_regardless_of_case():
    assert openshell.check_reported_version({"readyz": '{"Version": "0.1.12"}'}, "0.1.12") == "0.1.12"


def test_build_metadata_does_not_read_as_drift():
    body = '{"version": "0.1.12+build.5"}'
    assert openshell.check_reported_version({"readyz": body}, "0.1.12") == "0.1.12+build.5"
    assert openshell.check_reported_version({"readyz": body}, "v0.1.12") == "0.1.12+build.5"
    versioned = '{"version": "v0.1.12+deadbeef"}'
    assert openshell.check_reported_version({"readyz": versioned}, "0.1.12") == "v0.1.12+deadbeef"


def test_a_prerelease_with_build_metadata_is_still_refused():
    with pytest.raises(HarnessError, match="reports version 0.1.12-rc1"):
        openshell.check_reported_version({"readyz": '{"version": "0.1.12-rc1+build.5"}'}, "0.1.12")


def _version_result(git_version: str):
    def fake_run(command, **kwargs):
        argv = [str(part) for part in command]
        stdout = f'{{"serverVersion": {{"gitVersion": "{git_version}"}}}}' if git_version else ""
        return subprocess.CompletedProcess(argv, 0 if git_version else 1, stdout, "")

    return fake_run


def test_a_kubernetes_older_than_1_29_is_refused(monkeypatch):
    monkeypatch.setattr(openshell, "run", _version_result("v1.28.1"))
    with pytest.raises(HarnessError, match="1.29"):
        openshell.require_server_version(Settings())


def test_kubernetes_1_29_or_newer_passes(monkeypatch):
    monkeypatch.setattr(openshell, "run", _version_result("v1.29.0"))
    openshell.require_server_version(Settings())


def test_an_unreadable_server_version_is_refused(monkeypatch):
    monkeypatch.setattr(openshell, "run", _version_result(""))
    with pytest.raises(HarnessError, match="cannot read the server version"):
        openshell.require_server_version(Settings())


def test_a_cluster_with_no_storageclass_is_warned(monkeypatch, capsys):
    monkeypatch.setattr(openshell, "kube", lambda settings, *args, **kwargs: "")
    openshell.require_default_storage_class(Settings())
    assert "no StorageClass" in capsys.readouterr().err


def test_a_cluster_with_a_default_storageclass_is_quiet(monkeypatch, capsys):
    def fake_kube(settings, *args, **kwargs):
        if "-o" in args:
            return "storageclass.kubernetes.io/standard"
        return "NAME\nstandard (default)"

    monkeypatch.setattr(openshell, "kube", fake_kube)
    openshell.require_default_storage_class(Settings())
    assert capsys.readouterr().err == ""


def test_a_cluster_with_no_default_storageclass_is_warned(monkeypatch, capsys):
    def fake_kube(settings, *args, **kwargs):
        if "-o" in args:
            return "storageclass.kubernetes.io/standard"
        return "NAME\nstandard"

    monkeypatch.setattr(openshell, "kube", fake_kube)
    openshell.require_default_storage_class(Settings())
    assert "no StorageClass is marked default" in capsys.readouterr().err


def cni_listings(
    pods_result: tuple[int, str, str],
    daemonsets_result: tuple[int, str, str],
):
    """A `kube_result` stand-in answering the pod and DaemonSet listings separately.

    Each listing is given as a `(returncode, stdout, stderr)` triple, because the two
    listings fail independently and the harness has to tell them apart.
    """

    def fake_kube_result(settings, *args, **kwargs):
        returncode, stdout, stderr = daemonsets_result if "daemonsets" in args else pods_result
        return subprocess.CompletedProcess(["kubectl"], returncode, stdout, stderr)

    return fake_kube_result


def pod_list(stdout: str, *, returncode: int = 0, stderr: str = ""):
    """A `kube_result` stand-in for reading the kube-system pod list.

    The DaemonSet listing comes back empty and successful unless a test asks for
    otherwise with `cni_listings`.
    """
    return cni_listings((returncode, stdout, stderr), (0, "", ""))


def pods_json(*specs: tuple[str, str | None]) -> str:
    """A `get pods -o json` payload; each spec is `(pod name, owning DaemonSet or None)`.

    The CNI evidence checks only count a pod whose ownerReferences name an expected
    DaemonSet, so a pod without that owner is exactly what an unrelated workload looks
    like to the harness.
    """
    items = []
    for name, owner in specs:
        metadata: dict[str, object] = {"name": name}
        if owner is not None:
            metadata["ownerReferences"] = [{"kind": "DaemonSet", "name": owner}]
        items.append({"metadata": metadata})
    return json.dumps({"items": items})


def nodes_json(*statuses: str | None) -> str:
    """A `kube get nodes -o json` stand-in: one node per status, `None` for a node with no Ready condition."""
    items = []
    for index, status in enumerate(statuses):
        conditions = [] if status is None else [{"type": "Ready", "status": status}]
        items.append({"metadata": {"name": f"node-{index}"}, "status": {"conditions": conditions}})
    return json.dumps({"items": items})


def test_kindnet_warns_loudly_that_isolation_is_not_real(monkeypatch, capsys):
    listing = pods_json(("kindnet-abcde", "kindnet"), ("coredns-12345", None))
    monkeypatch.setattr(cluster, "kube_result", pod_list(listing))
    cluster.warn_on_policy_cni(Settings())
    err = capsys.readouterr().err
    assert "NetworkPolicy" in err
    assert "kindnet" in err
    assert "CNI=calico" in err


@pytest.mark.parametrize(("pod", "owner"), [("calico-node-abcde", "calico-node"), ("cilium-agent-abcde", "cilium")])
def test_cni_pods_do_not_verify_policy_enforcement(monkeypatch, capsys, pod, owner):
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json((pod, owner))))
    cluster.warn_on_policy_cni(Settings())
    err = capsys.readouterr().err
    assert "enforcement is unverified" in err
    assert "curl probe" in err


@pytest.fixture
def kind_kubeconfig(monkeypatch):
    def fake_run(command, **kwargs):
        assert command == ["kind", "get", "kubeconfig", "--name", "dev"]
        config = "clusters:\n- cluster:\n    server: https://kind:6443\n    certificate-authority-data: Y2E="
        return subprocess.CompletedProcess(command, 0, config, "")

    monkeypatch.setattr(cluster, "run", fake_run)


@pytest.mark.parametrize("identity", ["https://other:6443\nY2E=", "https://kind:6443\nb2xk", ""])
def test_calico_rejects_an_unrelated_context_before_applying(monkeypatch, kind_kubeconfig, identity):
    settings = Settings(kind_cluster="dev", kube_context="old", cni="calico", kind_provider="docker")

    def fake_kube(settings, *args, **kwargs):
        assert args[:2] == ("config", "view")
        return identity

    monkeypatch.setattr(cluster, "kube", fake_kube)
    with pytest.raises(HarnessError, match="old.*dev"):
        cluster.ensure_calico(settings)


@pytest.mark.parametrize("code", [0, 1])
def test_unreadable_kind_config_never_prints_its_contents(monkeypatch, code):
    result = subprocess.CompletedProcess(["kind"], code, "client-key-data: [private", "")
    monkeypatch.setattr(cluster, "run", lambda *args, **kwargs: result)
    with pytest.raises(HarnessError, match="kubeconfig") as error:
        cluster.ensure_calico(Settings(kind_provider="docker"))
    assert "private" not in str(error.value)


def test_calico_accepts_an_alias_for_the_same_kind_cluster(monkeypatch, kind_kubeconfig):
    settings = Settings(kind_cluster="dev", kube_context="alias", cni="calico", kind_provider="docker")
    calls = []

    def fake_kube(settings, *args, **kwargs):
        calls.append(args)
        return "https://kind:6443\nY2E=" if args[:2] == ("config", "view") else ""

    monkeypatch.setattr(cluster, "kube", fake_kube)
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json(("calico-node-abc", "calico-node"))))
    cluster.ensure_calico(settings)
    assert calls[0][:2] == ("config", "view")
    assert ("apply", "-f", CALICO_MANIFEST) in calls


@pytest.fixture
def verified_kind_context(monkeypatch):
    monkeypatch.setattr(cluster, "require_kind_context", lambda settings: None)
    monkeypatch.setattr(openshell, "require_kind_context", lambda settings: None)
    monkeypatch.delenv("HELM_KUBEAPISERVER", raising=False)
    monkeypatch.delenv("HELM_KUBECONTEXT", raising=False)


def test_calico_cannot_be_switched_in_an_existing_kindnet_cluster(monkeypatch, verified_kind_context):
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json(("kindnet-abcde", "kindnet"))))
    with pytest.raises(HarnessError, match="cannot switch CNI"):
        cluster.ensure_calico(Settings(cni="calico"))


def test_calico_and_kindnet_together_are_refused_on_an_existing_cluster(monkeypatch, verified_kind_context):
    listing = pods_json(("kindnet-abcde", "kindnet"), ("calico-node-abcde", "calico-node"))
    monkeypatch.setattr(cluster, "kube_result", pod_list(listing))
    with pytest.raises(HarnessError, match="both"):
        cluster.ensure_calico(Settings(cni="calico"))


def test_a_failed_pod_listing_stops_calico_before_anything_is_applied(monkeypatch, verified_kind_context):
    applied: list[tuple[object, ...]] = []
    monkeypatch.setattr(cluster, "kube", lambda settings, *args, **kwargs: applied.append(args) or "")
    monkeypatch.setattr(cluster, "kube_result", pod_list("", returncode=1, stderr="connection refused"))
    with pytest.raises(HarnessError, match="cannot read the kube-system pods.*connection refused"):
        cluster.ensure_calico(Settings(cni="calico"))
    assert applied == []


def test_a_failed_pod_listing_warns_that_enforcement_is_unknown(monkeypatch, capsys):
    monkeypatch.setattr(cluster, "kube_result", pod_list("", returncode=1, stderr="connection refused"))
    cluster.warn_on_policy_cni(Settings())
    err = capsys.readouterr().err
    assert "cannot verify whether the cluster enforces NetworkPolicy" in err
    assert "connection refused" in err


def test_calico_refuses_an_existing_cluster_with_an_unknown_cni(monkeypatch, verified_kind_context):
    # Flannel runs in kube-flannel, leaving no matching pods or DaemonSets in kube-system.
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json(("coredns-abc", None))))
    calls = []

    def fake_kube(settings, *args, **kwargs):
        calls.append(args)
        return nodes_json("False") if "nodes" in args else ""

    monkeypatch.setattr(cluster, "kube", fake_kube)
    with pytest.raises(HarnessError, match="bootstrap"):
        cluster.ensure_calico(Settings(cni="calico"))
    assert not any("apply" in call for call in calls)


def test_calico_resumes_an_interrupted_bootstrap(monkeypatch, verified_kind_context):
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json()))

    def fake_kube(settings, *args, **kwargs):
        calls.append(args)
        return "pending" if "namespace" in args else nodes_json("False")

    monkeypatch.setattr(cluster, "kube", fake_kube)
    cluster.ensure_calico(Settings(cni="calico"))
    apply = next(call for call in calls if "apply" in call)
    assert CALICO_MANIFEST in apply


def test_calico_still_applies_on_an_existing_calico_cluster(monkeypatch, verified_kind_context):
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json(("calico-node-abcde", "calico-node"))))
    monkeypatch.setattr(cluster, "kube", lambda settings, *args, **kwargs: calls.append(args) or "")
    cluster.ensure_calico(Settings(cni="calico"))
    apply = next(call for call in calls if "apply" in call)
    assert CALICO_MANIFEST in apply


def test_calico_is_refused_on_an_existing_cilium_cluster(monkeypatch, verified_kind_context):
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json(("cilium-agent-abcde", "cilium"))))
    with pytest.raises(HarnessError, match="cannot switch CNI"):
        cluster.ensure_calico(Settings(cni="calico"))


def test_a_kindnet_daemonset_without_pods_still_blocks_the_switch(monkeypatch, verified_kind_context):
    monkeypatch.setattr(cluster, "kube_result", cni_listings((0, pods_json(), ""), (0, "daemonset.apps/kindnet\n", "")))
    with pytest.raises(HarnessError, match="cannot switch CNI"):
        cluster.ensure_calico(Settings(cni="calico"))


def test_a_cilium_daemonset_without_pods_still_blocks_the_switch(monkeypatch, verified_kind_context):
    monkeypatch.setattr(cluster, "kube_result", cni_listings((0, pods_json(), ""), (0, "daemonset.apps/cilium\n", "")))
    with pytest.raises(HarnessError, match="cannot switch CNI"):
        cluster.ensure_calico(Settings(cni="calico"))


def test_kindnet_and_calico_daemonsets_without_pods_are_refused(monkeypatch, verified_kind_context):
    monkeypatch.setattr(
        cluster,
        "kube_result",
        cni_listings((0, pods_json(), ""), (0, "daemonset.apps/kindnet\ndaemonset.apps/calico-node\n", "")),
    )
    with pytest.raises(HarnessError, match="both"):
        cluster.ensure_calico(Settings(cni="calico"))


def test_a_calico_daemonset_without_pods_resumes_the_install(monkeypatch, verified_kind_context):
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        cluster, "kube_result", cni_listings((0, pods_json(), ""), (0, "daemonset.apps/calico-node\n", ""))
    )
    monkeypatch.setattr(cluster, "kube", lambda settings, *args, **kwargs: calls.append(args) or "")
    cluster.ensure_calico(Settings(cni="calico"))
    apply = next(call for call in calls if "apply" in call)
    assert CALICO_MANIFEST in apply


@pytest.mark.parametrize("statuses", [("True",), ("False", "True"), ("Unknown",), ()])
def test_pending_marker_cannot_override_ready_or_unknown_nodes(monkeypatch, verified_kind_context, statuses):
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json(("coredns-abc", None))))

    def fake_kube(settings, *args, **kwargs):
        assert args[0] == "get"
        return "pending" if "namespace" in args else nodes_json(*statuses)

    monkeypatch.setattr(cluster, "kube", fake_kube)
    with pytest.raises(HarnessError, match="NotReady"):
        cluster.ensure_calico(Settings(cni="calico"))


def test_a_node_without_a_ready_condition_blocks_the_resume(monkeypatch, verified_kind_context):
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json(("coredns-abc", None))))

    def fake_kube(settings, *args, **kwargs):
        if "namespace" in args:
            return "pending"
        return nodes_json("False", None)  # only one of the two nodes reports a Ready condition

    monkeypatch.setattr(cluster, "kube", fake_kube)
    with pytest.raises(HarnessError, match="NotReady"):
        cluster.ensure_calico(Settings(cni="calico"))


def test_every_node_explicitly_notready_resumes_the_bootstrap(monkeypatch, verified_kind_context):
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json(("coredns-abc", None))))

    def fake_kube(settings, *args, **kwargs):
        calls.append(args)
        if "namespace" in args:
            return "pending"
        return nodes_json("False", "False")

    monkeypatch.setattr(cluster, "kube", fake_kube)
    cluster.ensure_calico(Settings(cni="calico"))
    apply = next(call for call in calls if "apply" in call)
    assert CALICO_MANIFEST in apply
    node_gets = [call for call in calls if call[:2] == ("get", "nodes")]
    assert len(node_gets) == 1  # the names and the conditions come from one API response


def test_an_unparsable_node_listing_blocks_the_resume(monkeypatch, verified_kind_context):
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json(("coredns-abc", None))))

    def fake_kube(settings, *args, **kwargs):
        return "pending" if "namespace" in args else "not json"

    monkeypatch.setattr(cluster, "kube", fake_kube)
    with pytest.raises(HarnessError, match="NotReady"):
        cluster.ensure_calico(Settings(cni="calico"))


@pytest.mark.parametrize("failure", ["readiness", "apply"])
def test_calico_create_recovers_without_deleting_the_cluster(monkeypatch, verified_kind_context, failure):
    settings = Settings(cni="calico")
    seen = _create_probe(monkeypatch, bootstrap=True)
    calls = []
    monkeypatch.setattr(cluster, "delete", lambda settings: pytest.fail("unexpected cluster deletion"))
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json()))
    monkeypatch.setattr(cluster, "clusters", lambda settings: [settings.kind_cluster] if "config" in seen else [])

    def fake_kube(settings, *args, **kwargs):
        calls.append(args)
        if args[:2] == ("get", "nodes"):
            listing = json.loads(nodes_json("False"))
            listing["items"][0]["metadata"]["labels"] = seen["config"]["nodes"][0]["labels"]
            return json.dumps(listing)
        if args[0] == "apply" and failure == "apply":
            raise HarnessError("interrupted")
        return ""

    monkeypatch.setattr(cluster, "kube", fake_kube)
    if failure == "readiness":
        monkeypatch.setattr(cluster, "wait_for_api", Mock(side_effect=[HarnessError("interrupted"), None]))
    with pytest.raises(HarnessError, match="interrupted"):
        cluster.create(settings)
    assert not any(call[0] == "label" for call in calls)
    if failure == "readiness":
        assert not calls
    failure = None
    calls.clear()
    cluster.create(settings)
    assert ("apply", "-f", CALICO_MANIFEST) in calls
    rollout = next(call for call in calls if "rollout" in call)
    assert "daemonset/calico-node" in rollout
    clear = ("label", "nodes", "-l", f"{cluster.CALICO_BOOTSTRAP}=pending", f"{cluster.CALICO_BOOTSTRAP}-")
    assert calls.index(rollout) < calls.index(clear)


def test_one_marked_node_cannot_authorize_an_unmarked_cluster(monkeypatch, verified_kind_context):
    listing = json.loads(nodes_json("False", "False"))
    listing["items"][0]["metadata"]["labels"] = {cluster.CALICO_BOOTSTRAP: "pending"}
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json()))

    def read_only(settings, *args, **kwargs):
        assert args[0] == "get"
        return json.dumps(listing) if "nodes" in args else ""

    monkeypatch.setattr(cluster, "kube", read_only)
    with pytest.raises(HarnessError, match="second CNI"):
        cluster.ensure_calico(Settings(cni="calico"))


def test_a_failed_daemonset_listing_stops_calico_before_anything_is_applied(monkeypatch, verified_kind_context):
    applied: list[tuple[object, ...]] = []
    monkeypatch.setattr(cluster, "kube", lambda settings, *args, **kwargs: applied.append(args) or "")
    monkeypatch.setattr(cluster, "kube_result", cni_listings((0, pods_json(), ""), (1, "", "connection refused")))
    with pytest.raises(HarnessError, match="cannot read the kube-system daemonsets.*connection refused"):
        cluster.ensure_calico(Settings(cni="calico"))
    assert applied == []


def test_a_failed_daemonset_listing_warns_that_enforcement_is_unknown(monkeypatch, capsys):
    monkeypatch.setattr(cluster, "kube_result", cni_listings((0, pods_json(), ""), (1, "", "connection refused")))
    cluster.warn_on_policy_cni(Settings())
    err = capsys.readouterr().err
    assert "cannot verify whether the cluster enforces NetworkPolicy" in err
    assert "connection refused" in err


def test_a_calico_daemonset_without_pods_does_not_verify_enforcement(monkeypatch, capsys):
    monkeypatch.setattr(
        cluster, "kube_result", cni_listings((0, pods_json(), ""), (0, "daemonset.apps/calico-node\n", ""))
    )
    cluster.warn_on_policy_cni(Settings())
    assert "enforcement is unverified" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("pod", "owner"),
    [("cilium-agent-abcde", "cluster-mesh-cilium"), ("calico-node-abcde", "calico-node-debug")],
)
def test_a_pod_owned_by_a_differently_named_daemonset_is_not_policy_cni_evidence(monkeypatch, capsys, pod, owner):
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json((pod, owner))))
    cluster.warn_on_policy_cni(Settings())
    err = capsys.readouterr().err
    assert "No Calico or Cilium" in err


def test_an_unrelated_pod_named_like_calico_node_is_not_calico_evidence(monkeypatch, capsys):
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json(("calico-node-backup", None))))
    cluster.warn_on_policy_cni(Settings())
    err = capsys.readouterr().err
    assert "No Calico or Cilium" in err


def test_an_unrelated_pod_named_like_kindnet_does_not_block_the_switch(monkeypatch, verified_kind_context):
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json(("kindnet-backup", None))))
    monkeypatch.setattr(cluster, "kube", lambda settings, *args, **kwargs: "")
    # No kindnet evidence means the run reaches the bootstrap check, not the kindnet refusal.
    with pytest.raises(HarnessError, match="bootstrap"):
        cluster.ensure_calico(Settings(cni="calico"))


def test_a_calico_like_daemonset_is_not_calico_evidence(monkeypatch, verified_kind_context):
    monkeypatch.setattr(
        cluster,
        "kube_result",
        cni_listings((0, pods_json(), ""), (0, "daemonset.apps/calico-node-debug\n", "")),
    )
    applied: list[tuple[object, ...]] = []
    monkeypatch.setattr(cluster, "kube", lambda settings, *args, **kwargs: applied.append(args) or "")
    with pytest.raises(HarnessError, match="bootstrap"):
        cluster.ensure_calico(Settings(cni="calico"))
    assert not any("apply" in call for call in applied)


def test_an_unparsable_pod_listing_warns_that_enforcement_is_unknown(monkeypatch, capsys):
    monkeypatch.setattr(cluster, "kube_result", pod_list("not json"))
    cluster.warn_on_policy_cni(Settings())
    err = capsys.readouterr().err
    assert "cannot verify whether the cluster enforces NetworkPolicy" in err
    assert "cannot parse" in err


def test_an_unparsable_pod_listing_stops_calico_before_anything_is_applied(monkeypatch, verified_kind_context):
    applied: list[tuple[object, ...]] = []
    monkeypatch.setattr(cluster, "kube", lambda settings, *args, **kwargs: applied.append(args) or "")
    monkeypatch.setattr(cluster, "kube_result", pod_list("not json"))
    with pytest.raises(HarnessError, match="cannot parse"):
        cluster.ensure_calico(Settings(cni="calico"))
    assert applied == []


@pytest.mark.parametrize("operation", [openshell.install_openshell, openshell.uninstall_openshell])
def test_openshell_rejects_an_unrelated_context_before_mutation(monkeypatch, kind_kubeconfig, operation):
    settings = Settings(kind_cluster="dev", kube_context="old", kind_provider="docker")
    monkeypatch.setattr(openshell, "require_tool", lambda name, hint: name)
    monkeypatch.setattr(cluster, "kube", lambda *args, **kwargs: "https://other:6443\nY2E=")
    monkeypatch.setattr(openshell, "run", Mock(side_effect=AssertionError))
    monkeypatch.setattr(openshell, "kube", Mock(side_effect=AssertionError))
    with pytest.raises(HarnessError, match="old.*dev"):
        operation(settings)


@pytest.mark.parametrize("operation", [openshell.install_openshell, openshell.uninstall_openshell])
def test_helm_cannot_override_the_verified_kind_target(monkeypatch, verified_kind_context, operation):
    monkeypatch.setenv("HELM_KUBEAPISERVER", "https://other:6443")
    monkeypatch.setattr(openshell, "require_tool", lambda name, hint: name)
    monkeypatch.setattr(openshell, "run", Mock(side_effect=AssertionError))
    with pytest.raises(HarnessError, match="HELM_KUBEAPISERVER"):
        operation(Settings())


@pytest.mark.parametrize("operation", [openshell.install_openshell, openshell.uninstall_openshell])
def test_helm_context_naming_another_context_is_refused_before_mutation(monkeypatch, verified_kind_context, operation):
    monkeypatch.setenv("HELM_KUBECONTEXT", "kind-other")
    monkeypatch.setattr(openshell, "require_tool", lambda name, hint: name)
    monkeypatch.setattr(openshell, "run", Mock(side_effect=AssertionError))
    monkeypatch.setattr(openshell, "kube", Mock(side_effect=AssertionError))
    with pytest.raises(HarnessError, match="HELM_KUBECONTEXT"):
        operation(Settings())


@pytest.mark.parametrize("operation", [openshell.install_openshell, openshell.uninstall_openshell])
def test_helm_context_naming_the_verified_context_is_allowed(monkeypatch, verified_kind_context, operation):
    monkeypatch.setenv("HELM_KUBECONTEXT", "kind-trustyai")
    monkeypatch.setattr(openshell, "require_tool", lambda name, hint: name)
    monkeypatch.setattr(
        openshell,
        "run",
        Mock(return_value=subprocess.CompletedProcess(["helm"], 1, "", "Error: release: not found")),
    )
    monkeypatch.setattr(openshell, "require_server_version", Mock())
    monkeypatch.setattr(openshell, "require_default_storage_class", Mock())
    monkeypatch.setattr(openshell, "warn_on_policy_cni", Mock())
    monkeypatch.setattr(openshell, "kube", Mock(return_value=""))
    monkeypatch.setattr(openshell, "wait_for_gateway", Mock())
    operation(Settings())


@pytest.fixture
def helm_commands(monkeypatch, verified_kind_context):
    monkeypatch.setattr(openshell, "require_tool", lambda name, hint: name)
    runner = Mock()
    monkeypatch.setattr(openshell, "run", runner)
    return runner


@pytest.mark.parametrize("existing", [False, True])
def test_install_checks_the_release_and_warns_even_with_calico(helm_commands, monkeypatch, capsys, existing):
    settings = Settings()
    metadata = json.dumps({"name": "openshell", "namespace": "openshell", "chart": "openshell"})
    helm_commands.side_effect = [
        subprocess.CompletedProcess(["helm"], 0, metadata, "")
        if existing
        else subprocess.CompletedProcess(["helm"], 1, "", "Error: release: not found"),
        subprocess.CompletedProcess(["helm"], 0, "", ""),
    ]
    monkeypatch.setattr(openshell, "require_server_version", Mock())
    monkeypatch.setattr(cluster, "kube_result", pod_list(pods_json(("calico-node-abc", "calico-node"))))
    monkeypatch.setattr(openshell, "kube", Mock(return_value="standard (default)"))
    monkeypatch.setattr(openshell, "wait_for_gateway", Mock())
    openshell.install_openshell(settings)
    assert "metadata" in helm_commands.call_args_list[0].args[0]
    # An absent, verified slot installs; an existing, verified OpenShell release upgrades.
    command = helm_commands.call_args.args[0]
    if existing:
        assert "upgrade" in command
    else:
        assert "install" in command and "upgrade" not in command
    assert "enforcement is unverified" in capsys.readouterr().err


def test_uninstall_removes_only_the_helm_release(helm_commands, capsys):
    metadata = json.dumps({"name": "gateway", "namespace": "dev", "chart": "openshell", "version": "0.1.11"})
    helm_commands.return_value = subprocess.CompletedProcess(["helm"], 0, metadata, "")
    openshell.uninstall_openshell(Settings(openshell_release="gateway", openshell_namespace="dev"))
    commands = [" ".join(call.args[0]) for call in helm_commands.call_args_list]
    assert commands == [
        "helm --kube-context kind-trustyai get metadata gateway --namespace dev -o json",
        "helm --kube-context kind-trustyai uninstall gateway --namespace dev --wait --timeout 300s",
    ]
    assert "left in place" in capsys.readouterr().err


@pytest.mark.parametrize("operation", [openshell.install_openshell, openshell.uninstall_openshell])
@pytest.mark.parametrize(
    "metadata",
    [
        "invalid",
        "{}",
        "[]",
        '{"name":"openshell","namespace":"openshell","chart":"openshell-other"}',
        '{"name":"other","namespace":"openshell","chart":"openshell"}',
        '{"name":"openshell","namespace":"other","chart":"openshell"}',
    ],
)
def test_openshell_refuses_unverified_releases(helm_commands, operation, metadata):
    helm_commands.return_value = subprocess.CompletedProcess(["helm"], 0, metadata, "")
    with pytest.raises(HarnessError, match="cannot verify release"):
        operation(Settings())
    helm_commands.assert_called_once()
    assert "metadata" in helm_commands.call_args.args[0]


def test_uninstall_when_the_release_is_absent_installs_nothing(helm_commands, capsys):
    helm_commands.return_value = subprocess.CompletedProcess(["helm"], 1, "", 'Error: "openshell" release: not found')
    openshell.uninstall_openshell(Settings())
    helm_commands.assert_called_once()
    assert "is not installed" in capsys.readouterr().out


def test_uninstall_propagates_a_helm_metadata_failure_that_is_not_absence(helm_commands):
    helm_commands.return_value = subprocess.CompletedProcess(["helm"], 1, "", "Error: connection refused")
    with pytest.raises(HarnessError, match="helm get metadata failed for release openshell.*connection refused"):
        openshell.uninstall_openshell(Settings())
    helm_commands.assert_called_once()


def test_status_fails_when_kubectl_is_missing(runner, tmp_path):
    result = invoke(runner, "openshell-status", env={"PATH": str(tmp_path), "KUBECTL": "absent-kubectl"})
    assert result.exit_code == 1
    assert "absent-kubectl" in result.output


def test_status_tolerates_absent_resources_but_reports_helm_errors(monkeypatch):
    def missing(settings, *args, **kwargs):
        assert "--ignore-not-found" in args and kwargs.get("check", True)
        return ""

    monkeypatch.setattr(openshell, "kube", missing)
    monkeypatch.setattr(openshell.shutil, "which", lambda name: "helm")
    monkeypatch.setattr(
        openshell.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(["helm"], 1, "", "forbidden")
    )
    with pytest.raises(HarnessError, match="forbidden"):
        openshell.openshell_status(Settings())


def test_status_runs_helm_against_the_harness_context(monkeypatch):
    calls: list[list[str]] = []

    def fake_kube(settings, *args, **kwargs):
        argv = " ".join(str(argument) for argument in args)
        return "" if "jsonpath" in argv else "table"

    def fake_run(command, **kwargs):
        argv = [str(part) for part in command]
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "NAME\nopenshell", "")

    monkeypatch.setattr(openshell, "kube", fake_kube)
    monkeypatch.setattr(openshell.shutil, "which", lambda name: "helm")
    monkeypatch.setattr(openshell, "run", fake_run)
    openshell.openshell_status(Settings())
    listing = next(call for call in calls if "list" in call)
    assert listing[:3] == ["helm", "--kube-context", "kind-trustyai"]


def test_status_prints_the_controller_the_gateway_and_the_image(monkeypatch, capsys):
    def fake_kube(settings, *args, **kwargs):
        argv = " ".join(str(argument) for argument in args)
        if "app=agent-sandbox-controller" in argv:
            return "controller-table"
        if "app.kubernetes.io/instance=openshell" in argv:
            return "gateway-table"
        if "jsonpath" in argv:
            return "quay.io/ai-openshell/gateway:v0.1.12"
        return ""

    monkeypatch.setattr(openshell, "kube", fake_kube)
    monkeypatch.setattr(openshell.shutil, "which", lambda name: None)
    openshell.openshell_status(Settings())
    out = capsys.readouterr().out
    assert "controller-table" in out
    assert "gateway-table" in out
    assert "quay.io/ai-openshell/gateway:v0.1.12" in out
    assert "helm is not installed" in out


def test_the_openshell_command_wires_the_dry_run_flag(runner, monkeypatch):
    seen: dict[str, object] = {}

    def record(settings, *, dry_run):
        seen.update(dry_run=dry_run)

    monkeypatch.setattr(cli.openshell_ops, "install_openshell", record)
    assert invoke(runner, "openshell", "--dry-run").exit_code == 0
    assert seen == {"dry_run": True}
    assert invoke(runner, "openshell").exit_code == 0
    assert seen == {"dry_run": False}


def test_openshell_status_and_uninstall_are_wired(runner, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(cli.openshell_ops, "openshell_status", lambda settings: calls.append("status"))
    monkeypatch.setattr(cli.openshell_ops, "uninstall_openshell", lambda settings: calls.append("uninstall"))
    assert invoke(runner, "openshell-status").exit_code == 0
    assert invoke(runner, "openshell-uninstall").exit_code == 0
    assert calls == ["status", "uninstall"]


def test_up_installs_openshell_after_the_operators(runner, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(cli.image_ops, "check_operator_repo", lambda settings: calls.append("check"))
    monkeypatch.setattr(cli.cluster_ops, "create", lambda settings: calls.append("cluster"))
    monkeypatch.setattr(cli.image_ops, "build_load_path_images", lambda settings: calls.append("images"))
    monkeypatch.setattr(cli.image_ops, "load", lambda settings: calls.append("load"))
    monkeypatch.setattr(cli.deploy_ops, "deploy", lambda settings: calls.append("deploy"))
    monkeypatch.setattr(cli.openshell_ops, "install_openshell", lambda settings: calls.append("openshell"))
    assert invoke(runner, "up", "--openshell").exit_code == 0
    assert calls == ["check", "cluster", "images", "load", "deploy", "openshell"]


def test_up_without_openshell_never_installs_it(runner, monkeypatch):
    def explode(settings):
        raise AssertionError("the default up path must not touch OpenShell")

    monkeypatch.setattr(cli.image_ops, "check_operator_repo", lambda settings: None)
    monkeypatch.setattr(cli.cluster_ops, "create", lambda settings: None)
    monkeypatch.setattr(cli.image_ops, "build_load_path_images", lambda settings: None)
    monkeypatch.setattr(cli.image_ops, "load", lambda settings: None)
    monkeypatch.setattr(cli.deploy_ops, "deploy", lambda settings: None)
    monkeypatch.setattr(cli.openshell_ops, "install_openshell", explode)
    assert invoke(runner, "up").exit_code == 0


def test_openshell_1_installs_openshell_after_the_operators(runner, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(cli.image_ops, "check_operator_repo", lambda settings: calls.append("check"))
    monkeypatch.setattr(cli.cluster_ops, "create", lambda settings: calls.append("cluster"))
    monkeypatch.setattr(cli.image_ops, "build_load_path_images", lambda settings: calls.append("images"))
    monkeypatch.setattr(cli.image_ops, "load", lambda settings: calls.append("load"))
    monkeypatch.setattr(cli.deploy_ops, "deploy", lambda settings: calls.append("deploy"))
    monkeypatch.setattr(cli.openshell_ops, "install_openshell", lambda settings: calls.append("openshell"))
    result = invoke(runner, "up", env={"OPENSHELL": "1"})
    assert result.exit_code == 0
    assert calls[-1] == "openshell"


def test_the_environment_carries_the_openshell_settings_into_the_run(runner, monkeypatch):
    seen: dict[str, object] = {}

    def record(settings, *, dry_run):
        seen.update(settings=settings)

    monkeypatch.setattr(cli.openshell_ops, "install_openshell", record)
    result = invoke(
        runner,
        "openshell",
        env={"OPENSHELL_CHART_VERSION": "0.1.13", "OPENSHELL_NAMESPACE": "sandboxes", "CNI": "calico"},
    )
    assert result.exit_code == 0
    settings = seen["settings"]
    assert settings.openshell_chart_version == "0.1.13"
    assert settings.openshell_namespace == "sandboxes"
    assert settings.cni == "calico"


def test_the_environment_overrides_the_dry_run_rendering(runner, capsys):
    result = invoke(runner, "openshell", "--dry-run", env={"OPENSHELL_ALLOW_UNAUTHENTICATED": "false"})
    assert result.exit_code == 0
    assert "allowUnauthenticatedUsers" not in result.output


def test_help_lists_the_openshell_commands(runner):
    output = invoke(runner, "--help").output
    for command in ("openshell", "openshell-status", "openshell-uninstall"):
        assert command in output


# --- The effective Kind configuration: built in code, refused on conflict ---


def _create_probe(monkeypatch, *, bootstrap=False):
    """Stub everything `create` touches past the config choice and record the kind command."""
    seen: dict[str, object] = {}

    def fake_run(command, **kwargs):
        argv = [str(part) for part in command]
        if "create" in argv:
            config_index = argv.index("--config") + 1
            seen["config_path"] = Path(argv[config_index])
            seen["config"] = yaml.safe_load(Path(argv[config_index]).read_text())
            seen["wait"] = argv[argv.index("--wait") + 1]
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(cluster, "kind_environment", lambda settings: {})
    monkeypatch.setattr(cluster, "clusters", lambda settings: [])
    monkeypatch.setattr(cluster, "require_tool", lambda name, hint="": name)
    monkeypatch.setattr(cluster, "run", fake_run)
    monkeypatch.setattr(cluster, "start_nodes", lambda settings: None)
    monkeypatch.setattr(cluster, "start_registry", lambda settings: None)
    monkeypatch.setattr(cluster, "wait_for_api", lambda settings: None)
    if not bootstrap:
        monkeypatch.setattr(cluster, "ensure_calico", lambda settings: None)
    monkeypatch.setattr(cluster, "kube", lambda settings, *args, **kwargs: "")
    monkeypatch.setattr(cluster, "warn_on_policy_cni", lambda settings: None)
    return seen


def test_create_refuses_an_invalid_timeout_before_kind_runs(monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("kind must not be invoked")

    monkeypatch.setattr(cluster, "require_tool", explode)
    monkeypatch.setattr(cluster, "clusters", explode)
    monkeypatch.setattr(cluster, "run", explode)
    with pytest.raises(HarnessError, match="TIMEOUT"):
        cluster.create(Settings(timeout="1m 30s"))


def test_create_with_kindnet_uses_the_shipped_config_and_waits_five_minutes(monkeypatch):
    seen = _create_probe(monkeypatch)
    cluster.create(Settings())
    assert seen["wait"] == "5m"
    assert seen["config_path"] == resources.kind_config()
    assert seen["config"]["nodes"] == [{"role": "control-plane"}]


def test_create_with_calico_builds_the_effective_config_in_code(monkeypatch):
    seen = _create_probe(monkeypatch)
    cluster.create(Settings(cni="calico"))
    assert seen["wait"] == "0s"
    assert seen["config"]["networking"] == {"disableDefaultCNI": True, "podSubnet": cluster.KIND_CALICO_POOL}
    assert seen["config"]["nodes"] == [{"role": "control-plane", "labels": {cluster.CALICO_BOOTSTRAP: "pending"}}]
    assert seen["config"]["containerdConfigPatches"]
    # The temporary config is removed once the cluster exists.
    assert not seen["config_path"].exists()


def test_create_with_calico_preserves_custom_settings_and_marks_each_node(tmp_path, monkeypatch):
    custom = tmp_path / "kind.yaml"
    custom.write_text(
        "kind: Cluster\n"
        "apiVersion: kind.x-k8s.io/v1alpha4\n"
        "networking:\n"
        "  disableDefaultCNI: true\n"
        "  podSubnet: 192.168.0.0/16\n"
        "nodes:\n"
        "  - role: control-plane\n"
        "    labels: {custom: value}\n"
        "  - role: worker\n"
        "kubeadmConfigPatches:\n"
        "  - 'x'\n"
    )
    seen = _create_probe(monkeypatch)
    cluster.create(Settings(cni="calico", kind_config=str(custom)))
    assert seen["wait"] == "0s"
    assert seen["config_path"] != custom
    assert cluster.CALICO_BOOTSTRAP not in custom.read_text()
    assert seen["config"]["nodes"][0]["labels"]["custom"] == "value"
    assert all(node["labels"][cluster.CALICO_BOOTSTRAP] == "pending" for node in seen["config"]["nodes"])
    assert seen["config"]["kubeadmConfigPatches"] == ["x"]


def test_create_with_calico_and_a_custom_config_without_networking_sets_it(tmp_path, monkeypatch):
    custom = tmp_path / "kind.yaml"
    custom.write_text("kind: Cluster\nnodes:\n  - role: control-plane\n")
    seen = _create_probe(monkeypatch)
    cluster.create(Settings(cni="calico", kind_config=str(custom)))
    assert seen["wait"] == "0s"
    assert seen["config_path"] != custom
    assert seen["config"]["networking"] == {"disableDefaultCNI": True, "podSubnet": cluster.KIND_CALICO_POOL}
    assert seen["config"]["nodes"][0]["role"] == "control-plane"


def test_create_with_calico_and_a_config_that_keeps_the_default_cni_is_refused(tmp_path, monkeypatch):
    custom = tmp_path / "kind.yaml"
    custom.write_text("kind: Cluster\nnetworking:\n  disableDefaultCNI: false\n")
    seen = _create_probe(monkeypatch)
    with pytest.raises(HarnessError, match="disableDefaultCNI"):
        cluster.create(Settings(cni="calico", kind_config=str(custom)))
    assert "config_path" not in seen


def test_create_with_calico_and_a_conflicting_pod_subnet_is_refused(tmp_path, monkeypatch):
    custom = tmp_path / "kind.yaml"
    custom.write_text("kind: Cluster\nnetworking:\n  podSubnet: 10.244.0.0/16\n")
    seen = _create_probe(monkeypatch)
    with pytest.raises(HarnessError, match="podSubnet"):
        cluster.create(Settings(cni="calico", kind_config=str(custom)))
    assert "config_path" not in seen


def test_create_with_a_custom_config_that_is_not_yaml_is_refused(tmp_path, monkeypatch):
    custom = tmp_path / "kind.yaml"
    custom.write_text("kind: [unclosed\n")
    seen = _create_probe(monkeypatch)
    with pytest.raises(HarnessError, match="cannot parse"):
        cluster.create(Settings(cni="calico", kind_config=str(custom)))
    assert "config_path" not in seen


def test_create_with_a_custom_config_that_is_not_a_mapping_is_refused(tmp_path, monkeypatch):
    custom = tmp_path / "kind.yaml"
    custom.write_text("- just\n- a\n- list\n")
    seen = _create_probe(monkeypatch)
    with pytest.raises(HarnessError, match="not a mapping"):
        cluster.create(Settings(cni="calico", kind_config=str(custom)))
    assert "config_path" not in seen


def test_create_with_kindnet_and_a_config_without_the_default_cni_warns_and_waits_zero(tmp_path, monkeypatch, capsys):
    custom = tmp_path / "kind.yaml"
    custom.write_text("kind: Cluster\nnetworking:\n  disableDefaultCNI: true\n  podSubnet: 192.168.0.0/16\n")
    seen = _create_probe(monkeypatch)
    cluster.create(Settings(kind_config=str(custom)))
    assert seen["wait"] == "0s"
    assert "disables the default CNI but CNI is not 'calico'" in capsys.readouterr().err


def test_load_kind_config_refuses_a_missing_file(tmp_path):
    with pytest.raises(HarnessError, match="cannot read"):
        cluster.load_kind_config(tmp_path / "missing.yaml")


def test_calico_kind_config_does_not_mutate_the_base():
    base = {"nodes": [{"role": "control-plane"}]}
    effective = cluster.calico_kind_config(base, Path("kind.yaml"))
    assert "networking" not in base
    assert effective["networking"] == {"disableDefaultCNI": True, "podSubnet": cluster.KIND_CALICO_POOL}


def test_calico_kind_config_refuses_a_non_mapping_networking():
    with pytest.raises(HarnessError, match="non-mapping"):
        cluster.calico_kind_config({"networking": "yes"}, Path("kind.yaml"))


def test_default_cni_disabled_reads_only_the_effective_config():
    assert cluster.default_cni_disabled({"networking": {"disableDefaultCNI": True}})
    assert not cluster.default_cni_disabled({"networking": {"disableDefaultCNI": False}})
    assert not cluster.default_cni_disabled({"networking": "yes"})
    assert not cluster.default_cni_disabled({})


# --- The health poll is bounded by its deadline ---


@pytest.mark.parametrize(
    "duration,seconds",
    [("1m30s", 90), ("1h5m0.5s", 3900.5), ("500ms", 0.5), ("20", 20), ("+300s", 300), ("+1m30s", 90), ("+300", 300)],
)
def test_timeout_seconds(duration, seconds):
    assert cluster.timeout_seconds(duration) == seconds


@pytest.mark.parametrize("duration", ["", "1mgarbage", "1m 30s", "-5s", "++300s", "+-5s"])
def test_invalid_timeout_is_refused(duration):
    with pytest.raises(HarnessError, match="TIMEOUT"):
        cluster.timeout_seconds(duration)


@pytest.mark.parametrize(
    "timeout,expected",
    [
        ("300", "300s"),
        ("20", "20s"),
        ("0", "0s"),
        ("300s", "300s"),
        ("1m30s", "1m30s"),
        ("500ms", "500ms"),
        ("1h5m0.5s", "1h5m0.5s"),
        ("+300s", "+300s"),
        ("+1m30s", "+1m30s"),
        ("+300", "300s"),
    ],
)
def test_duration_arg_normalizes_bare_seconds_and_keeps_suffixed_values(timeout, expected):
    assert cluster.duration_arg(timeout) == expected


def test_duration_arg_refuses_an_invalid_timeout_before_any_command_runs():
    with pytest.raises(HarnessError, match="TIMEOUT"):
        cluster.duration_arg("1m 30s")


@pytest.mark.parametrize("duration", ["9223372036854775807ns", "+9223372036.854775807s", "2562047h47m16.854775807s"])
def test_duration_arg_accepts_the_exact_go_limit(duration):
    assert cluster.duration_arg(duration) == duration


def test_timeout_seconds_refuses_a_duration_go_cannot_parse():
    # Python's exact arithmetic reads this as exactly 9223372036854775807 (the
    # signed 64-bit maximum), but Go's float64 fractional conversion rounds up
    # to 2**63, so time.ParseDuration - and therefore kubectl and Helm - reject
    # the string outright. The validation has to use Go's arithmetic.
    with pytest.raises(HarnessError, match="TIMEOUT"):
        cluster.timeout_seconds("2562047.7880152155022222h")
    with pytest.raises(HarnessError, match="TIMEOUT"):
        cluster.duration_arg("2562047.7880152155022222h")


@pytest.mark.parametrize(
    "duration",
    [
        "9223372036854775808ns",
        "9223372036854775807ns1ns",
        "9223372037",
        "+9223372036.854775808s",
        "2562047h47m16.854775808s",
    ],
)
def test_overflow_is_refused_before_any_mutation(monkeypatch, duration):
    settings = Settings(timeout=duration)
    monkeypatch.setattr(cluster, "require_tool", Mock(side_effect=AssertionError))
    monkeypatch.setattr(cluster, "require_kind_context", Mock(side_effect=AssertionError))
    monkeypatch.setattr(openshell, "require_tool", Mock(side_effect=AssertionError))
    for operation in (cluster.create, cluster.ensure_calico, deploy.deploy, openshell.install_openshell):
        with pytest.raises(HarnessError, match="TIMEOUT"):
            operation(settings)


@pytest.fixture
def gateway_forward(monkeypatch):
    # Exercise the selector against a real pipe without invoking kubectl.
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as stdout, os.fdopen(writer, "wb", buffering=0) as output:
        forward = MagicMock()
        forward.__enter__.return_value = forward
        forward.stdout = stdout
        forward.poll.return_value = None
        popen = Mock(return_value=forward)
        monkeypatch.setattr(openshell.subprocess, "Popen", popen)
        monkeypatch.setattr(openshell, "_health_port", lambda settings: 8081)
        yield popen, output


def test_gateway_wait_uses_the_configured_deadline_and_prints_the_api_port(monkeypatch, capsys, gateway_forward):
    popen, output = gateway_forward
    output.write(b"Forwarding from 127.0.0.1:12345 -> 8081\n")
    clock = _FakeClock()
    monkeypatch.setattr(openshell, "time", clock)
    popen.return_value.poll.side_effect = lambda: clock.sleep(1)
    poll = Mock(return_value={"healthz": '{"version":"0.1.12"}', "readyz": '{"version":"0.1.12"}'})
    monkeypatch.setattr(openshell, "poll_gateway_health", poll)
    openshell.wait_for_gateway(Settings(timeout="1m30s", openshell_release="custom"))
    poll.assert_called_once_with("http://127.0.0.1:12345", 89)
    assert ":8081" in popen.call_args.args[0]
    assert "--address=127.0.0.1" in popen.call_args.args[0]
    assert popen.call_args.kwargs["stdout"] == subprocess.PIPE
    assert "port-forward service/custom 8080:grpc" in capsys.readouterr().out
    popen.return_value.terminate.assert_called_once()


@pytest.mark.parametrize(
    "data", [b"", b"Forwarding from 127.0.0.1:12345 -> 8080\n", b"Forwarding from 0.0.0.0:12345 -> 8081\n"]
)
def test_gateway_never_probes_an_unconfirmed_listener(monkeypatch, gateway_forward, data):
    popen, output = gateway_forward
    output.write(data)
    output.close()
    monkeypatch.setattr(openshell, "poll_gateway_health", Mock(side_effect=AssertionError))
    with pytest.raises(HarnessError, match="exited before reporting"):
        openshell.wait_for_gateway(Settings())
    popen.return_value.terminate.assert_called_once()


def test_gateway_does_not_block_on_a_partial_binding_message(monkeypatch, gateway_forward):
    popen, output = gateway_forward
    output.write(b"Forwarding from 127.0.0.1:")
    monkeypatch.setattr(openshell, "poll_gateway_health", Mock(side_effect=AssertionError))
    with pytest.raises(HarnessError, match="within the timeout"):
        openshell.wait_for_gateway(Settings(timeout="20ms"))
    popen.return_value.terminate.assert_called_once()


def test_gateway_rejects_responses_if_forward_exited_during_probes(monkeypatch, gateway_forward):
    popen, output = gateway_forward
    output.write(b"Forwarding from 127.0.0.1:12345 -> 8081\n")
    popen.return_value.poll.side_effect = [None, 1]
    monkeypatch.setattr(openshell, "poll_gateway_health", Mock(return_value={"readyz": "0.1.12"}))
    with pytest.raises(HarnessError, match="exited during"):
        openshell.wait_for_gateway(Settings())


class _FakeClock:
    """A monotonic/sleep stand-in so the poll's timing is tested without waiting."""

    def __init__(self, start: float = 1000.0):
        self.now = start
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def test_the_poll_begins_no_probe_when_the_deadline_has_already_passed(monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("no probe may begin after the deadline")

    monkeypatch.setattr(openshell, "_get", explode)
    with pytest.raises(HarnessError, match="did not answer"):
        openshell.poll_gateway_health("http://gateway", 0)


def test_readyz_is_not_probed_after_the_deadline_expires_mid_round(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(openshell, "time", clock)

    def fake_get(url, deadline):
        if url.endswith("/healthz"):
            clock.now += 10  # the health probe used up the whole budget
            return (200, "{}")
        raise AssertionError("readyz must not begin after the deadline")

    monkeypatch.setattr(openshell, "_get", fake_get)
    with pytest.raises(HarnessError, match="did not answer"):
        openshell.poll_gateway_health("http://gateway", 5)


def test_poll_rejects_two_successes_if_readyz_returns_late(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(openshell, "time", clock)

    def fake_get(url, deadline):
        clock.now += 3
        return 200, "{}"

    monkeypatch.setattr(openshell, "_get", fake_get)
    with pytest.raises(HarnessError, match="did not answer"):
        openshell.poll_gateway_health("http://gateway", 5)


def test_get_rejects_a_body_completed_after_the_attempt_cap(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(openshell, "time", clock)
    monkeypatch.setattr(http.client, "HTTPConnection", Mock())
    monkeypatch.setattr(http.client, "HTTPResponse", Mock(return_value=Mock(status=200)))

    def late_body(response, deadline):
        clock.now = deadline + 1
        return b"ok"

    monkeypatch.setattr(openshell, "_read_body", late_body)
    assert openshell._get("http://gateway/readyz", clock.now + 60) is None


def test_the_sleep_uses_only_the_time_left_before_the_deadline(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(openshell, "time", clock)

    def fake_get(url, deadline):
        clock.now += 1.4
        return None

    monkeypatch.setattr(openshell, "_get", fake_get)

    with pytest.raises(HarnessError, match="did not answer"):
        openshell.poll_gateway_health("http://gateway", 4)
    assert clock.slept == [pytest.approx(4 - 2 * 1.4)]


def test_the_poll_sleeps_two_seconds_while_the_budget_allows(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(openshell, "time", clock)
    monkeypatch.setattr(openshell, "_get", lambda url, deadline: None)

    with pytest.raises(HarnessError, match="did not answer"):
        openshell.poll_gateway_health("http://gateway", 10)
    assert clock.slept
    assert all(seconds == 2 for seconds in clock.slept)


def test_the_poll_returns_both_bodies_when_both_answer_200(monkeypatch):
    monkeypatch.setattr(openshell, "_get", lambda url, deadline: (200, '{"version": "0.1.12"}'))
    bodies = openshell.poll_gateway_health("http://gateway", 5)
    assert bodies == {"healthz": '{"version": "0.1.12"}', "readyz": '{"version": "0.1.12"}'}


def test_get_returns_nothing_when_the_deadline_has_already_passed():
    assert openshell._get("http://127.0.0.1:1/healthz", time.monotonic() - 1) is None


def test_an_attempt_whose_budget_expired_returns_none_instead_of_raising(monkeypatch):
    class DrainingClock:
        def __init__(self):
            self.now = 1000.0

        def monotonic(self):
            self.now += 25.0
            return self.now

    # The entry check passes, but the budget is gone by the time the connection is built.
    monkeypatch.setattr(openshell, "time", DrainingClock())
    assert openshell._get("http://127.0.0.1:1/healthz", 1060.0) is None


def test_a_dribbling_gateway_cannot_stretch_the_read_past_the_deadline():
    """Every socket read succeeds, so a socket timeout alone never trips; only the deadline bounds the read."""

    class Dribble(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "64")
            self.end_headers()
            self.wfile.write(b"{")
            self.wfile.flush()
            time.sleep(2)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Dribble)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        started = time.monotonic()
        result = openshell._get(f"http://127.0.0.1:{server.server_port}/readyz", started + 0.5)
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()
        server.server_close()
    assert result is None
    assert elapsed < 2


def test_periodic_bytes_in_the_body_stop_the_probe_at_the_deadline():
    """Bytes keep arriving within every socket-timeout window, so only the absolute deadline stops the probe."""

    class PeriodicBytes(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "64")
            self.end_headers()
            self.wfile.write(b"{")
            self.wfile.flush()
            for _ in range(400):  # about 8s of periodic bytes, far beyond the 0.5s budget
                time.sleep(0.02)
                try:
                    self.wfile.write(b"x")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), PeriodicBytes)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        started = time.monotonic()
        result = openshell._get(f"http://127.0.0.1:{server.server_port}/readyz", started + 0.5)
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()
        server.server_close()
    assert result is None
    assert elapsed < 2


def test_periodic_bytes_in_the_headers_stop_the_probe_at_the_deadline():
    """Header bytes keep arriving and the terminator never comes, so header parsing honours the same deadline."""

    class DribblingHeaders(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.wfile.write(b"HTTP/1.1 200 OK\r\n")
            self.wfile.flush()
            for _ in range(400):  # about 8s of periodic header lines; the blank line that ends them never comes
                time.sleep(0.02)
                try:
                    self.wfile.write(b"X-Padding: xxxxxxxxxxxxxxxx\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), DribblingHeaders)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        started = time.monotonic()
        result = openshell._get(f"http://127.0.0.1:{server.server_port}/readyz", started + 0.5)
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()
        server.server_close()
    assert result is None
    assert elapsed < 2


def test_get_returns_the_status_and_body_of_a_healthy_gateway():
    class Healthy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"version": "0.1.12"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Healthy)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = openshell._get(f"http://127.0.0.1:{server.server_port}/healthz", time.monotonic() + 5)
    finally:
        server.shutdown()
        server.server_close()
    assert result == (200, '{"version": "0.1.12"}')


def test_get_reads_a_chunked_response():
    class Chunked(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            body = b'{"version": "0.1.12"}'
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n")
            self.wfile.flush()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Chunked)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = openshell._get(f"http://127.0.0.1:{server.server_port}/healthz", time.monotonic() + 5)
    finally:
        server.shutdown()
        server.server_close()
    assert result == (200, '{"version": "0.1.12"}')


def test_get_rejects_a_body_that_ends_before_the_declared_content_length():
    class Truncated(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "64")
            self.end_headers()
            self.wfile.write(b"{")
            # the connection closes with the body unfinished

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Truncated)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = openshell._get(f"http://127.0.0.1:{server.server_port}/healthz", time.monotonic() + 5)
    finally:
        server.shutdown()
        server.server_close()
    assert result is None


def test_read_body_raises_when_eof_comes_before_content_length():
    class FakeResponse:
        def __init__(self):
            self.length = 10

        def read1(self, size):
            return next(self._chunks)

    response = FakeResponse()
    response._chunks = iter([b"ab", b""])
    with pytest.raises(http.client.IncompleteRead):
        openshell._read_body(response, time.monotonic() + 5)


def test_get_reads_a_close_delimited_response():
    class CloseDelimited(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b'{"version": "0.1.12"}')

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), CloseDelimited)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = openshell._get(f"http://127.0.0.1:{server.server_port}/healthz", time.monotonic() + 5)
    finally:
        server.shutdown()
        server.server_close()
    assert result == (200, '{"version": "0.1.12"}')


def test_a_stalled_response_is_bounded_by_the_attempt_cap(monkeypatch):
    monkeypatch.setattr(openshell, "ATTEMPT_TIMEOUT", 0.5)
    release = threading.Event()

    class Stall(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            # Stall during the probe, but be releasable so teardown does not wait out the delay.
            release.wait(30)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Stall)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        started = time.monotonic()
        result = openshell._get(f"http://127.0.0.1:{server.server_port}/healthz", started + 30)
        elapsed = time.monotonic() - started
    finally:
        release.set()  # the handler returns, so shutdown() completes without the 30s wait
        server.shutdown()
        server.server_close()
    assert result is None
    assert elapsed < 10


def test_a_response_slower_than_http_timeout_still_succeeds(monkeypatch):
    monkeypatch.setattr(openshell, "HTTP_TIMEOUT", 0.2)

    class Slow(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"version": "0.1.12"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            time.sleep(0.5)  # slower than HTTP_TIMEOUT, but within the attempt budget
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Slow)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = openshell._get(f"http://127.0.0.1:{server.server_port}/healthz", time.monotonic() + 5)
    finally:
        server.shutdown()
        server.server_close()
    assert result == (200, '{"version": "0.1.12"}')


def test_the_install_refuses_a_zero_verification_budget_before_anything_is_applied(monkeypatch, capsys):
    monkeypatch.setattr(openshell, "require_tool", Mock(side_effect=AssertionError("nothing may run")))
    monkeypatch.setattr(openshell, "kube", Mock(side_effect=AssertionError("nothing may be applied")))
    monkeypatch.setattr(openshell, "run", Mock(side_effect=AssertionError("nothing may run")))
    with pytest.raises(HarnessError, match="no budget"):
        openshell.install_openshell(Settings(timeout="0s"))
    assert capsys.readouterr().out == ""


def test_a_zero_verification_budget_still_renders_a_dry_run(capsys):
    openshell.install_openshell(Settings(timeout="0s"), dry_run=True)
    assert "nothing was installed" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("variable", "value"),
    [("HELM_KUBEAPISERVER", "https://other:6443"), ("HELM_KUBECONTEXT", "kind-other")],
)
def test_openshell_status_omits_the_helm_section_when_helm_would_read_another_cluster(
    monkeypatch, capsys, variable, value
):
    for key in ("HELM_KUBEAPISERVER", "HELM_KUBECONTEXT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(variable, value)
    monkeypatch.setattr(openshell, "kube", Mock(return_value=""))
    monkeypatch.setattr(openshell.shutil, "which", lambda name: "/usr/bin/helm")
    monkeypatch.setattr(openshell, "run", Mock(side_effect=AssertionError("helm must not run")))
    openshell.openshell_status(Settings())
    assert "skipping the Helm section" in capsys.readouterr().err


def test_openshell_status_runs_helm_against_the_verified_context(monkeypatch, capsys):
    for key in ("HELM_KUBEAPISERVER", "HELM_KUBECONTEXT"):
        monkeypatch.delenv(key, raising=False)
    runner = Mock(return_value=subprocess.CompletedProcess(["helm"], 0, "NAME NAMESPACE\nl\n", ""))
    monkeypatch.setattr(openshell, "kube", Mock(return_value=""))
    monkeypatch.setattr(openshell.shutil, "which", lambda name: "/usr/bin/helm")
    monkeypatch.setattr(openshell, "run", runner)
    openshell.openshell_status(Settings())
    command = runner.call_args.args[0]
    assert command[1:4] == ["--kube-context", "kind-trustyai", "list"]


def test_the_api_wait_retries_within_a_short_budget(monkeypatch):
    calls = []

    def fake_run(*args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args[0], 1, "", "connection refused")

    sleeps = []
    monkeypatch.setattr(cluster, "run", fake_run)
    monkeypatch.setattr(cluster.time, "sleep", lambda seconds: sleeps.append(seconds))
    with pytest.raises(HarnessError, match="did not become reachable"):
        cluster.wait_for_api(Settings(timeout="150ms"))
    assert len(calls) >= 2
    assert sleeps and all(seconds < 2 for seconds in sleeps)
