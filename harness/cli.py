"""The command line: the harness commands, one subcommand per step.

Every setting is an option and an environment variable of the same name, so
`OPERATOR_REPO=... k8s-tests up` and `k8s-tests up --operator-repo ...` are the same run,
and the checks still read the values from the environment.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import click

from harness import cluster as cluster_ops
from harness import deploy as deploy_ops
from harness import images as image_ops
from harness import openshell as openshell_ops
from harness import resources
from harness import summary as summary_ops
from harness import tests as test_ops
from harness import upgrade as upgrade_ops
from harness.config import KEEP_RESOURCES_VAR, ROOT_VAR, SETTINGS, Setting, Settings, repository_root
from harness.shell import HarnessError, info, run

PROG_NAME = "k8s-tests"

EPILOG = """\
Settings are read from the environment too; --help shows the variable for each.
The harness stops at the operators: `up` leaves the stack running and `test` creates
the operands it checks. Relative paths resolve from the directory the command runs in.
An upgrade run is `up` from the previous checkout, `test --section upgrade-seed`, and then
`test --upgrade --operator-repo <new checkout>`, which replaces the operators in place
and runs the checks marked upgrade.
"""

# The settings whose value is a filesystem path, and how each one completes.
PATH_KINDS: dict[str, dict[str, bool]] = {
    "dir": {"exists": False, "file_okay": False, "dir_okay": True},
    "file": {"exists": False, "file_okay": True, "dir_okay": False},
}


class UnlistedOption(click.Option):
    """An option a command accepts without advertising it: it completes, it does not print."""

    def get_help_record(self, ctx: click.Context) -> tuple[str, str] | None:
        return None


def complete_var(prog_name: str = PROG_NAME) -> str:
    return f"_{prog_name.replace('-', '_').replace('.', '_')}_COMPLETE".upper()


def _setting_param(setting: Setting, *, hidden: bool = False) -> click.Option:
    """One command-line option for one declared setting.

    The group's copy reads the environment variable; a command's copy deliberately does
    not, because the group has already exported what it resolved and a command that read
    the variable again would see its own run's values as defaults.
    """
    kwargs: dict[str, object] = {"help": setting.help}
    if setting.kind in PATH_KINDS:
        kwargs["type"] = click.Path(**PATH_KINDS[setting.kind])
    elif setting.kind == "choice":
        kwargs["type"] = click.Choice(setting.choices)
    factory: type[click.Option] = click.Option
    if setting.kind == "flag":
        kwargs["is_flag"] = True
    if hidden:
        kwargs["default"] = None
        factory = UnlistedOption
    else:
        kwargs.update(envvar=setting.envvar, show_envvar=True)
        if setting.kind == "choice":
            kwargs.update(default=None)
        elif setting.kind == "flag":
            kwargs.update(default=False)
        else:
            kwargs.update(default=setting.default or None, show_default=bool(setting.default))
    return factory([setting.option], **kwargs)


def _setting_params(hidden: bool = False) -> list[click.Option]:
    return [_setting_param(setting, hidden=hidden) for setting in SETTINGS]


def adapter_flags() -> dict[str, str]:
    """The `--adapter-<name>` parameters, keyed by the name click gives them, with their section."""
    return {f"adapter_{name.replace('-', '_')}": section for name, section in test_ops.adapter_sections().items()}


def _adapter_params() -> list[click.Option]:
    """One `--adapter-<name>` flag per adapter that has a section of its own.

    The flag is the short spelling of the section: `--adapter-mteb` runs what
    `--section adapters-mteb` runs, into the same report, so neither spelling can drift
    from the other.
    """
    return [
        click.Option(
            [f"--adapter-{name}"],
            is_flag=True,
            default=False,
            help=f"run only the {name} adapter, the same as --section {section}",
        )
        for name, section in test_ops.adapter_sections().items()
    ]


def section_for(section: str | None, adapter: dict[str, bool], *, upgrade: bool = False) -> str:
    """The section a `test` run asked for, from `--section` or an `--adapter-<name>` flag.

    One adapter per run: two of them would need a marker expression and a report the two
    sections do not share, which is what `--section adapters` is for. `--upgrade` moves the
    default to the upgrade section, because a run that replaces the operator is comparing
    against what the previous one left, not checking a fresh install.
    """
    chosen = [
        (f"--adapter-{name}", chosen_section)
        for name, chosen_section in test_ops.adapter_sections().items()
        if adapter.get(f"adapter_{name.replace('-', '_')}")
    ]
    if len(chosen) > 1:
        flags = ", ".join(flag for flag, _ in chosen)
        raise click.UsageError(f"{flags} name more than one adapter; run one at a time, or use --section adapters")
    if chosen and section:
        raise click.UsageError("--adapter-<name> already picks the section; drop --section")
    if chosen:
        return chosen[0][1]
    return section or ("upgrade" if upgrade else "standard")


class SettingsCommand(click.Command):
    """A command that takes the settings too, so a flag works on either side of its name."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.params = [*self.params, *_setting_params(hidden=True)]

    def invoke(self, ctx: click.Context) -> object:
        overrides = {setting.field: ctx.params.pop(setting.field, None) for setting in SETTINGS}
        given = {name: value for name, value in overrides.items() if value is not None}
        root = ctx.find_root()
        current = root.obj if isinstance(root.obj, Settings) else Settings()
        merged = current.with_updates(**given) if given else current
        root.obj = ctx.obj = merged
        merged.export()
        return super().invoke(ctx)


