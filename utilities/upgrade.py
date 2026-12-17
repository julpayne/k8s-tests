"""The before-state of an upgrade, and the rules that decide what "survived" means.

An upgrade run is split in two halves. The seed half deploys the previous checkout and
runs the checks that create the operands worth carrying (`upgrade_seed`), keeping them on
the cluster. The upgrade half records what the previous operator left, puts the new
operator in place, and runs the checks about it (`upgrade` for the operator itself,
`upgrade_survival` for the comparison).

This module is the file the two halves share: the harness writes a `Snapshot` before the
new operator is applied, the survival checks read it back, and `resource_regressions`
and `workload_regressions` decide whether anything got worse.

The rules are deliberately *relative*. An upgrade must not be judged by whether a fresh
install looks healthy, because some operands are not healthy on Kind by design - a
`TrustyAIService` has no Route to report, so it stays `Ready=False` on every release.
What an upgrade has to prove is that nothing that was true stopped being true: the object
is still the same object, a condition that was `True` did not go `False`, no field the
previous version wrote was dropped, and a workload did not lose a ready replica.

It is deliberately pytest-free and cluster-free: a snapshot is data and the rules are
functions over two of them.
"""

from __future__ import annotations

import json
import os
import pathlib
from dataclasses import dataclass, field
from typing import Any

# The file the seed run's cluster state is written to and the survival checks read. The
# harness exports the absolute path, so a run started from another directory reads the
# same file.
SNAPSHOT_VAR = "UPGRADE_SNAPSHOT"

# The markers an upgrade run is selected with; registered in pyproject.toml. `upgrade`
# marks a check that is worth running before *and* after (it asserts about the operator
# itself, never about which operands exist), `upgrade_seed` marks a check whose operands
# are the ones an upgrade has to keep, and `upgrade_survival` marks a comparison against
# the recorded snapshot.
UPGRADE_MARKER = "upgrade"
SEED_MARKER = "upgrade_seed"
SURVIVAL_MARKER = "upgrade_survival"

TRUE_CONDITION = "True"


class SnapshotError(ValueError):
    """The upgrade snapshot exists but cannot be read as one.

    Raised instead of returning None so a requested comparison cannot quietly skip itself:
    a run whose survival checks all skip because the record was unreadable reports success
    without having checked anything. A missing snapshot stays None - that is a plain run.
    """


# The conditions where `True` is the bad outcome. Everything else - `Ready`, `Available`,
# `ProvisioningSucceeded` - reads the other way round. Without this, the rule below would
# call an operand that became `Degraded=True` unchanged, because `Degraded` was not `True`
# before the upgrade and something only fails when a `True` goes away.
BAD_WHEN_TRUE = frozenset({"Degraded", "MonitoringDegraded", "Stalled", "Error"})

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_SNAPSHOT = REPO_ROOT / "reports" / "upgrade-before.json"


def snapshot_file() -> pathlib.Path:
    """The snapshot path: `UPGRADE_SNAPSHOT` when it is set, else the report directory.

    A relative value is resolved against the checkout, the way every other file the
    harness writes is, so `UPGRADE_SNAPSHOT=reports/x.json` means the same thing from
    any directory.
    """
    override = os.environ.get(SNAPSHOT_VAR, "").strip()
    if not override:
        return DEFAULT_SNAPSHOT
    path = pathlib.Path(override).expanduser()
    return path if path.is_absolute() else REPO_ROOT / path


def _metadata(item: dict[str, Any]) -> dict[str, Any]:
    metadata = item.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) else None


def _counted(value: Any, default: int) -> int:
    """The replica count as recorded, defaulting only when the field is absent.

    An explicit `0` is a scaled-to-zero workload, not a missing count: `or 1` would turn
    it into a one-replica Deployment that reads back as short of its desired replicas.
    """
    counted = _int(value)
    return counted if counted is not None else default


def _conditions(item: dict[str, Any]) -> dict[str, str]:
    """The object's status conditions as type -> status, which is the part a check reads."""
    status = item.get("status") or {}
    return {
        str(condition.get("type")): str(condition.get("status"))
        for condition in status.get("conditions") or []
        if isinstance(condition, dict) and condition.get("type")
    }


