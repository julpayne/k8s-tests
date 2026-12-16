"""The images this harness builds: one class per image, and the pipeline that runs them.

`ImageBuilder` is the shape every image has - a source checkout, a build context, the
arguments that go with it, the reference the result is tagged with, and the image-record
variable that reference belongs to. A subclass answers those questions and inherits
building, pushing and removing, which are the same for every image.

`ImagePipeline` runs a list of builders in order, so a command says which images it wants
and not how any one of them is built:

    ImagePipeline([WorkloadOperatorImage(settings), ModuleOperatorImage(settings)]).build()

Every stage returns the pipeline, so a whole run is one expression:

    ImagePipeline(builders).build().push()

`build_and_push()` is the same run for the case that drops each local copy: it builds and
pushes one image before starting the next, so no more than one is in the store at a time.

The module operator is the one image whose build is not a plain engine call: its context
is staged in a temp copy so the providers the operator has no RELATED_IMAGE_* variable
for are baked in at the version this run built. `ModuleOperatorImage.context` is where
that belongs, and the helpers below it are only used from there.
"""

from __future__ import annotations

import filecmp
import re
import shutil
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from harness import engine
from harness.arch import MODULE_DIR, operator_repo, require_operator_repo
from harness.config import Settings
from harness.registry import adapter_context
from harness.shell import HarnessError, info, output, run, warn

LMES_DOCKERFILE = "Dockerfile.lmes-job"

#: The params.env key each provider image is rendered from. A provider the module operator
#: resolves from a RELATED_IMAGE_* variable needs no entry: the platform variable already
#: reaches it. A provider without one is rendered from the template baked into the module
#: image, so its value is fixed when that image is built - see `staged_module_context`.
#:
#: lm-eval is its own case: upstream declares it AS the platform's lm_evaluation_harness
#: provider (eval-hub-contrib#349), and trustyai-service-operator#1181 gives that provider
#: this key - not the default `evalhub-provider-lm-eval-image` the adapter's directory name
#: would suggest, and not the `lmes-pod-image` slot the LMES job image filled before it.
#: Against an operator checkout without the key, staging fails naming it, the way PyRIT's
#: did before its key landed.
PROVIDER_PARAMS_KEYS = {
    "atif": "evalhub-provider-atif-image",
    "lm-eval": "evalhub-provider-lm-evaluation-harness-image",
}

#: The ConfigMap file a provider image is defined in, for adapters whose file name is
#: not the default `provider-<adapter>.yaml`. lm-eval takes over the platform's provider
#: file (see `PROVIDER_PARAMS_KEYS`); `provider-lm-eval.yaml` does not exist.
PROVIDER_CONFIG_FILES = {
    "lm-eval": "provider-lm-evaluation-harness.yaml",
}

#: The adapters whose image `images-all` records in the image record, so `deploy-registry`
#: and the checks read them back without being told twice.
ADAPTER_RECORD_VARS = {
    "inspect": "INSPECT_IMG",
    "lighteval": "LIGHTEVAL_IMG",
    "atif": "ATIF_IMG",
    "mteb": "MTEB_IMG",
    "pyrit": "PYRIT_IMG",
    "lm-eval": "LM_EVAL_IMG",
}


@dataclass(frozen=True)
class BuildContext:
    """What one build hands the engine: the context, the containerfile and the arguments."""

    context: Path
    containerfile: Path
    args: tuple[str, ...] = ()


