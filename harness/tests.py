"""The pytest selections: one command for the sections the make targets named.

Selection has two axes: a directory names a component (tests/evalhub), a marker names a
section within it (evalhub, benchmark, adapters, generation). `--select` takes any pytest
selection, so a section, a directory, a node id or -k all work. An adapter with a section
of its own is also reachable by name - `--adapter-mteb` is `--section adapters-mteb` -
which is generated from `SECTIONS` by `adapter_sections`. Three sections are their
own because a full run of them is slow: the adapter checks each submit a real benchmark
that takes minutes, the image-pull-grace check waits out the operator's ten-minute
image-pull grace, and the isvc-free checks restart both operators to prove they start
with no serving API. `tas-payload` is the other side of that one - it installs the
serving API and runs after `isvc-free`, in the order the report keeps.
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

import click

from harness import resources
from harness.config import Settings, is_deployed_record, record_values
from harness.shell import HarnessError, info, run
from utilities.trustyai import MODULE_OPERATOR_DEPLOYMENT, WORKLOAD_OPERATOR_DEPLOYMENT
from utilities.upgrade import (
    SEED_MARKER,
    SURVIVAL_MARKER,
    UPGRADE_MARKER,
    Snapshot,
    SnapshotError,
)

SECTIONS = (
    "standard",
    "all",
    "adapters",
    "adapters-atif",
    "adapters-lmeval",
    "adapters-mteb",
    "adapters-pyrit",
    "evalhub",
    "image-pull-grace",
    "generation",
    "isvc-free",
    "lmeval",
    "nemo",
    "tas-payload",
    "upgrade-seed",
    "upgrade",
)

# The section that leaves operands behind for an upgrade to compare against. It names
# them, so it keeps them whether or not the caller remembered `--keep-resources`.
SEED_SECTION = "upgrade-seed"

# The section that compares the cluster against what the seed run left behind.
UPGRADE_SECTION = "upgrade"

# The operator Deployment each image setting describes, for reading a recorded upgrade back.
OPERATOR_IMAGE_FIELDS = {
    WORKLOAD_OPERATOR_DEPLOYMENT: "workload_img",
    MODULE_OPERATOR_DEPLOYMENT: "module_img",
}

# The prefix an adapter's own section carries: `adapters-mteb` is the MTEB adapter's.
ADAPTER_SECTION_PREFIX = "adapters-"


def adapter_sections() -> dict[str, str]:
    """The adapters that have a section of their own, and the section each one runs.

    `--adapter-<name>` is the short spelling of `--section <section>`, and it is generated
    from this mapping, so a section added here gets its flag without a second table to keep
    in step. An adapter without a section (CLEAR, RAGAS, ...) has no flag: there is no
    check for it to select yet.
    """
    return {
        section[len(ADAPTER_SECTION_PREFIX) :]: section
        for section in SECTIONS
        if section.startswith(ADAPTER_SECTION_PREFIX)
    }


def section_marker(section: str, settings: Settings) -> str | None:
    """The marker expression a section runs, or None for no restriction."""
    adapters = settings.adapters_marker
    match section:
        case "standard":
            # The NeMo section pulls the operator's server image, about 2.7 GB, so it runs as a section of
            # its own, like the grace case, and the default run does not pay for that pull. The survival
            # checks need the snapshot a seed run writes; a standard run has nothing for them to compare,
            # so they are not collected at all.
            return f"not {adapters} and not image_pull_grace and not nemo and not {SURVIVAL_MARKER}"
        case "all":
            return None
        case "adapters":
            # Every adapter check, ATIF included: a section named for the adapters that
            # silently dropped one would make `-k <adapter>` - the way every other adapter
            # is narrowed - collect nothing for it. The ATIF checks are the slow ones, so a
            # run that wants the others pays for `-k 'not atif'`, and `adapters-atif` remains
            # the way to run that block alone into its own report.
            return adapters
        case "adapters-atif":
            # The ATIF checks deploy MLflow and a judge, and each job is minutes of a
            # Kind cluster's time, so they are never part of the default run either.
            # The marker is `atif`: `-m` reads a hyphen as subtraction.
            return "atif"
        case "adapters-lmeval":
            # The lm-eval checks pull the contrib adapter image and fetch the benchmark
            # dataset and a tokenizer from the Hub, so a cold job is minutes of a Kind
            # cluster's time; `lm_eval` is the marker, for the same reason as `atif` (a
            # hyphen would read as subtraction, and `lmeval` is already the LMEvalJob
            # section's marker, which is a different component).
            return "lm_eval"
        case "adapters-mteb":
            # The MTEB checks pull a large adapter image and download an embedding model
            # and a dataset from the Hub, so they are minutes of a Kind cluster's time
            # and need egress; `mteb` is the marker, for the same reason as `atif`.
            return "mteb"
        case "adapters-pyrit":
            # The PyRIT checks pull a large adapter image, open egress for dataset
            # loading, and run a short pyrit_scan against the emulator, so they are
            # minutes of a Kind cluster's time; `pyrit` is the marker, for the same
            # reason as `atif` and `mteb`.
            return "pyrit"
        case "evalhub":
            return f"evalhub and not {adapters} and not image_pull_grace"
        case "image-pull-grace":
            # The grace case waits out the operator's ten-minute image-pull grace,
            # so it is never part of the default run either.
            return "image_pull_grace"
        case "generation":
            return "evalhub and generation"
        case "isvc-free":
            return "isvc_free"
        case "tas-payload":
            return "tas_payload"
        case "lmeval":
            return "lmeval"
        case "nemo":
            return "nemo"
        case "upgrade-seed":
            # The checks whose operands an upgrade has to keep. They are ordinary checks
            # too, so they also run in a standard run, under their component's marker.
            return SEED_MARKER
        case "upgrade":
            # The checks about the operator itself, which are worth running before and
            # after, plus the comparison against what the seed run recorded.
            return f"{UPGRADE_MARKER} or {SURVIVAL_MARKER}"
    raise HarnessError(f"unknown section {section!r}; choose one of {', '.join(SECTIONS)}")


def pytest_arguments(
    settings: Settings,
    *,
    section: str,
    marker: str | None,
    select: tuple[str, ...],
    report: str | None,
    chaos: bool = False,
) -> tuple[list[str], Path]:
    """The pytest command line for a selection, and the report it writes."""
    tokens = [token for value in select for token in shlex.split(value)]
    if select and not tokens:
        raise HarnessError(
            "--select must name a pytest selection, for example --select '-m generation' or --select tests/evalhub"
        )
    # --select names its own selection, so the section marker would narrow it behind the
    # caller's back; an explicit --marker still applies.
    expression = marker or (None if tokens or chaos else section_marker(section, settings))
    section_report = {
        "adapters": settings.adapters_report_file,
        "adapters-atif": settings.adapters_atif_report_file,
        "adapters-lmeval": settings.adapters_lmeval_report_file,
        "adapters-mteb": settings.adapters_mteb_report_file,
        "adapters-pyrit": settings.adapters_pyrit_report_file,
        "upgrade-seed": settings.upgrade_seed_report_file,
        "upgrade": settings.upgrade_report_file,
    }
    target = Path(report or (section_report.get(section) if not tokens else None) or settings.report_file)

    root = resources.tests_root()
    arguments = [sys.executable, "-m", "pytest", *(_inside(root, token) for token in tokens)]
    if not any(_names_the_suite(token) for token in tokens):
        arguments.append(str(root))
    if expression:
        arguments += ["-m", expression]
    if chaos:
        arguments.append("--chaos")
    arguments += shlex.split(settings.pytest_args)
    arguments += [f"--html={target}", "--self-contained-html"]
    # Named outright, so a pyproject.toml in the caller's directory cannot decide the
    # markers, addopts or rootdir of someone else's suite.
    arguments += ["-c", str(resources.pytest_config())]
    if resources.from_package():
        # Nothing is written into the installed copy.
        arguments += ["-p", "no:cacheprovider"]
    return arguments, target


def _names_the_suite(token: str) -> bool:
    return token == resources.TESTS or token.startswith(f"{resources.TESTS}/")


def _inside(root: Path, token: str) -> str:
    """A pytest argument, with a `tests/...` path resolved inside this run's suite."""
    if not _names_the_suite(token):
        return token
    if token == resources.TESTS:
        return str(root)
    return str(root / token[len(resources.TESTS) + 1 :])


