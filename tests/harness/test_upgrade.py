"""The upgrade step: the tag it builds under, what it refuses, and what it reads back."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from harness import deploy as deploy_ops
from harness import images as image_ops
from harness import upgrade
from harness.arch import ARCH_MODULAR, ARCH_SINGLE
from harness.config import Settings
from harness.shell import HarnessError
from utilities.upgrade import (
    Operator,
    Resource,
    Snapshot,
    SnapshotError,
    Workload,
    describe_resource,
    describe_workload,
    regressions,
    resource_regressions,
    spec_leaves,
    workload_regressions,
)

MODULE = "trustyai-operator-module-controller-manager"
WORKLOAD = "trustyai-service-operator-controller-manager"
MODULE_CRD = "trustyais.components.platform.opendatahub.io"
EVALHUBS = "evalhubs.trustyai.opendatahub.io"
SERVICES = "trustyaiservices.trustyai.opendatahub.io"


def _checkout(root: Path, *, modular: bool = True, git: bool = True) -> Path:
    """A checkout that looks like a trustyai-service-operator one, optionally a git repository."""
    overlay = root / "config" / "overlays" / "rhoai"
    overlay.mkdir(parents=True)
    (overlay / "kustomization.yaml").write_text("resources: []\n")
    (root / "Dockerfile").write_text("FROM scratch\n")
    if modular:
        (root / "trustyai-operator-module").mkdir()
        (root / "trustyai-operator-module" / "Dockerfile").write_text("FROM scratch\n")
    if git:
        for command in (
            ["git", "init", "-q", str(root)],
            ["git", "-C", str(root), "add", "-A"],
            [
                "git",
                "-C",
                str(root),
                "-c",
                "user.name=harness",
                "-c",
                "user.email=harness@example.com",
                "commit",
                "-q",
                "-m",
                "checkout",
            ],
        ):
            subprocess.run(command, check=True)
    return root


def _running_dev() -> dict[str, str]:
    """The two operator images a `k8s-tests up` run leaves on the cluster at the default tag."""
    return {
        MODULE: "localhost/trustyai-operator-module:dev",
        WORKLOAD: "localhost/trustyai-service-operator:dev",
    }


def _revision(root: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--short=7", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def _state(
    operators: dict[str, str] | None = None,
    resources: tuple[Resource, ...] = (),
    workloads: tuple[Workload, ...] = (),
    pods: dict[str, int] | None = None,
) -> Snapshot:
    running = operators if operators is not None else {MODULE: "localhost/trustyai-operator-module:dev"}
    return Snapshot(
        tag="dev",
        namespace="system",
        context="kind-trustyai",
        operators=tuple(Operator(name=name, image=image) for name, image in running.items()),
        resources=resources,
        workloads=workloads,
        pods=pods or {},
    )


# --- the tag the upgrade builds under ------------------------------------------------


def test_the_upgrade_builds_under_the_checkouts_commit(tmp_path: Path) -> None:
    """A distinct image reference is what makes Kubernetes replace the pods at all."""
    checkout = _checkout(tmp_path / "new")

    tag = upgrade.upgrade_tag(Settings(operator_repo=str(checkout)))

    assert tag == f"upgrade-{_revision(checkout)}"
    assert tag != Settings().tag


def test_a_checkout_that_is_not_a_git_repository_still_gets_a_distinct_tag(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path / "tarball", git=False)

    tag = upgrade.upgrade_tag(Settings(operator_repo=str(checkout)))

    assert tag.startswith("upgrade-")
    assert len(tag) == len("upgrade-") + 14


def test_a_tag_named_outright_is_used_as_it_is(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path / "new")

    assert upgrade.upgrade_tag(Settings(operator_repo=str(checkout), tag="rc1")) == "rc1"


def test_the_plan_retags_the_images_it_will_build(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path / "new")
    settings = Settings(operator_repo=str(checkout))

    planned = settings.with_updates(tag=upgrade.upgrade_tag(settings))

    assert planned.workload_img.endswith(f":{planned.tag}")
    assert planned.module_img.endswith(f":{planned.tag}")


# --- what the upgrade refuses --------------------------------------------------------


def test_an_upgrade_needs_a_stack_to_upgrade(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path / "new")

    with pytest.raises(HarnessError, match="nothing to upgrade"):
        upgrade.require_stack(Settings(operator_repo=str(checkout)), _state(operators={}))


def test_an_upgrade_to_the_images_already_running_is_refused(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path / "same")
    settings = Settings(operator_repo=str(checkout), tag="dev")
    before = _state(operators=_running_dev())

    with pytest.raises(HarnessError, match="already runs"):
        upgrade.refuse_a_no_op(settings, before)


def test_only_one_new_image_is_enough_to_upgrade(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path / "new")
    settings = Settings(operator_repo=str(checkout), tag="dev", module_img="localhost/trustyai-operator-module:new")

    upgrade.refuse_a_no_op(settings, _state(operators={MODULE: "localhost/trustyai-operator-module:dev"}))


def test_the_layout_does_not_move_backwards(tmp_path: Path) -> None:
    """A pre-module checkout beside a running module operator leaves two owners for one Deployment."""
    checkout = _checkout(tmp_path / "single", modular=False)

    with pytest.raises(HarnessError, match="is a downgrade"):
        upgrade.refuse_a_downgrade(Settings(operator_repo=str(checkout)), _state())


def test_a_pre_module_cluster_becomes_the_modular_one(tmp_path: Path) -> None:
    """3.5 -> 3.6 is the upgrade path RHOAI took: the module operator takes over."""
    checkout = _checkout(tmp_path / "modular")
    before = _state(operators={WORKLOAD: "localhost/trustyai-service-operator:dev"})

    upgrade.refuse_a_downgrade(Settings(operator_repo=str(checkout)), before)

    assert set(upgrade.target_images(Settings(operator_repo=str(checkout)))) == {MODULE, WORKLOAD}


def test_the_operators_the_new_layout_replaces_are_removed_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The module operator's Deployment selects on a label the 3.5 one does not, and a selector is immutable."""
    checkout = _checkout(tmp_path / "modular")
    before = _state(operators={WORKLOAD: "localhost/trustyai-service-operator:dev"})
    removed: list[list[object]] = []
    monkeypatch.setattr(upgrade, "kube", lambda settings, *args, **kwargs: removed.append(list(args)) or "")

    upgrade.retire_previous_operator(Settings(operator_repo=str(checkout)), before)

    assert removed == [["-n", "system", "delete", "deployment", WORKLOAD, "--ignore-not-found", "--wait=true"]]