class ImageBuilder(ABC):
    """One image built from a source checkout.

    A subclass names the checkout it comes from and the context, containerfile and
    arguments the engine is called with. The reference, the build, the push, the presence
    check and the removal are the same for every image and live here.
    """

    #: What the image is called in the run's output.
    label: str = "image"
    #: The image-record variable this image is written back to; empty when the run only
    #: names the reference, as on the load path.
    record: str = ""
    #: The settings field the reference comes from when the caller does not name one.
    field: str = ""

    def __init__(self, settings: Settings, reference: str | None = None) -> None:
        self.settings = settings
        self._reference = reference or (getattr(settings, self.field) if self.field else "")

    @property
    def reference(self) -> str:
        """The reference the built image is tagged with."""
        if not self._reference:
            raise HarnessError(f"no reference was named for the {self.label}")
        return self._reference

    @abstractmethod
    def checkout(self) -> Path:
        """The source checkout, checked before the engine is called."""

    @abstractmethod
    def context(self) -> AbstractContextManager[BuildContext]:
        """The context, containerfile and arguments one build uses."""

    def preflight(self) -> None:
        """What to report or check before the build starts; most images have nothing to."""
        return

    def build(self) -> str:
        """Build the image into the engine's local store, and return its reference."""
        checkout = self.checkout()
        self.preflight()
        info(f"building {self.label} {self.reference} from {checkout}")
        with self.context() as spec:
            engine.build(self.settings, self.reference, spec.context, spec.containerfile, *spec.args)
        return self.reference

    def present(self) -> bool:
        return engine.image_present(self.settings, self.reference)

    def require_present(self) -> None:
        """Stop when a build was skipped but its image is not where the run would find it."""
        if not self.present():
            raise HarnessError(f"SKIP_BUILD is set but {self.reference} is not present")

    def push(self, *, discard: bool = False) -> None:
        """Push the image and, when asked, drop the local copy: the registry has it."""
        engine.push(self.settings, self.reference)
        if not discard:
            return
        removed = run([engine.container_engine(self.settings), "rmi", self.reference], capture=True, check=False)
        if removed.returncode != 0:
            warn(f"could not remove {self.reference} from the local store after pushing")

    def remove(self) -> None:
        engine.remove(self.settings, self.reference)


class ImagePipeline(Sequence[ImageBuilder]):
    """An ordered list of images, built, pushed and removed as one run.

    Every stage returns the pipeline, so a command reads as one expression:

        ImagePipeline(builders).build().push()

    `build_and_push()` interleaves those two stages per image, for a run that drops each
    local copy once it is pushed: building them all first would hold every image in the
    store at once, which is the disk such a run set out to free.

    `record()` is what a run writes down: the reference of every image that has an
    image-record variable, in the order the builders were given.
    """

    def __init__(self, builders: Iterable[ImageBuilder] = ()) -> None:
        self._builders = tuple(builders)

    def __iter__(self) -> Iterator[ImageBuilder]:
        return iter(self._builders)

    def __len__(self) -> int:
        return len(self._builders)

    def __getitem__(self, index: int | slice) -> ImageBuilder | tuple[ImageBuilder, ...]:
        return self._builders[index]

    def build(self) -> ImagePipeline:
        """Build every image, in order."""
        for builder in self._builders:
            builder.build()
        return self

    def build_and_push(self, *, discard: bool = False) -> ImagePipeline:
        """Build and push one image at a time, so only one is in the store at once.

        A run that drops each local copy does it to free disk. Building every image first
        and pushing them afterwards would hold all of them at once and reclaim nothing
        until the last one was delivered.
        """
        for builder in self._builders:
            builder.build()
            builder.push(discard=discard)
        return self

    def require_present(self) -> ImagePipeline:
        """Check every image is already in the engine's store, for a run that skips the build."""
        for builder in self._builders:
            builder.require_present()
        return self

    def push(self, *, discard: bool = False) -> ImagePipeline:
        """Push every image, in order, dropping each local copy when asked."""
        for builder in self._builders:
            builder.push(discard=discard)
        return self

    def remove(self) -> ImagePipeline:
        """Remove every image from the engine's store."""
        for builder in self._builders:
            builder.remove()
        return self

    def references(self) -> list[str]:
        """The image references this pipeline holds, in order."""
        return [builder.reference for builder in self._builders]

    def record(self) -> dict[str, str]:
        """The image-record lines these images belong to, keyed by variable name."""
        return {builder.record: builder.reference for builder in self._builders if builder.record}


class OperatorImage(ImageBuilder):
    """An image built from the trustyai-service-operator checkout."""

    def checkout(self) -> Path:
        return require_operator_repo(self.settings)


class WorkloadOperatorImage(OperatorImage):
    """The workload (service) operator, built from the checkout's own Dockerfile."""

    label = "workload operator"
    field = "workload_img"
    record = "WORKLOAD_IMG"

    @contextmanager
    def context(self) -> Iterator[BuildContext]:
        repo = self.checkout()
        yield BuildContext(repo, repo / "Dockerfile", ("--build-arg", f"CI_CONTAINER_VERSION={self.settings.tag}"))