class HarnessGroup(click.Group):
    command_class = SettingsCommand


def _drop_empty_environment() -> None:
    """Treat an empty variable as unset rather than as a value."""
    for setting in SETTINGS:
        if setting.envvar in os.environ and not os.environ[setting.envvar].strip():
            del os.environ[setting.envvar]
    if not os.environ.get(KEEP_RESOURCES_VAR, "").strip():
        os.environ.pop(KEEP_RESOURCES_VAR, None)


@click.group(
    cls=HarnessGroup,
    context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 110},
    epilog=EPILOG,
    params=_setting_params(),
)
@click.option("-v", "--verbose", count=True, help="log the shell commands the harness runs")
@click.pass_context
def cli(ctx: click.Context, verbose: int, **params: object) -> None:
    """Kind harness and Kubernetes-level checks for the TrustyAI components.

    `up` creates a Kind cluster, builds the operator images from a checkout, loads them,
    deploys the stack and waits for it. `test` creates the operands and checks them, and
    `upgrade` puts another checkout on the stack `up` deployed, so the checks marked
    upgrade can prove what the previous operator created survived.
    """
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format="==> %(message)s", stream=sys.stderr)
    settings = Settings.from_params(params)
    settings.export()
    ctx.obj = settings
    if verbose:
        click.echo(f"==> reading {resources.describe()}", err=True)


@cli.command()
@click.pass_obj
def cluster(settings: Settings) -> None:
    """Create the Kind cluster (idempotent), and wait for its nodes."""
    cluster_ops.create(settings)


@cli.command()
@click.pass_obj
def down(settings: Settings) -> None:
    """Delete the Kind cluster."""
    cluster_ops.delete(settings)


@cli.command("check-operator-repo")
@click.pass_obj
def check_operator_repo(settings: Settings) -> None:
    """Check OPERATOR_REPO looks like a trustyai-service-operator checkout."""
    image_ops.check_operator_repo(settings)


@cli.command()
@click.pass_obj
def images(settings: Settings) -> None:
    """Build the operator images from OPERATOR_REPO, and any adapter image this run names."""
    image_ops.build_load_path_images(settings)


@cli.command("images-all")
@click.pass_obj
def images_all(settings: Settings) -> None:
    """Build every source image and push it to the local registry."""
    image_ops.images_all(settings)


@cli.command()
@click.pass_obj
def load(settings: Settings) -> None:
    """Load the built operator images into the Kind cluster."""
    image_ops.load(settings)


@cli.command()
@click.pass_obj
def deploy(settings: Settings) -> None:
    """Deploy the module operator, its module resource, and the workload operator."""
    deploy_ops.deploy(settings)


@cli.command("deploy-registry")
@click.pass_obj
def deploy_registry(settings: Settings) -> None:
    """Deploy with the images images-all pushed to the local registry."""
    deploy_ops.registry_deploy(settings)


@cli.command()
@click.pass_obj
def up(settings: Settings) -> None:
    """Create the cluster, build, load and deploy, and wait for the operators.

    An adapter image named with `--atif-img` (or any other adapter's image flag) is built
    from EVALHUB_CONTRIB_REPO and loaded onto the node too, so the load path needs no
    registry and no separate build step. Any other image the run names - `--evalhub-img`,
    `--trustyai-service-img`, `--kube-rbac-proxy-img`, `--lmes-img`, `--mlflow-img`,
    `--emulator-img` - is loaded when the engine's store holds it, and left to the cluster
    to pull otherwise.

    With `--openshell` (OPENSHELL=1), the OpenShell gateway and the Agent Sandbox
    controller it needs are installed after the operators; Helm is required only then.
    The default `up` path is unchanged and never invokes Helm.
    """
    image_ops.check_operator_repo(settings)
    cluster_ops.create(settings)
    image_ops.build_load_path_images(settings)
    image_ops.load(settings)
    deploy_ops.deploy(settings)
    if settings.openshell:
        openshell_ops.install_openshell(settings)