def test_nothing_is_retired_when_the_module_operator_is_already_there(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkout = _checkout(tmp_path / "modular")
    removed: list[list[object]] = []
    monkeypatch.setattr(upgrade, "kube", lambda settings, *args, **kwargs: removed.append(list(args)) or "")

    upgrade.retire_previous_operator(Settings(operator_repo=str(checkout)), _state())

    assert removed == []


# --- what the upgrade reads back -----------------------------------------------------


@pytest.fixture
def single_layout() -> Settings:
    return Settings(operator_repo="/nowhere", operator_arch=ARCH_SINGLE)


def test_a_single_layout_upgrade_expects_only_the_workload_operator(single_layout: Settings) -> None:
    assert single_layout.operator_arch == ARCH_SINGLE
    assert upgrade.target_images(single_layout) == {WORKLOAD: single_layout.workload_img}


def test_a_modular_upgrade_expects_both_operators() -> None:
    settings = Settings(operator_repo="/nowhere", operator_arch=ARCH_MODULAR)

    assert set(upgrade.target_images(settings)) == {MODULE, WORKLOAD}


class FakeCluster:
    """Answers the kubectl reads `capture` makes, from a dict of what the cluster holds."""

    def __init__(
        self,
        images: dict[str, str],
        resources: dict[str, list[dict]],
        workloads: dict[str, dict[str, list[dict]]],
        fail_with: str = "",
    ):
        self.images = images
        self.resources = resources
        self.workloads = workloads
        self.fail_with = fail_with
        self.calls: list[list[str]] = []

    @staticmethod
    def _ok(stdout: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, stdout, "")

    @staticmethod
    def _absent(what: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 1, "", f"Error from server (NotFound): {what} is not found")

    def __call__(self, settings: Settings, *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        tokens = [str(token) for token in args]
        self.calls.append(tokens)
        if self.fail_with:
            return subprocess.CompletedProcess([], 1, "", self.fail_with)
        index = tokens.index("get")
        resource, rest = tokens[index + 1], tokens[index + 2 :]
        if resource == "deployment":
            image = self.images.get(rest[0])
            if image is None:
                return self._absent(f"deployment {rest[0]}")
            return self._ok(
                json.dumps(
                    {
                        "metadata": {"name": rest[0], "uid": f"uid-{rest[0]}"},
                        "spec": {"template": {"spec": {"containers": [{"image": image}]}}},
                    }
                )
            )
        if resource in self.resources:
            return self._ok(json.dumps({"items": self.resources[resource]}))
        if resource in upgrade.WORKLOAD_KINDS:
            namespace = rest[rest.index("-n") + 1] if "-n" in rest else ""
            return self._ok(json.dumps({"items": self.workloads.get(namespace, {}).get(resource, [])}))
        if resource == "pods":
            return self._ok(json.dumps({"items": [{"metadata": {"name": "pod"}}] * 2}))
        return self._absent(resource)


def _deployment(name: str, image: str, uid: str = "", ready: int = 1, desired: int = 1) -> dict:
    return {
        "kind": "Deployment",
        "metadata": {"name": name, "uid": uid or f"uid-{name}"},
        "spec": {"replicas": desired, "template": {"spec": {"containers": [{"image": image}]}}},
        "status": {"readyReplicas": ready},
    }


def test_the_state_is_read_before_the_upgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeCluster(
        images={MODULE: "localhost/trustyai-operator-module:dev", WORKLOAD: "localhost/operator:dev"},
        resources={
            MODULE_CRD: [
                {
                    "kind": "TrustyAI",
                    "metadata": {"name": "default-trustyai", "uid": "uid-module", "generation": 2},
                    "spec": {"enabledServices": {"evalHub": True, "lmeval": True}},
                    "status": {
                        "observedGeneration": 2,
                        "conditions": [
                            {"type": "Ready", "status": "True"},
                            {"type": "ProvisioningSucceeded", "status": "True"},
                        ],
                    },
                },
            ],
            EVALHUBS: [
                {
                    "kind": "EvalHub",
                    "apiVersion": "trustyai.opendatahub.io/v1",
                    "metadata": {"name": "evalhub", "namespace": "tenant", "uid": "uid-evalhub", "generation": 1},
                    "spec": {"replicas": 1, "database": {"mode": "sqlite"}},
                    "status": {
                        "observedGeneration": 1,
                        "conditions": [
                            {"type": "Ready", "status": "True"},
                            {"type": "MonitoringDegraded", "status": "False"},
                        ],
                    },
                },
            ],
        },
        workloads={
            "tenant": {
                "deployments": [
                    {
                        "kind": "Deployment",
                        "metadata": {"name": "evalhub", "uid": "uid-evalhub-deploy"},
                        "spec": {
                            "replicas": 1,
                            "template": {"spec": {"containers": [{"image": "quay.io/evalhub:1"}]}},
                        },
                        "status": {"readyReplicas": 1},
                    }
                ],
            },
            "system": {"deployments": [_deployment(WORKLOAD, "localhost/operator:dev")]},
        },
    )
    monkeypatch.setattr(upgrade, "kube_result", fake)

    state = upgrade.capture(Settings(namespace="system"), tag="upgrade-1")

    assert state.tag == "upgrade-1"
    assert state.operator_images() == {
        MODULE: "localhost/trustyai-operator-module:dev",
        WORKLOAD: "localhost/operator:dev",
    }
    assert {resource.key for resource in state.resources} == {
        "TrustyAI default-trustyai",
        "EvalHub tenant/evalhub",
    }
    # The operators' own Deployment is reported with the image it runs, not as an operand.
    assert [workload.key for workload in state.workloads] == ["Deployment tenant/evalhub"]
    assert state.pods_in("system") == 2

    # What the regression rules compare: the conditions and the spec leaves it held.
    evalhub = state.resource("EvalHub tenant/evalhub")
    assert evalhub is not None
    assert evalhub.conditions == {"Ready": "True", "MonitoringDegraded": "False"}
    assert evalhub.spec["spec.database.mode"] == '"sqlite"'
    assert evalhub.generation == evalhub.observed_generation == 1


def test_an_operator_that_is_not_deployed_is_not_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeCluster(images={WORKLOAD: "localhost/operator:dev"}, resources={}, workloads={})
    monkeypatch.setattr(upgrade, "kube_result", fake)

    state = upgrade.capture(Settings(namespace="system"))

    assert state.operator_images() == {WORKLOAD: "localhost/operator:dev"}


def test_a_crud_that_does_not_exist_is_an_empty_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pre-module cluster has no module CRD: that is confirmed absence, not a failed read."""
    fake = FakeCluster(images={WORKLOAD: "localhost/operator:dev"}, resources={}, workloads={})
    monkeypatch.setattr(upgrade, "kube_result", fake)

    state = upgrade.capture(Settings(namespace="system"))

    assert state.resources == ()


def test_a_failed_read_stops_the_capture_rather_than_reading_as_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listing that could not run must not shrink the snapshot the survival checks compare against."""
    fake = FakeCluster(
        images={WORKLOAD: "localhost/operator:dev"},
        resources={},
        workloads={},
        fail_with="Error from server (Forbidden): User cannot list resource",
    )
    monkeypatch.setattr(upgrade, "kube_result", fake)

    with pytest.raises(HarnessError, match="failed with exit status 1"):
        upgrade.capture(Settings(namespace="system"))


def test_an_unreadable_operator_read_is_an_error_not_a_missing_operator(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed module Deployment read must not bypass the downgrade guard."""
    monkeypatch.setattr(
        upgrade,
        "kube_result",
        lambda settings, *args, **kwargs: subprocess.CompletedProcess([], 1, "", "connection refused"),
    )

    with pytest.raises(HarnessError, match="failed with exit status 1"):
        upgrade.operator_state(Settings(namespace="system"), MODULE)


def test_the_snapshot_round_trips_through_the_file_the_checks_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeCluster(images={WORKLOAD: "localhost/operator:dev"}, resources={}, workloads={})
    monkeypatch.setattr(upgrade, "kube_result", fake)
    state = upgrade.capture(Settings(namespace="system"), tag="upgrade-abc1234")
    path = tmp_path / "nested" / "upgrade-before.json"

    written = upgrade.write_snapshot(Settings(upgrade_snapshot_file=str(path)), state)

    assert written == path
    read_back = Snapshot.load(path)
    assert read_back is not None
    assert read_back.tag == "upgrade-abc1234"
    expected = Operator(name=WORKLOAD, image="localhost/operator:dev", uid=f"uid-{WORKLOAD}")
    assert read_back.operator(WORKLOAD) == expected


def test_a_deploy_that_did_not_move_the_image_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(operator_repo="/nowhere", operator_arch=ARCH_SINGLE, tag="upgrade-1")
    monkeypatch.setattr(
        upgrade, "operator_state", lambda settings, name: Operator(name=name, image="localhost/operator:dev")
    )

    with pytest.raises(HarnessError, match="did not roll the operators"):
        upgrade.verify_images(settings)


def test_a_deploy_that_moved_the_image_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(operator_repo="/nowhere", operator_arch=ARCH_SINGLE, tag="upgrade-1")
    monkeypatch.setattr(
        upgrade, "operator_state", lambda settings, name: Operator(name=name, image=settings.workload_img)
    )

    upgrade.verify_images(settings)


# --- the whole step ------------------------------------------------------------------


def test_the_upgrade_builds_loads_and_deploys_under_the_new_tag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkout = _checkout(tmp_path / "new")
    before = _state(operators=_running_dev())
    calls: list[str] = []
    seen: list[str] = []
    written: list[Snapshot] = []
    deployed: list[dict] = []

    monkeypatch.setattr(upgrade, "capture", lambda settings, **kwargs: before)
    monkeypatch.setattr(upgrade, "write_snapshot", lambda settings, state: written.append(state) or Path("/tmp/s.json"))
    monkeypatch.setattr(image_ops, "build_load_path_images", lambda settings: calls.append("build"))
    monkeypatch.setattr(image_ops, "load", lambda settings: calls.append("load"))
    monkeypatch.setattr(
        deploy_ops,
        "deploy",
        lambda settings, **kwargs: (calls.append("deploy"), seen.append(settings.tag), deployed.append(kwargs)),
    )
    monkeypatch.setattr(upgrade, "verify_images", lambda settings: calls.append("verify"))

    planned = upgrade.upgrade(Settings(operator_repo=str(checkout)))

    assert calls == ["build", "load", "deploy", "verify"]
    assert planned.tag.startswith("upgrade-")
    assert seen == [planned.tag]
    assert written and written[0] is before
    # The module resource is adopted rather than converged: an existing spec is left alone.
    assert deployed == [{"adopt_module": True}]


def test_a_single_to_modular_upgrade_retires_the_operator_after_the_images_are_loaded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A build failure must leave the previous operator running, or a retry has nothing to upgrade."""
    checkout = _checkout(tmp_path / "modular")
    before = _state(operators={WORKLOAD: "localhost/trustyai-service-operator:dev"})
    calls: list[str] = []

    monkeypatch.setattr(upgrade, "capture", lambda settings, **kwargs: before)
    monkeypatch.setattr(upgrade, "write_snapshot", lambda settings, state: Path("/tmp/s.json"))
    monkeypatch.setattr(image_ops, "build_load_path_images", lambda settings: calls.append("build"))
    monkeypatch.setattr(image_ops, "load", lambda settings: calls.append("load"))
    monkeypatch.setattr(upgrade, "kube", lambda settings, *args, **kwargs: calls.append("retire") or "")
    monkeypatch.setattr(deploy_ops, "deploy", lambda settings, **kwargs: calls.append("deploy"))
    monkeypatch.setattr(upgrade, "verify_images", lambda settings: calls.append("verify"))

    upgrade.upgrade(Settings(operator_repo=str(checkout)))

    assert calls == ["build", "load", "retire", "deploy", "verify"]


def test_a_no_op_upgrade_stops_before_building_anything(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    checkout = _checkout(tmp_path / "same")
    running = {
        MODULE: "localhost/trustyai-operator-module:dev",
        WORKLOAD: "localhost/trustyai-service-operator:dev",
    }
    monkeypatch.setattr(upgrade, "capture", lambda settings, **kwargs: _state(operators=running))
    monkeypatch.setattr(upgrade, "upgrade_tag", lambda settings: "dev")
    built: list[str] = []
    monkeypatch.setattr(image_ops, "build_load_path_images", lambda settings: built.append("build"))

    with pytest.raises(HarnessError, match="already runs"):
        upgrade.upgrade(Settings(operator_repo=str(checkout)))

    assert built == []


def test_nothing_is_built_when_there_is_no_stack(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    checkout = _checkout(tmp_path / "new")
    monkeypatch.setattr(upgrade, "capture", lambda settings, **kwargs: _state(operators={}))
    built: list[str] = []
    monkeypatch.setattr(image_ops, "build_load_path_images", lambda settings: built.append("build"))

    with pytest.raises(HarnessError, match="nothing to upgrade"):
        upgrade.upgrade(Settings(operator_repo=str(checkout)))

    assert built == []


def test_the_upgrade_records_the_images_it_applied(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The comparison has to survive a rebuild, so the intent is part of the record."""
    checkout = _checkout(tmp_path / "new")
    captured: list[dict[str, str]] = []

    def fake_capture(settings, *, tag="", targets=None):
        captured.append(dict(targets or {}))
        return _state(operators=_running_dev())

    monkeypatch.setattr(upgrade, "capture", fake_capture)
    monkeypatch.setattr(upgrade, "write_snapshot", lambda settings, state: Path("/tmp/s.json"))
    monkeypatch.setattr(image_ops, "build_load_path_images", lambda settings: None)
    monkeypatch.setattr(image_ops, "load", lambda settings: None)
    monkeypatch.setattr(deploy_ops, "deploy", lambda settings, **kwargs: None)
    monkeypatch.setattr(upgrade, "verify_images", lambda settings: None)

    planned = upgrade.upgrade(Settings(operator_repo=str(checkout)))

    assert captured == [{MODULE: planned.module_img, WORKLOAD: planned.workload_img}]


def test_a_missing_checkout_is_refused_before_the_cluster_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[str] = []
    monkeypatch.setattr(upgrade, "capture", lambda settings, **kwargs: read.append("capture"))

    with pytest.raises(HarnessError, match="OPERATOR_REPO"):
        upgrade.upgrade(Settings())

    assert read == []


def test_the_snapshot_path_is_absolute_so_another_directory_reads_the_same_file(tmp_path: Path) -> None:
    path = Settings(upgrade_snapshot_file="reports/upgrade.json").upgrade_snapshot_path
    assert path.is_absolute()
    assert path.name == "upgrade.json"
    assert Settings(upgrade_snapshot_file=str(tmp_path / "x.json")).upgrade_snapshot_path == tmp_path / "x.json"


def test_a_missing_snapshot_is_not_an_error(tmp_path: Path) -> None:
    assert Snapshot.load(tmp_path / "absent.json") is None


def test_a_snapshot_that_is_not_valid_json_is_an_error(tmp_path: Path) -> None:
    """An unreadable record must fail the comparison, not let the checks skip and pass."""
    path = tmp_path / "upgrade-before.json"
    path.write_text('{"captured_at": "2026')

    with pytest.raises(SnapshotError, match="not valid JSON"):
        Snapshot.load(path)


def test_a_snapshot_that_is_not_an_object_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "upgrade-before.json"
    path.write_text('["not", "a", "snapshot"]')

    with pytest.raises(SnapshotError, match="not a JSON object"):
        Snapshot.load(path)


def test_a_workload_of_every_kind_is_recorded() -> None:
    workload = Workload(kind="StatefulSet", namespace="tenant", name="service", uid="uid-1")
    assert workload.key == "StatefulSet tenant/service"
    resource = Resource(name="service", namespace="tenant", kind="TrustyAIService", api_version="v1", uid="uid-2")
    assert resource.key == "TrustyAIService tenant/service"


# --- the rules that decide what "survived" means -------------------------------------
#
# Pure functions over two snapshots, which is the point: the comparison can be tested
# without a cluster, and a rule that stops catching a regression shows up here rather than
# as an upgrade run that quietly passes.


def _resource(name: str, kind: str = "EvalHub", **state: object) -> Resource:
    fields: dict[str, object] = {"name": name, "namespace": "tenant", "kind": kind, "api_version": "v1"}
    fields.update(state)
    return Resource(**fields)  # type: ignore[arg-type]


def _workload(name: str, **state: object) -> Workload:
    fields: dict[str, object] = {"kind": "Deployment", "namespace": "tenant", "name": name}
    fields.update(state)
    return Workload(**fields)  # type: ignore[arg-type]


def test_an_object_that_disappeared_is_a_failure() -> None:
    was = _resource("evalhub", uid="uid-1")

    assert resource_regressions(was, None) == ["EvalHub tenant/evalhub is gone"]


def test_an_object_that_was_recreated_is_a_failure() -> None:
    was = _resource("evalhub", uid="uid-1")
    current = _resource("evalhub", uid="uid-2")

    problems = resource_regressions(was, current)

    assert problems == ["EvalHub tenant/evalhub was recreated: uid uid-1 -> uid-2"]


def test_a_condition_that_was_true_and_is_not_any_more_is_a_failure() -> None:
    was = _resource("evalhub", conditions={"Ready": "True"})
    current = _resource("evalhub", conditions={"Ready": "False"})

    assert resource_regressions(was, current) == ["EvalHub tenant/evalhub condition Ready was True, now False"]


def test_a_condition_that_was_never_true_is_not_a_regression() -> None:
    """A Kept TrustyAIService is `Ready=False` on Kind before and after: that is the cluster."""
    was = _resource("service", kind="TrustyAIService", conditions={"Ready": "False", "RouteAvailable": "False"})
    current = _resource("service", kind="TrustyAIService", conditions={"Ready": "False", "RouteAvailable": "False"})

    assert resource_regressions(was, current) == []


def test_an_operand_that_became_degraded_is_a_failure() -> None:
    """`Degraded` reads the other way round: becoming True is the regression."""
    was = _resource("service", kind="TrustyAIService", conditions={"Degraded": "False"})
    current = _resource("service", kind="TrustyAIService", conditions={"Degraded": "True"})

    assert resource_regressions(was, current) == [
        "TrustyAIService tenant/service condition Degraded was False, now True"
    ]


def test_an_operand_that_was_already_degraded_is_not_a_regression() -> None:
    was = _resource("service", kind="TrustyAIService", conditions={"Degraded": "True"})
    current = _resource("service", kind="TrustyAIService", conditions={"Degraded": "True"})

    assert resource_regressions(was, current) == []


def test_a_bad_condition_that_appeared_out_of_nowhere_is_a_failure() -> None:
    """The loop reads what the snapshot held, so a new Error must be checked on its own."""
    was = _resource("service", kind="TrustyAIService", conditions={"Ready": "False"})
    current = _resource("service", kind="TrustyAIService", conditions={"Ready": "False", "Error": "True"})

    assert resource_regressions(was, current) == ["TrustyAIService tenant/service condition Error was absent, now True"]


def test_a_good_condition_that_appeared_is_not_a_failure() -> None:
    was = _resource("service", kind="TrustyAIService", conditions={"Ready": "False"})
    current = _resource("service", kind="TrustyAIService", conditions={"Ready": "True"})

    assert resource_regressions(was, current) == []


def test_a_bad_condition_that_was_true_and_stays_true_is_not_a_regression() -> None:
    was = _resource("service", kind="TrustyAIService", conditions={"Error": "True"})
    current = _resource("service", kind="TrustyAIService", conditions={"Error": "True"})

    assert resource_regressions(was, current) == []


def test_an_operand_that_became_monitoring_degraded_is_a_failure() -> None:
    """The seed check requires `MonitoringDegraded=False`, so it reads the other way round too."""
    was = _resource("evalhub", conditions={"MonitoringDegraded": "False"})
    current = _resource("evalhub", conditions={"MonitoringDegraded": "True"})

    assert resource_regressions(was, current) == [
        "EvalHub tenant/evalhub condition MonitoringDegraded was False, now True"
    ]


def test_monitoring_degraded_recovering_is_not_a_regression() -> None:
    was = _resource("evalhub", conditions={"MonitoringDegraded": "True"})
    current = _resource("evalhub", conditions={"MonitoringDegraded": "False"})

    assert resource_regressions(was, current) == []


def test_a_spec_field_the_new_version_dropped_is_a_failure() -> None:
    """The regression an upgrade exists to find: the object is fine, one of its fields is gone."""
    was = _resource("service", spec={"spec.schedule": '"5m"', "spec.storage.format": '"pvc"'})
    current = _resource("service", spec={"spec.storage.format": '"pvc"'})

    assert resource_regressions(was, current) == ["EvalHub tenant/service lost spec.schedule"]


def test_a_field_the_new_version_adds_is_not_a_failure() -> None:
    was = _resource("evalhub", spec={"spec.replicas": "1"})
    current = _resource("evalhub", spec={"spec.replicas": "1", "spec.mlflow.enabled": "true"})

    assert resource_regressions(was, current) == []


def test_a_workload_that_lost_a_ready_replica_is_a_failure() -> None:
    was = _workload("evalhub", ready=2, desired=2)
    current = _workload("evalhub", ready=1, desired=2)

    assert workload_regressions(was, current) == ["Deployment tenant/evalhub had 2/2 ready replica(s), now 1/2"]


def test_a_replaced_workload_that_is_still_rolled_out_is_not_a_failure() -> None:
    """Pod names churn on every rollout; a Deployment the operator recreated is still the workload."""
    was = _workload("evalhub", uid="uid-1", ready=1, desired=1, images=("quay.io/evalhub:1",))
    current = _workload("evalhub", uid="uid-2", ready=1, desired=1, images=("quay.io/evalhub:2",))

    assert workload_regressions(was, current) == []


def test_a_workload_that_disappeared_is_a_failure() -> None:
    assert workload_regressions(_workload("evalhub"), None) == ["Deployment tenant/evalhub is gone"]


def test_the_verdict_names_every_lost_object() -> None:
    before = Snapshot(
        resources=(_resource("evalhub", uid="uid-1"), _resource("service", kind="TrustyAIService")),
        workloads=(_workload("evalhub", ready=1, desired=1),),
    )
    after = Snapshot(resources=(_resource("evalhub", uid="uid-2"),), workloads=())

    problems = regressions(before, after)

    assert problems == [
        "EvalHub tenant/evalhub was recreated: uid uid-1 -> uid-2",
        "TrustyAIService tenant/service is gone",
        "Deployment tenant/evalhub is gone",
    ]


# --- how an object is read into a snapshot ------------------------------------------


def test_a_resource_is_read_from_the_api_shape() -> None:
    item = {
        "kind": "TrustyAIService",
        "apiVersion": "trustyai.opendatahub.io/v1",
        "metadata": {"name": "service", "namespace": "tenant", "uid": "uid-1", "generation": 3},
        "spec": {"storage": {"format": "pvc", "size": "1Gi"}, "batchSize": 5000},
        "status": {
            "observedGeneration": 3,
            "conditions": [{"type": "Ready", "status": "True", "reason": "Ready"}],
        },
    }

    resource = describe_resource(item)

    assert resource.key == "TrustyAIService tenant/service"
    assert resource.generation == 3
    assert resource.observed_generation == 3
    assert resource.conditions == {"Ready": "True"}
    assert resource.spec == {
        "spec.batchSize": "5000",
        "spec.storage.format": '"pvc"',
        "spec.storage.size": '"1Gi"',
    }


def test_a_workload_is_read_from_the_api_shape() -> None:
    item = {
        "kind": "Deployment",
        "metadata": {"name": "trustyai-service", "namespace": "tenant", "uid": "uid-2"},
        "spec": {
            "replicas": 2,
            "template": {"spec": {"containers": [{"image": "quay.io/a:1"}, {"image": "quay.io/b:2"}]}},
        },
        "status": {"readyReplicas": 1},
    }

    workload = describe_workload(item)

    assert workload.key == "Deployment tenant/trustyai-service"
    assert (workload.desired, workload.ready) == (2, 1)
    assert workload.images == ("quay.io/a:1", "quay.io/b:2")
    assert not workload.healthy


def test_a_spec_leaf_is_indexed_so_one_changed_entry_is_one_path() -> None:
    leaves = spec_leaves({"containers": [{"name": "a", "args": ["-x"]}, {"name": "b"}]})

    assert leaves["spec.containers[0].name"] == '"a"'
    assert leaves["spec.containers[0].args[0]"] == '"-x"'
    assert leaves["spec.containers[1].name"] == '"b"'


def test_a_scaled_to_zero_workload_records_zero_replicas() -> None:
    """`0` is a replica count, not a missing one: `or 1` would invent a desired replica."""
    item = {
        "kind": "Deployment",
        "metadata": {"name": "evalhub", "namespace": "tenant"},
        "spec": {"replicas": 0},
        "status": {},
    }

    workload = describe_workload(item)

    assert (workload.desired, workload.ready) == (0, 0)
    assert workload.healthy


def test_a_zero_replica_count_survives_the_json_round_trip() -> None:
    snapshot = Snapshot(workloads=(_workload("evalhub", desired=0, ready=0),))

    read_back = Snapshot.from_json(snapshot.to_json()).workload("Deployment tenant/evalhub")

    assert read_back is not None
    assert (read_back.desired, read_back.ready) == (0, 0)
    assert read_back.healthy