def spec_leaves(spec: Any, prefix: str = "spec") -> dict[str, str]:
    """Every leaf of an object's spec, as a dotted path to the value it holds.

    A field the new CRD or the new operator drops shows up as a path that is there before
    and gone after; one it adds is new behaviour rather than a regression. List entries
    are indexed, so a removed container or an added argument is a path and not a whole
    list that changed.
    """
    leaves: dict[str, str] = {}

    def walk(path: str, value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                walk(f"{path}.{key}", child)
            return
        if isinstance(value, list):
            for index, child in enumerate(value):
                walk(f"{path}[{index}]", child)
            return
        leaves[path] = json.dumps(value, sort_keys=True)

    if isinstance(spec, dict):
        for key, value in spec.items():
            walk(f"{prefix}.{key}", value)
    return leaves


@dataclass(frozen=True)
class Operator:
    """One operator Deployment, with the image it ran and the object identity it had."""

    name: str
    image: str
    uid: str = ""


@dataclass(frozen=True)
class Resource:
    """One custom resource the previous operator created, with the state it was in."""

    name: str
    namespace: str
    kind: str
    api_version: str
    uid: str = ""
    generation: int | None = None
    observed_generation: int | None = None
    conditions: dict[str, str] = field(default_factory=dict)
    spec: dict[str, str] = field(default_factory=dict)

    @property
    def key(self) -> str:
        where = f"{self.namespace}/{self.name}" if self.namespace else self.name
        return f"{self.kind} {where}"


@dataclass(frozen=True)
class Workload:
    """One Deployment or StatefulSet the previous operator created for an operand."""

    kind: str
    namespace: str
    name: str
    uid: str = ""
    desired: int = 1
    ready: int = 0
    images: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return f"{self.kind} {self.namespace}/{self.name}"

    @property
    def healthy(self) -> bool:
        return self.ready >= self.desired


def describe_resource(item: dict[str, Any], namespace: str = "") -> Resource:
    """A custom resource as the snapshot records it, from kubectl JSON or a client dict."""
    metadata = _metadata(item)
    status = item.get("status") or {}
    return Resource(
        name=str(metadata.get("name") or ""),
        namespace=str(metadata.get("namespace") or namespace),
        kind=str(item.get("kind") or ""),
        api_version=str(item.get("apiVersion") or ""),
        uid=str(metadata.get("uid") or ""),
        generation=_int(metadata.get("generation")),
        observed_generation=_int(status.get("observedGeneration")),
        conditions=_conditions(item),
        spec=spec_leaves(item.get("spec")),
    )


def describe_workload(item: dict[str, Any], kind: str = "", namespace: str = "") -> Workload:
    """A Deployment or StatefulSet as the snapshot records it, from either source.

    `kind` and `namespace` are the fallbacks for a caller that listed objects by kind and
    namespace and was handed items without those fields filled in.
    """
    metadata = _metadata(item)
    spec = item.get("spec") or {}
    status = item.get("status") or {}
    template = (spec.get("template") or {}).get("spec") or {}
    containers = template.get("containers") or []
    return Workload(
        kind=kind or str(item.get("kind") or ""),
        namespace=str(metadata.get("namespace") or namespace),
        name=str(metadata.get("name") or ""),
        uid=str(metadata.get("uid") or ""),
        desired=_counted(spec.get("replicas"), 1),
        ready=_counted(status.get("readyReplicas"), 0),
        images=tuple(str(container.get("image")) for container in containers if isinstance(container, dict)),
    )


def resource_regressions(was: Resource, current: Resource | None) -> list[str]:
    """What the upgrade lost from one custom resource, or [] when nothing regressed.

    `current` is None when the object is no longer on the cluster at all.
    """
    if current is None:
        return [f"{was.key} is gone"]
    problems: list[str] = []
    if was.uid and current.uid and was.uid != current.uid:
        problems.append(f"{was.key} was recreated: uid {was.uid} -> {current.uid}")
    for name, status in sorted(was.conditions.items()):
        now = current.conditions.get(name)
        if name in BAD_WHEN_TRUE:
            # `Degraded=False` is the healthy state, so the regression is the other way round.
            if status != TRUE_CONDITION and now == TRUE_CONDITION:
                problems.append(f"{was.key} condition {name} was {status}, now {TRUE_CONDITION}")
            continue
        if status != TRUE_CONDITION:
            # A condition that was already False is the cluster's state, not the upgrade's
            # doing: Kind never gives a TrustyAIService the Route it wants.
            continue
        if now != TRUE_CONDITION:
            problems.append(f"{was.key} condition {name} was {TRUE_CONDITION}, now {now or 'absent'}")
    # A bad condition the previous resource never reported is a regression too: the loop
    # above only reads what the snapshot held, so `Error=True` appearing on an object that
    # had no Error condition would otherwise pass unnoticed. A good condition turning up
    # is new behaviour, not a loss, so only the bad-when-true names are checked.
    for name in sorted(set(current.conditions) - set(was.conditions)):
        if name in BAD_WHEN_TRUE and current.conditions[name] == TRUE_CONDITION:
            problems.append(f"{was.key} condition {name} was absent, now {TRUE_CONDITION}")
    for path in sorted(set(was.spec) - set(current.spec)):
        problems.append(f"{was.key} lost {path}")
    return problems


def workload_regressions(was: Workload, current: Workload | None) -> list[str]:
    """What the upgrade lost from one operand workload, or [] when nothing regressed.

    The pod names and the object's uid are not compared: a rollout replaces the pods by
    design, and an operator that recreates a Deployment while keeping it rolled out has
    kept the workload. A ready replica that disappeared is the signal.
    """
    if current is None:
        return [f"{was.key} is gone"]
    if current.ready < was.ready:
        return [f"{was.key} had {was.ready}/{was.desired} ready replica(s), now {current.ready}/{current.desired}"]
    return []


@dataclass(frozen=True)
class Snapshot:
    """What the cluster ran and held before the upgrade, as the survival checks read it."""

    captured_at: str = ""
    tag: str = ""
    context: str = ""
    namespace: str = ""
    #: The images the upgrade applied, by operator Deployment name. Recorded with the
    #: before-state so a later `--section upgrade` compares against what was deployed
    #: rather than against whatever TAG or the image record says by then.
    targets: dict[str, str] = field(default_factory=dict)
    operators: tuple[Operator, ...] = ()
    resources: tuple[Resource, ...] = ()
    workloads: tuple[Workload, ...] = ()
    # namespace -> how many pods it had. The names change on every rollout, so the count
    # is the part of a pod set that means anything after an upgrade.
    pods: dict[str, int] = field(default_factory=dict)

    def operator(self, name: str) -> Operator | None:
        """The named operator as it ran before the upgrade, or None when it was not there."""
        for operator in self.operators:
            if operator.name == name:
                return operator
        return None

    def operator_images(self) -> dict[str, str]:
        return {operator.name: operator.image for operator in self.operators}

    def target(self, name: str) -> str | None:
        """The image the upgrade applied for the named operator, if it recorded one."""
        return self.targets.get(name) or None

    def resource(self, key: str) -> Resource | None:
        return next((resource for resource in self.resources if resource.key == key), None)

    def workload(self, key: str) -> Workload | None:
        return next((workload for workload in self.workloads if workload.key == key), None)

    def pods_in(self, namespace: str) -> int:
        return self.pods.get(namespace, 0)

    def to_json(self) -> dict[str, Any]:
        return {
            "captured_at": self.captured_at,
            "tag": self.tag,
            "context": self.context,
            "namespace": self.namespace,
            "targets": dict(sorted(self.targets.items())),
            "operators": [
                {"name": operator.name, "image": operator.image, "uid": operator.uid} for operator in self.operators
            ],
            "resources": [
                {
                    "name": resource.name,
                    "namespace": resource.namespace,
                    "kind": resource.kind,
                    "api_version": resource.api_version,
                    "uid": resource.uid,
                    "generation": resource.generation,
                    "observed_generation": resource.observed_generation,
                    "conditions": dict(sorted(resource.conditions.items())),
                    "spec": dict(sorted(resource.spec.items())),
                }
                for resource in self.resources
            ],
            "workloads": [
                {
                    "kind": workload.kind,
                    "namespace": workload.namespace,
                    "name": workload.name,
                    "uid": workload.uid,
                    "desired": workload.desired,
                    "ready": workload.ready,
                    "images": list(workload.images),
                }
                for workload in self.workloads
            ],
            "pods": dict(sorted(self.pods.items())),
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Snapshot:
        """Build a snapshot from what `to_json` wrote, tolerating a field that is absent."""
        return cls(
            captured_at=str(payload.get("captured_at") or ""),
            tag=str(payload.get("tag") or ""),
            context=str(payload.get("context") or ""),
            namespace=str(payload.get("namespace") or ""),
            targets={str(name): str(image) for name, image in (payload.get("targets") or {}).items()},
            operators=tuple(
                Operator(
                    name=str(item.get("name") or ""),
                    image=str(item.get("image") or ""),
                    uid=str(item.get("uid") or ""),
                )
                for item in payload.get("operators") or []
            ),
            resources=tuple(
                Resource(
                    name=str(item.get("name") or ""),
                    namespace=str(item.get("namespace") or ""),
                    kind=str(item.get("kind") or ""),
                    api_version=str(item.get("api_version") or ""),
                    uid=str(item.get("uid") or ""),
                    generation=_int(item.get("generation")),
                    observed_generation=_int(item.get("observed_generation")),
                    conditions={str(name): str(status) for name, status in (item.get("conditions") or {}).items()},
                    spec={str(path): str(value) for path, value in (item.get("spec") or {}).items()},
                )
                for item in payload.get("resources") or []
            ),
            workloads=tuple(
                Workload(
                    kind=str(item.get("kind") or ""),
                    namespace=str(item.get("namespace") or ""),
                    name=str(item.get("name") or ""),
                    uid=str(item.get("uid") or ""),
                    desired=_counted(item.get("desired"), 1),
                    ready=_counted(item.get("ready"), 0),
                    images=tuple(str(image) for image in item.get("images") or []),
                )
                for item in payload.get("workloads") or []
            ),
            pods={str(namespace): int(count) for namespace, count in (payload.get("pods") or {}).items()},
        )

    @classmethod
    def load(cls, path: pathlib.Path | None = None) -> Snapshot | None:
        """Read the snapshot at `path`, or None when no seed run has written one.

        A file that is there but is not a readable snapshot - unreadable, truncated, or not
        a JSON object - is an input error rather than the same as no snapshot, and raises
        SnapshotError: the survival checks would otherwise skip and the run would report
        success without comparing anything.
        """
        location = path or snapshot_file()
        try:
            text = location.read_text()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SnapshotError(f"the upgrade snapshot at {location} cannot be read: {exc}") from exc
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SnapshotError(f"the upgrade snapshot at {location} is not valid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise SnapshotError(f"the upgrade snapshot at {location} is not a JSON object, so it is not a snapshot")
        return cls.from_json(payload)

    def write(self, path: pathlib.Path | None = None) -> pathlib.Path:
        """Write the snapshot where the survival checks read it, and return the path."""
        location = path or snapshot_file()
        location.parent.mkdir(parents=True, exist_ok=True)
        location.write_text(json.dumps(self.to_json(), indent=2, sort_keys=False) + "\n")
        return location


def regressions(before: Snapshot, after: Snapshot) -> list[str]:
    """Everything the upgrade lost, in one list: the verdict over two snapshots."""
    resources = {resource.key: resource for resource in after.resources}
    workloads = {workload.key: workload for workload in after.workloads}
    problems: list[str] = []
    for was in before.resources:
        problems.extend(resource_regressions(was, resources.get(was.key)))
    for was in before.workloads:
        problems.extend(workload_regressions(was, workloads.get(was.key)))
    return problems


def load_snapshot() -> Snapshot | None:
    """The snapshot this run should compare against, or None when it is not an upgrade run."""
    return Snapshot.load(snapshot_file())


__all__ = [
    "BAD_WHEN_TRUE",
    "DEFAULT_SNAPSHOT",
    "Operator",
    "REPO_ROOT",
    "Resource",
    "SEED_MARKER",
    "SNAPSHOT_VAR",
    "SURVIVAL_MARKER",
    "Snapshot",
    "SnapshotError",
    "TRUE_CONDITION",
    "UPGRADE_MARKER",
    "Workload",
    "describe_resource",
    "describe_workload",
    "load_snapshot",
    "regressions",
    "resource_regressions",
    "snapshot_file",
    "spec_leaves",
    "workload_regressions",
]