@cli.command("up-registry")
@click.pass_obj
def up_registry(settings: Settings) -> None:
    """Create the cluster, build and push every image, and deploy those images."""
    deploy_ops.registry_up(settings)


@cli.command()
@click.pass_obj
def clean(settings: Settings) -> None:
    """Delete the built images, the local registry and the HTML report (leaves the cluster)."""
    image_ops.clean(settings)


@cli.command()
@click.pass_obj
def status(settings: Settings) -> None:
    """Show the module, the operators, the pods, EvalHub and the emulator."""
    cluster_ops.status(settings)


@cli.command()
@click.pass_obj
def logs(settings: Settings) -> None:
    """Tail the operator logs."""
    cluster_ops.logs(settings)


@cli.command()
@click.option("--dry-run", is_flag=True, default=False, help="print the commands without a cluster or Helm")
@click.pass_obj
def openshell(settings: Settings, dry_run: bool) -> None:
    """Install the Agent Sandbox controller and the pinned OpenShell gateway.

    Applies AGENT_SANDBOX_MANIFEST, creates the sandbox namespace (shared workspace
    mode), and installs the chart named by OPENSHELL_CHART at OPENSHELL_CHART_VERSION —
    pinned to 0.1.12 with the Go SDK. Re-running performs the upgrade and re-verifies.
    Kind's kindnet does not enforce the NetworkPolicies the gateway creates; use
    `CNI=calico` for any denial test, or record functional results only.
    """
    openshell_ops.install_openshell(settings, dry_run=dry_run)


@cli.command("openshell-status")
@click.pass_obj
def openshell_status(settings: Settings) -> None:
    """Show controller and gateway resources, the gateway image and available Helm metadata."""
    openshell_ops.openshell_status(settings)


@cli.command("openshell-uninstall")
@click.pass_obj
def openshell_uninstall(settings: Settings) -> None:
    """Remove the OpenShell gateway Helm release.

    Only the release is removed: the namespace, its PVCs and the cluster-scoped
    Agent Sandbox controller and CRDs remain; `k8s-tests down` removes everything.
    """
    openshell_ops.uninstall_openshell(settings)


@cli.command()
@click.pass_obj
def upgrade(settings: Settings) -> None:
    """Upgrade the running stack to another checkout, in place, and keep what it created.

    The previous checkout is deployed by `up` and its operands are left behind by
    `k8s-tests test --section upgrade-seed`; this command reads what is on the cluster,
    records it in the upgrade snapshot, builds OPERATOR_REPO under a tag derived from
    its commit, loads it, and applies it over the running stack. Nothing is deleted:
    the checks that follow are about what the previous operator created.

    `k8s-tests test --upgrade --operator-repo <checkout>` is this command and the
    checks after it in one step.
    """
    planned = upgrade_ops.upgrade(settings)
    for name, image in upgrade_ops.target_images(planned).items():
        info(f"{name} runs {image}")
    info("run the upgrade checks against what the previous operator created: k8s-tests test --section upgrade")