class ModuleOperatorImage(OperatorImage):
    """The module operator, built from `trustyai-operator-module/` in the checkout.

    The image bakes `config/manifests-template`, so the providers the module operator has
    no RELATED_IMAGE_* variable for are staged into the build context first - see
    `staged_module_context`.
    """

    label = "module operator"
    field = "module_img"
    record = "MODULE_IMG"

    def checkout(self) -> Path:
        return super().checkout() / MODULE_DIR

    def preflight(self) -> None:
        warn_on_stale_template(self.settings)

    @contextmanager
    def context(self) -> Iterator[BuildContext]:
        module = self.checkout()
        overrides = unmapped_adapter_overrides(self.settings)
        with staged_module_context(self.settings, module, overrides) as context:
            yield BuildContext(context, context / "Dockerfile", ("--build-arg", f"VERSION={self.settings.tag}"))


class EvalHubImage(ImageBuilder):
    """The EvalHub service, built from the eval-hub checkout's Containerfile."""

    label = "EvalHub"
    field = "evalhub_img"
    record = "EVALHUB_IMG"

    def checkout(self) -> Path:
        repo = require_checkout(self.settings.evalhub_repo, "EVALHUB_REPO")
        if not (repo / "Containerfile").is_file():
            raise HarnessError(f"missing {repo / 'Containerfile'}; set EVALHUB_REPO")
        return repo

    @contextmanager
    def context(self) -> Iterator[BuildContext]:
        repo = self.checkout()
        args = [
            "--build-arg",
            "BUILD_NUMBER=k8s-tests",
            "--build-arg",
            f"BUILD_DATE={datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        ]
        if (repo / ".git").is_dir():
            revision = output(["git", "-C", repo, "rev-parse", "--short", "HEAD"], check=False)
            if revision:
                args += ["--build-arg", f"GIT_HASH={revision}"]
        yield BuildContext(repo, repo / "Containerfile", tuple(args))


class AdapterImage(ImageBuilder):
    """One eval-hub-contrib adapter image, with the arguments its Containerfile takes."""

    def __init__(self, settings: Settings, adapter: str, reference: str | None = None) -> None:
        super().__init__(settings, reference)
        self.adapter = adapter
        self.label = f"{adapter} adapter"
        self.record = ADAPTER_RECORD_VARS.get(adapter, "")

    def checkout(self) -> Path:
        repo = require_checkout(self.settings.evalhub_contrib_repo, "EVALHUB_CONTRIB_REPO")
        containerfile = repo / adapter_context(self.adapter) / "Containerfile"
        if not containerfile.is_file():
            raise HarnessError(f"missing {containerfile}; set EVALHUB_CONTRIB_REPO")
        return repo

    @contextmanager
    def context(self) -> Iterator[BuildContext]:
        context = self.checkout() / adapter_context(self.adapter)
        yield BuildContext(context, context / "Containerfile", self.build_args())

    def build_args(self) -> tuple[str, ...]:
        if self.adapter == "toolbench-server":
            return ("--build-arg", "FETCH_FULL_CACHE=0")
        if self.adapter == "promptfoo" and self.settings.base_image:
            return ("--build-arg", f"BASE_IMAGE={self.settings.base_image}")
        return ()


class LmesJobImage(ImageBuilder):
    """The lm_evaluation_harness job image, built from the fork's Dockerfile.lmes-job."""

    label = "lm_evaluation_harness adapter"
    field = "lmes_img"
    record = "LMES_IMG"

    def checkout(self) -> Path:
        repo = require_checkout(self.settings.lmes_repo, "LMES_REPO")
        if not (repo / LMES_DOCKERFILE).is_file():
            raise HarnessError(f"missing {repo / LMES_DOCKERFILE}; set LMES_REPO")
        return repo

    @contextmanager
    def context(self) -> Iterator[BuildContext]:
        repo = self.checkout()
        architecture = engine.platform(self.settings).rpartition("/")[2]
        yield BuildContext(repo, repo / LMES_DOCKERFILE, ("--build-arg", f"TARGETARCH={architecture}"))


#: The file the operator's NeMo Guardrails server image is built from. The checkout's plain
#: `Dockerfile` is the upstream library's image, which serves `/config` and starts a different
#: entrypoint, so the operator's `/app/config/<name>` contract is not there.
NEMO_CONTAINERFILE = "Dockerfile.server"


class NemoImage(ImageBuilder):
    """The NeMo Guardrails server the operator deploys, built from NEMO_REPO's `Dockerfile.server`."""

    label = "NeMo Guardrails server"
    field = "nemo_img"
    record = "NEMO_IMG"

    def checkout(self) -> Path:
        repo = require_checkout(self.settings.nemo_repo, "NEMO_REPO")
        containerfile = repo / NEMO_CONTAINERFILE
        if not containerfile.is_file():
            raise HarnessError(
                f"missing {containerfile}: NEMO_REPO must be a checkout that has {NEMO_CONTAINERFILE}, the "
                "image the operator deploys. The upstream NVIDIA Dockerfile serves a different config root and "
                "would not satisfy the operator's contract."
            )
        return repo

    @contextmanager
    def context(self) -> Iterator[BuildContext]:
        repo = self.checkout()
        yield BuildContext(repo, repo / NEMO_CONTAINERFILE)


def pinned_reference(reference: str) -> bool:
    """Whether a reference names a digest or a tag other than `latest`.

    Kubernetes defaults the pull policy of a tagless or `:latest` image to `Always`, so the kubelet
    asks a registry for it; an image that only `kind load` put on the node cannot satisfy that.
    """
    last = reference.rsplit("/", 1)[-1]
    if "@" in last:
        return True
    _, colon, tag = last.partition(":")
    return bool(colon) and tag not in ("", "latest")


def require_checkout(path: str, name: str) -> Path:
    """A checkout a build starts from, checked before anything is built."""
    if not path:
        raise HarnessError(f"{name} is not set; point it at a checkout, or place one beside this one")
    directory = Path(path).expanduser()
    if not directory.is_dir():
        raise HarnessError(f"{name}={directory} does not exist")
    return directory


def provider_params_key(adapter: str) -> str:
    """The params.env key a provider image is rendered from."""
    return PROVIDER_PARAMS_KEYS.get(adapter, f"evalhub-provider-{adapter.replace('_', '-')}-image")


def provider_config_file(adapter: str) -> str:
    """The ConfigMap file name a provider definition lives in."""
    return PROVIDER_CONFIG_FILES.get(adapter, f"provider-{adapter.replace('_', '-')}.yaml")


def module_template_params_keys(module: Path) -> set[str]:
    """The params.env keys the module manifests-template already carries."""
    template = module / "config" / "manifests-template"
    keys: set[str] = set()
    for path in (template / "base" / "params.env", *sorted(template.glob("overlays/*/params.env"))):
        if not path.is_file():
            continue
        for line in path.read_text().splitlines():
            key, separator, _ = line.partition("=")
            if separator:
                keys.add(key)
    return keys


def unmapped_adapter_overrides(settings: Settings) -> list[tuple[str, str, str]]:
    """The selected adapters whose image has no RELATED_IMAGE_* variable, with that image.

    Each is (params.env key, adapter, image). An adapter the module operator already
    resolves from a platform variable is skipped: setting the variable is enough, and
    rebuilding the module image for it would be work with nothing to show.
    """
    from harness.deploy import RELATED_IMAGES
    from harness.registry import selected_adapters

    mapped = {field for _, field, _ in RELATED_IMAGES}
    overrides: list[tuple[str, str, str]] = []
    for adapter in selected_adapters(settings):
        field = f"{adapter.replace('-', '_')}_img"
        if field in mapped:
            continue
        image = getattr(settings, field, "") or ""
        if image:
            overrides.append((provider_params_key(adapter), adapter, image))
    return overrides


def _rewrite_params(path: Path, values: dict[str, str]) -> bool:
    """Point the keys `values` names at their image, leaving every other line alone."""
    if not path.is_file():
        return False
    lines = path.read_text().splitlines()
    changed = False
    rewritten: list[str] = []
    for line in lines:
        key, separator, _ = line.partition("=")
        if separator and key in values:
            line = f"{key}={values[key]}"
            changed = True
        rewritten.append(line)
    if changed:
        path.write_text("\n".join(rewritten) + "\n")
    return changed


def _missing_provider_params_message(module: Path, missing: list[str]) -> str:
    """Explain a staging failure when the operator template lacks a provider image key."""
    keys = ", ".join(missing)
    return (
        f"module template under {module / 'config' / 'manifests-template'} has no {keys}; "
        "the operator checkout does not ship that provider key yet, so the image cannot be staged. "
        "Land the key in params.env (and the provider ConfigMap that references it) first, "
        "or omit the corresponding --*-img / *_IMG until it does"
    )


def _relax_pull_policy(path: Path) -> bool:
    """Let a provider use the image the node already holds.

    A provider that ships `image_pull_policy: always` ignores a locally loaded image and
    asks a registry for a tag that may exist only in the engine's store, so a build that
    was loaded rather than pushed could never run.
    """
    if not path.is_file():
        return False
    text = path.read_text()
    rewritten = re.sub(r"(?m)^(\s*)image_pull_policy:\s*always\s*$", r"\1image_pull_policy: if_not_present", text)
    if rewritten == text:
        return False
    path.write_text(rewritten)
    return True


@contextmanager
def staged_module_context(settings: Settings, module: Path, overrides: list[tuple[str, str, str]]) -> Iterator[Path]:
    """Stage the module build context in a temp directory with the providers pointed at this run's images.

    The module image bakes `config/manifests-template`, and the module operator rewrites
    `params.env` on every reconcile only for the keys its own RELATED_IMAGE_* map names. A
    provider outside that map is fixed at build time instead: the staged copy carries the
    image, so the operator renders it from the start, it survives a restart, and nothing
    has to be edited on the running cluster or in the checkout.
    """
    if not overrides:
        yield module
        return
    values = {key: image for key, _, image in overrides}
    available = module_template_params_keys(module)
    missing = [key for key in values if key not in available]
    if missing:
        raise HarnessError(_missing_provider_params_message(module, missing))
    with tempfile.TemporaryDirectory(prefix="trustyai-module-") as staging:
        staged = Path(staging) / MODULE_DIR
        shutil.copytree(module, staged)
        template = staged / "config" / "manifests-template"
        touched = [
            path
            for path in (template / "base" / "params.env", *sorted(template.glob("overlays/*/params.env")))
            if _rewrite_params(path, values)
        ]
        if not touched:
            raise HarnessError(_missing_provider_params_message(module, list(values)))
        for _, adapter, image in overrides:
            # A reference the local registry serves is pulled as before; one that exists
            # only in the engine's store has to be found on the node. lm-eval's provider
            # file is the non-default one (see PROVIDER_CONFIG_FILES).
            provider_file = provider_config_file(adapter)
            if not image.startswith(f"{settings.registry_host}/"):
                _relax_pull_policy(template / "configmaps" / "evalhub" / provider_file)
        info(f"staged {MODULE_DIR} for {', '.join(f'{key}={image}' for key, _, image in overrides)}")
        yield staged


def trees_differ(left: Path, right: Path) -> bool:
    """Whether two directory trees differ in content or in the files they hold."""
    comparison = filecmp.dircmp(left, right)
    if comparison.left_only or comparison.right_only or comparison.funny_files:
        return True
    _, mismatch, errors = filecmp.cmpfiles(left, right, comparison.common_files, shallow=False)
    if mismatch or errors:
        return True
    return any(trees_differ(left / name, right / name) for name in comparison.common_dirs)


def warn_on_stale_template(settings: Settings) -> None:
    """The module image bakes the workload manifests, so a stale template deploys the previous ones."""
    repo = operator_repo(settings)
    template = repo / MODULE_DIR / "config" / "manifests-template"
    if template.is_dir() and trees_differ(repo / "config", template):
        warn(f"config/ and {MODULE_DIR}/config/manifests-template/ in {repo} differ;")
        warn(f"run 'make -C {repo} sync-trustyai-module-manifests' to refresh the template")


__all__ = [
    "ADAPTER_RECORD_VARS",
    "AdapterImage",
    "BuildContext",
    "EvalHubImage",
    "ImageBuilder",
    "ImagePipeline",
    "LMES_DOCKERFILE",
    "LmesJobImage",
    "ModuleOperatorImage",
    "OperatorImage",
    "PROVIDER_CONFIG_FILES",
    "PROVIDER_PARAMS_KEYS",
    "WorkloadOperatorImage",
    "module_template_params_keys",
    "provider_config_file",
    "provider_params_key",
    "require_checkout",
    "staged_module_context",
    "trees_differ",
    "unmapped_adapter_overrides",
    "warn_on_stale_template",
]
