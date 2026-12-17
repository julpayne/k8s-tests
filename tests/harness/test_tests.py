"""The pytest selections the sections and `--select` produce."""

from __future__ import annotations

import pytest

from harness import tests
from harness.config import Settings
from harness.shell import HarnessError


@pytest.mark.parametrize(
    ("section", "marker"),
    [
        ("standard", "not adapters and not image_pull_grace and not nemo and not upgrade_survival"),
        ("all", None),
        ("adapters", "adapters"),
        ("adapters-atif", "atif"),
        ("adapters-mteb", "mteb"),
        ("adapters-pyrit", "pyrit"),
        ("evalhub", "evalhub and not adapters and not image_pull_grace"),
        ("image-pull-grace", "image_pull_grace"),
        ("generation", "evalhub and generation"),
        ("isvc-free", "isvc_free"),
        ("lmeval", "lmeval"),
        ("tas-payload", "tas_payload"),
        ("upgrade-seed", "upgrade_seed"),
        ("upgrade", "upgrade or upgrade_survival"),
    ],
)
def test_each_section_names_its_marker(section, marker):
    assert tests.section_marker(section, Settings()) == marker


def test_an_unknown_section_is_an_error():
    with pytest.raises(HarnessError, match="unknown section"):
        tests.section_marker("everything", Settings())


def test_the_standard_section_writes_the_main_report():
    arguments, report = tests.pytest_arguments(Settings(), section="standard", marker=None, select=(), report=None)
    assert report == Settings().report_path
    expected = "not adapters and not image_pull_grace and not nemo and not upgrade_survival"
    assert "-m" in arguments and expected in arguments
    assert f"--html={Settings().report_path}" in arguments
    assert "--self-contained-html" in arguments


def test_the_adapters_section_writes_its_own_report():
    _, report = tests.pytest_arguments(Settings(), section="adapters", marker=None, select=(), report=None)
    assert report == Settings().adapters_report_path


def test_the_adapter_flags_cover_the_adapter_sections():
    """Every `adapters-<name>` section is an `--adapter-<name>` flag, and nothing else is."""
    sections = tests.adapter_sections()
    assert sections["mteb"] == "adapters-mteb"
    assert sections["atif"] == "adapters-atif"
    assert sections["pyrit"] == "adapters-pyrit"
    assert set(sections.values()) <= set(tests.SECTIONS)
    assert not [section for section in sections.values() if not section.startswith("adapters-")]


def test_the_mteb_section_writes_its_own_report():
    _, report = tests.pytest_arguments(Settings(), section="adapters-mteb", marker=None, select=(), report=None)
    assert report == Settings().adapters_mteb_report_path


def test_the_pyrit_section_writes_its_own_report():
    _, report = tests.pytest_arguments(Settings(), section="adapters-pyrit", marker=None, select=(), report=None)
    assert report == Settings().adapters_pyrit_report_path


def test_the_upgrade_section_writes_its_own_report():
    """An upgrade run's report does not overwrite the one a standard run leaves."""
    arguments, report = tests.pytest_arguments(Settings(), section="upgrade", marker=None, select=(), report=None)
    assert report == Settings().upgrade_report_path
    assert "upgrade or upgrade_survival" in arguments


def test_the_seed_section_writes_its_own_report():
    """The operands an upgrade compares against are seeded into a report of their own."""
    arguments, report = tests.pytest_arguments(Settings(), section="upgrade-seed", marker=None, select=(), report=None)
    assert report == Settings().upgrade_seed_report_path
    assert "upgrade_seed" in arguments


def test_the_seed_section_keeps_what_it_creates(monkeypatch):
    """A seed run that deleted its operands would leave the upgrade with nothing to compare."""
    exported: list[bool] = []

    def fake_run(arguments, **kwargs):
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(tests, "run", fake_run)
    monkeypatch.setattr(Settings, "export", lambda self: exported.append(self.keep_resources))

    result = tests.run_tests(
        Settings(), section="upgrade-seed", marker=None, select=(), report=None, keep_resources=False
    )

    assert result == 0
    assert exported == [True]


def test_the_upgrade_section_compares_against_the_recorded_images(tmp_path):
    """After a rebuild, or on a host whose TAG moved on, the snapshot is the only truth."""
    from utilities.upgrade import Operator, Snapshot

    path = tmp_path / "upgrade-before.json"
    Snapshot(
        tag="upgrade-abc1234",
        targets={
            "trustyai-service-operator-controller-manager": "localhost/trustyai-service-operator:upgrade-abc1234",
            "trustyai-operator-module-controller-manager": "localhost/trustyai-operator-module:upgrade-abc1234",
        },
        operators=(Operator(name="trustyai-service-operator-controller-manager", image="localhost/op:dev"),),
    ).write(path)

    settings = tests.settings_for_upgrade(Settings(upgrade_snapshot_file=str(path), tag="dev"))

    assert settings.workload_img == "localhost/trustyai-service-operator:upgrade-abc1234"
    assert settings.module_img == "localhost/trustyai-operator-module:upgrade-abc1234"


def test_the_upgrade_section_without_a_snapshot_keeps_the_environment(tmp_path):
    settings = Settings(upgrade_snapshot_file=str(tmp_path / "absent.json"), tag="dev")

    assert tests.settings_for_upgrade(settings) == settings