def settings_for_run(settings: Settings) -> Settings:
    """The settings a run collects with, taking images from the record this deployment stamped.

    `up --atif-img X` names an adapter image once: `deploy` records what it brought up, and
    a later `test` reads it back here, so the section verifies the image the build produced
    without being told it again. An image the caller names explicitly still wins - the
    record fills gaps, it does not overrule the command line.
    """
    path = settings.images_env_path
    if is_deployed_record(path):
        return settings.with_image_record(record_values(path))
    return settings


def settings_for_upgrade(settings: Settings) -> Settings:
    """The images the upgrade deployed, so the comparison does not depend on the environment.

    `k8s-tests upgrade` records the images it applied beside the before-state. A later
    `--section upgrade` - after a rebuild, or on a host whose TAG has moved on - would
    otherwise compare the cluster against images this run never built.
    """
    state = _load_snapshot_for_comparison(settings.upgrade_snapshot_path)
    if state is None:
        return settings
    updates = {field: target for name, field in OPERATOR_IMAGE_FIELDS.items() if (target := state.target(name))}
    if not updates:
        return settings
    recorded = ", ".join(f"{name}={image}" for name, image in updates.items())
    info(f"comparing against the images the upgrade recorded: {recorded}")
    return settings.with_updates(**updates)


def _load_snapshot_for_comparison(path: Path) -> Snapshot | None:
    """The snapshot to compare against, refusing the run when the record is unreadable.

    A missing snapshot is a plain run; one that is there but cannot be parsed is an input
    error the caller has to see rather than a comparison that quietly never happens.
    """
    try:
        return Snapshot.load(path)
    except SnapshotError as exc:
        raise HarnessError(str(exc)) from exc


def run_tests(
    settings: Settings,
    *,
    section: str,
    marker: str | None,
    select: tuple[str, ...],
    report: str | None,
    keep_resources: bool,
    chaos: bool = False,
) -> int:
    """Run the selection, leave the resources when asked, and say where the report went."""
    settings = settings_for_run(settings)
    if section == UPGRADE_SECTION:
        settings = settings_for_upgrade(settings)
    arguments, target = pytest_arguments(
        settings, section=section, marker=marker, select=select, report=report, chaos=chaos
    )
    if section == SEED_SECTION and not keep_resources:
        # The operands this section creates are the whole point of it: a seed run that
        # deleted them at the end would leave an upgrade with nothing to compare.
        click.echo("==> keeping the operands this seed run creates: the upgrade checks compare against them")
        keep_resources = True
    settings.with_updates(keep_resources=keep_resources).export()
    result = run(arguments, check=False)
    click.echo(f"HTML report: {target.resolve()}")
    return result.returncode


__all__ = [
    "OPERATOR_IMAGE_FIELDS",
    "SECTIONS",
    "SEED_SECTION",
    "UPGRADE_SECTION",
    "pytest_arguments",
    "run_tests",
    "section_marker",
    "settings_for_run",
    "settings_for_upgrade",
]