@cli.command(params=_adapter_params())
@click.option(
    "--section",
    type=click.Choice(test_ops.SECTIONS),
    default=None,
    help="which section of the checks to run (default: standard, or upgrade on an upgrade run)",
)
@click.option("-m", "--marker", metavar="EXPRESSION", help="a pytest marker expression, used instead of the section's")
@click.option(
    "--select",
    multiple=True,
    metavar="ARGS",
    help="a pytest selection, shell-split, for example '-m generation' or tests/evalhub",
)
@click.option("--report", metavar="PATH", help="HTML report to write; defaults per section")
@click.option("--chaos", is_flag=True, help="run only the opt-in operator pod deletion checks")
@click.option(
    "--upgrade",
    "upgrade_run",
    is_flag=True,
    help=(
        "upgrade the running stack to OPERATOR_REPO first, then run the checks marked upgrade; "
        "--release gates them the way it gates any other run"
    ),
)
@click.option(
    "--keep-resources/--no-keep-resources",
    default=False,
    envvar=KEEP_RESOURCES_VAR,
    show_envvar=True,
    help="leave the namespaces, the LLM emulator and the job resources on the cluster for inspection",
)
@click.pass_obj
def test(
    settings: Settings,
    section: str | None,
    marker: str | None,
    select: tuple[str, ...],
    report: str | None,
    keep_resources: bool,
    chaos: bool,
    upgrade_run: bool,
    **adapter: bool,
) -> None:
    """Run the checks, and write an HTML report.

    The default section runs every check except the adapters; `--section adapters` runs
    only those, into their own report, because each one submits a real benchmark. An
    adapter with a section of its own has a flag too: `--adapter-mteb` is the short
    spelling of `--section adapters-mteb`.

    `--upgrade` is the second half of an upgrade run: it puts OPERATOR_REPO on the
    running cluster - over the previous checkout's operands, which
    `--section upgrade-seed` left there - and then runs the upgrade section, so the
    checks are about what the previous operator created rather than about new operands.
    """
    if chaos and upgrade_run:
        raise HarnessError("--chaos deletes operator pods and --upgrade replaces the operator: run them separately")
    # The selection is resolved before the cluster changes: an unusable combination of
    # --section and --adapter flags has to refuse the run before the upgrade applies
    # anything, or a typo would leave a half-upgraded stack and no checks run.
    chosen = section_for(section, adapter, upgrade=upgrade_run)
    if upgrade_run:
        settings = upgrade_ops.upgrade(settings)
    sys.exit(
        test_ops.run_tests(
            settings,
            section=chosen,
            marker=marker,
            select=select,
            report=report,
            keep_resources=keep_resources,
            chaos=chaos,
        )
    )


@cli.command()
@click.argument("junit", type=click.Path(dir_okay=False, path_type=Path), default="reports/junit.xml")
def summary(junit: Path) -> None:
    """Print a JUnit report as a markdown table, for a run page.

    JUNIT defaults to reports/junit.xml. The checks write it beside the HTML report when
    the run asks for one (`--pytest-args "--junitxml=reports/junit.xml"`), and the workflow
    appends this to the job summary, so a run's results are readable without downloading
    the artifact. A report that is missing or unreadable is a sentence, not an error: the
    step that prints it runs even when the checks never started.
    """
    click.echo(summary_ops.render(junit))


def _ruff() -> str:
    """The ruff in the environment the CLI runs in, so a bare `ruff` cannot shadow it."""
    executable = Path(sys.executable).with_name("ruff")
    return str(executable) if executable.exists() else "ruff"


@cli.command()
def lint() -> None:
    """Lint and format-check this project's own sources."""
    root = needs_checkout()
    run([_ruff(), "check", str(root)])
    run([_ruff(), "format", "--check", str(root)])


@cli.command()
def fmt() -> None:
    """Format and autofix this project's own sources."""
    root = needs_checkout()
    run([_ruff(), "format", str(root)])
    run([_ruff(), "check", "--fix", str(root)])


LINT_WITHOUT_CHECKOUT = f"""\
lint and fmt check this project's own sources, and this installation has no checkout of
them: a wheel ships the harness, not the repository it was built from. They need one:

    {ROOT_VAR}=/path/to/k8s-tests k8s-tests lint
"""


def needs_checkout() -> Path:
    """The checkout lint and fmt work on, or a refusal that says where to point them."""
    root = repository_root()
    if root is None:
        raise HarnessError(LINT_WITHOUT_CHECKOUT)
    return root


@cli.command()
@click.argument("shell", type=click.Choice(("bash", "zsh", "fish")))
def completion(shell: str) -> None:
    """Print the shell completion script for SHELL.

    \b
    bash   source <(k8s-tests completion bash)
    zsh    k8s-tests completion zsh > "${fpath[1]}/_k8s-tests"     # then: compinit
    fish   k8s-tests completion fish > ~/.config/fish/completions/k8s-tests.fish
    """
    from click.shell_completion import BashComplete, FishComplete, ZshComplete

    shells = {"bash": BashComplete, "zsh": ZshComplete, "fish": FishComplete}
    script = shells[shell](cli=cli, ctx_args={}, prog_name=PROG_NAME, complete_var=complete_var()).source()
    click.echo(script)


def main() -> None:
    """Entry point. Nothing changes directory: what a run reads is resolved where it is read."""
    _drop_empty_environment()
    cli()


__all__ = ["HarnessError", "cli", "info", "main"]