def test_the_upgrade_section_refuses_an_unreadable_snapshot(tmp_path):
    """A record that cannot be parsed must fail the run, not quietly skip the comparison."""
    from utilities.upgrade import SnapshotError

    path = tmp_path / "upgrade-before.json"
    path.write_text("{truncated")

    with pytest.raises(HarnessError, match="not valid JSON"):
        tests.settings_for_upgrade(Settings(upgrade_snapshot_file=str(path), tag="dev"))


def test_a_report_named_outright_wins():
    _, report = tests.pytest_arguments(
        Settings(), section="adapters", marker=None, select=(), report="/tmp/somewhere.html"
    )
    assert str(report) == "/tmp/somewhere.html"


def test_select_bypasses_the_section_marker():
    arguments, _ = tests.pytest_arguments(
        Settings(), section="standard", marker=None, select=("-m generation",), report=None
    )
    assert "not adapters" not in arguments
    # The only -m left is the interpreter's `-m pytest`.
    assert arguments.count("-m") == 2


def test_an_explicit_marker_applies_to_a_selection():
    arguments, _ = tests.pytest_arguments(
        Settings(), section="standard", marker="benchmark", select=("tests/evalhub",), report=None
    )
    assert "benchmark" in arguments
    assert "not adapters" not in arguments


def test_a_selection_path_is_resolved_inside_the_suite():
    arguments, _ = tests.pytest_arguments(
        Settings(), section="standard", marker=None, select=("tests/evalhub/test_evalhub.py::test_health",), report=None
    )
    named = [argument for argument in arguments if argument.endswith("::test_health")]
    assert named and named[0].startswith(str(tests.resources.tests_root()))


def test_pytest_args_are_split_and_appended():
    arguments, _ = tests.pytest_arguments(
        Settings(pytest_args="-x -k tenant"), section="all", marker=None, select=(), report=None
    )
    assert ["-x", "-k", "tenant"] == arguments[arguments.index("-x") :][:3]


def test_the_suite_and_its_configuration_are_named_outright():
    root = tests.resources.tests_root()
    arguments, _ = tests.pytest_arguments(Settings(), section="all", marker=None, select=(), report=None)
    assert str(root) in arguments
    assert "-c" in arguments
    assert str(tests.resources.pytest_config()) in arguments


def test_an_empty_select_is_an_error():
    with pytest.raises(HarnessError, match="must name a pytest selection"):
        tests.pytest_arguments(Settings(), section="all", marker=None, select=("   ",), report=None)


# --- the image record `deploy` stamps, read back by `test` ---------------------------


def stamped_record(tmp_path, lines: dict[str, str]):
    """An image record as `deploy` leaves it: the images it brought up, and the marker."""
    path = tmp_path / "images.env"
    marker = "# Written by k8s-tests deploy"
    path.write_text("\n".join([marker, *(f"{key}={value}" for key, value in lines.items())]) + "\n")
    return path


def test_a_deployed_record_supplies_the_adapter_image_once(tmp_path):
    """`up --atif-img X` then `test` needs no second flag: the record says what was deployed."""
    path = stamped_record(tmp_path, {"ATIF_IMG": "localhost/evalhub/community-atif:dev"})
    settings = tests.settings_for_run(Settings(images_env_file=str(path)))
    assert settings.atif_img == "localhost/evalhub/community-atif:dev"


def test_a_deployed_record_supplies_the_mteb_image_too(tmp_path):
    """`up --mteb-img X` then `test --section adapters-mteb` verifies the image it built."""
    path = stamped_record(tmp_path, {"MTEB_IMG": "localhost/evalhub/community-mteb:dev"})
    settings = tests.settings_for_run(Settings(images_env_file=str(path)))
    assert settings.mteb_img == "localhost/evalhub/community-mteb:dev"


def test_a_deployed_record_supplies_the_pyrit_image_too(tmp_path):
    """`up --pyrit-img X` then `test --section adapters-pyrit` verifies the image it built."""
    path = stamped_record(tmp_path, {"PYRIT_IMG": "localhost/evalhub/community-pyrit:dev"})
    settings = tests.settings_for_run(Settings(images_env_file=str(path)))
    assert settings.pyrit_img == "localhost/evalhub/community-pyrit:dev"


def test_an_explicit_image_still_wins_over_the_record(tmp_path):
    path = stamped_record(tmp_path, {"ATIF_IMG": "localhost/evalhub/community-atif:dev"})
    named = Settings(
        images_env_file=str(path),
        atif_img="quay.io/evalhub/community-atif:v1.1.0-alpha.1",
        explicit=frozenset({"atif_img"}),
    )
    assert tests.settings_for_run(named).atif_img == "quay.io/evalhub/community-atif:v1.1.0-alpha.1"


def test_a_build_only_record_is_not_trusted(tmp_path):
    """An unstamped record describes a build that was never deployed, so it fills nothing."""
    path = tmp_path / "images.env"
    path.write_text("ATIF_IMG=localhost/evalhub/community-atif:dev\n")
    assert tests.settings_for_run(Settings(images_env_file=str(path))).atif_img == ""
