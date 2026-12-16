"""Building the images, loading them into Kind, pushing them to the local registry.

The images themselves are `harness.builders`: one class per image, run as an
`ImagePipeline`. This module decides which pipeline a command wants - the operator images
the checkout's layout builds, plus the adapter image a run names - and does everything
around a build: the record the checks read back, loading into Kind, and the clean sweep.

`images` builds the two operator images and loads them into the node. `images-all`
builds every image the suite can build from source and pushes it to the local registry,
recording the references in IMAGES_ENV_FILE for `deploy-registry` to read back.
"""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import fields as dataclass_fields
from dataclasses import replace
from pathlib import Path

from harness import registry
from harness.arch import deploys_module_operator, operator_images, require_operator_repo
from harness.builders import (
    AdapterImage,
    EvalHubImage,
    ImageBuilder,
    ImagePipeline,
    LmesJobImage,
    ModuleOperatorImage,
    NemoImage,
    WorkloadOperatorImage,
    module_template_params_keys,
    pinned_reference,
    provider_params_key,
    require_checkout,
)
from harness.config import IMAGE_RECORD_VARS, Settings, record_lines
from harness.engine import (
    container_engine,
    container_state,
    image_present,
    reachable_engine,
    remove,
    save,
)
from harness.shell import HarnessError, environment, info, run, warn

#: Images a run can name that this path does not build. They are loaded when the engine's
#: store holds them, so a locally built or pulled operand runs on the node as named, and left
#: to the cluster otherwise - a remote reference needs no help from here. The default of each
#: field is read from `Settings`, so an unset field is not mistaken for a named image.
NAMED_IMAGE_FIELDS = {
    "evalhub_img": "EvalHub",
    "trustyai_service_img": "TrustyAI service",
    "kube_rbac_proxy_img": "kube-rbac-proxy",
    "lmes_img": "lm_evaluation_harness adapter",
    "nemo_img": "NeMo Guardrails server",
    "mlflow_img": "MLflow tracking server",
    "emulator_img": "LLM emulator",
}

_SETTINGS_DEFAULTS = {field.name: field.default for field in dataclass_fields(Settings)}


def named_images(settings: Settings) -> list[tuple[str, str]]:
    """The other images this run named, as (label, image), skipping any left at its default."""
    named: list[tuple[str, str]] = []
    for field, label in NAMED_IMAGE_FIELDS.items():
        image = getattr(settings, field, "") or ""
        if image and image != _SETTINGS_DEFAULTS.get(field):
            named.append((label, image))
    return named


def loadable_adapter_images(settings: Settings) -> list[tuple[str, str]]:
    """The adapter images this run was handed, as (adapter, image).

    `images-all` builds every adapter and pushes it to the registry, which `deploy-registry`
    reads back. The load path has no registry, so an adapter image named on the command line
    is the one to build and put on the node - that is what makes `--atif-img X up` one step.
    """
    named: list[tuple[str, str]] = []
    for adapter in registry.selected_adapters(settings):
        image = getattr(settings, f"{adapter.replace('-', '_')}_img", "") or ""
        if image:
            named.append((adapter, image))
    return named


def check_operator_repo(settings: Settings) -> None:
    """Report the checkout this run builds and deploys from, and the layout it has."""
    from harness.arch import arch_source, operator_arch

    repo = require_operator_repo(settings)
    info(f"{repo} is a trustyai-service-operator checkout")
    info(f"layout: {operator_arch(settings)} ({arch_source(settings)})")


def images(settings: Settings) -> list[str]:
    """The operator images this layout builds."""
    return operator_images(settings)


def operator_pipeline(settings: Settings) -> ImagePipeline:
    """The operator images this layout builds, as a pipeline."""
    builders: list[ImageBuilder] = [WorkloadOperatorImage(settings)]
    if deploys_module_operator(settings):
        builders.append(ModuleOperatorImage(settings))
    return ImagePipeline(builders)


def load_path_pipeline(settings: Settings) -> ImagePipeline:
    """The images `images` and `up` build: the operators, and any adapter image this run names."""
    builders: list[ImageBuilder] = [*operator_pipeline(settings)]
    builders += [AdapterImage(settings, adapter, image) for adapter, image in loadable_adapter_images(settings)]
    if settings.nemo_repo:
        builders.append(NemoImage(settings))
    return ImagePipeline(builders)


def settings_with_adapter_registry_refs(
    settings: Settings,
    *,
    template_keys: set[str] | None = None,
) -> Settings:
    """Fill empty adapter image fields with the registry references `images-all` will push.

    `ModuleOperatorImage` stages unmapped adapters from `settings.*_img` at build time.
    `images-all` builds the module before the adapters, so those fields are usually empty
    unless the user named them; without this fill the module keeps the operator pin while
    the record later names the pushed adapter image. Explicit flags stay as given.

    When `template_keys` is set, adapters whose `evalhub-provider-*-image` key is absent
    are left empty: staging cannot rewrite a key the operator checkout does not ship yet
    (PyRIT on operator main today), and a default `ADAPTERS=all` build must still succeed.
    Template-staged adapters are also left empty on a layout that deploys no module
    operator, for the same reason: nothing would stage them, and the record must not
    name an image the provider did not receive.
    """
    updates: dict[str, str] = {}
    for adapter in registry.selected_adapters(settings):
        field = f"{adapter.replace('-', '_')}_img"
        if getattr(settings, field, "") or "":
            continue
        if adapter in _template_staged_adapters() and not deploys_module_operator(settings):
            warn(
                f"skipping registry fill for {adapter}: the single-operator layout stages no "
                "provider images, so the operator pin stays"
            )
            continue
        key = provider_params_key(adapter)
        if template_keys is not None and key not in template_keys:
            warn(
                f"skipping registry fill for {adapter}: module template has no {key}; "
                "the operator pin stays until that key ships"
            )
            continue
        name = registry.adapter_image_name(adapter)
        updates[field] = registry.registry_reference(settings, f"evalhub/{name}")
    return replace(settings, **updates) if updates else settings


def registry_pipeline(settings: Settings) -> ImagePipeline:
    """Every image `images-all` builds, named under the local registry."""
    builders: list[ImageBuilder] = [
        WorkloadOperatorImage(settings, registry.registry_reference(settings, "trustyai-service-operator")),
    ]
    # Resolve selected adapter registry refs before the module build so unmapped
    # providers (MTEB, PyRIT, …) are staged into manifests-template at those refs.
    template_keys: set[str] | None = None
    if settings.operator_repo:
        module = Path(settings.operator_repo).expanduser() / "trustyai-operator-module"
        if module.is_dir():
            template_keys = module_template_params_keys(module)
    module_settings = settings_with_adapter_registry_refs(settings, template_keys=template_keys)
    if deploys_module_operator(settings):
        builders.append(
            ModuleOperatorImage(module_settings, registry.registry_reference(settings, "trustyai-operator-module"))
        )
    builders.append(EvalHubImage(settings, registry.registry_reference(settings, "evalhub/evalhub")))
    # Opt-in: the NeMo server is a large build, so only a run that names its checkout makes it.
    if settings.nemo_repo:
        builders.append(NemoImage(settings, registry.registry_reference(settings, "nemo-guardrails-server")))
    for adapter in registry.selected_adapters(settings):
        name = registry.adapter_image_name(adapter)
        field = f"{adapter.replace('-', '_')}_img"
        if adapter in _template_staged_adapters() and not getattr(module_settings, field, ""):
            # The fill skipped this adapter - its provider key is absent from the template,
            # or this layout stages nothing - so the provider keeps the operator's pin and
            # building the image would put a reference in the record the provider never
            # received, which the adapters sections would then fail against.
            continue
        builders.append(AdapterImage(settings, adapter, registry.registry_reference(settings, f"evalhub/{name}")))
    if registry.builds_lmes(settings):
        builders.append(LmesJobImage(settings, registry.registry_reference(settings, "evalhub/community-lmes")))
    return ImagePipeline(builders)


def _template_staged_adapters() -> set[str]:
    """The adapters whose image reaches the cluster only through the module template.

    These are the ones with no RELATED_IMAGE_* mapping: `unmapped_adapter_overrides`
    bakes their provider image into the module operator's manifests-template, so a
    layout that deploys no module operator - or a template that lacks the key - leaves
    the provider on its pin no matter what image the run names or builds.
    """
    from harness.deploy import RELATED_IMAGES

    mapped = {field for _, field, _ in RELATED_IMAGES}
    return {adapter for adapter in registry.CONTRIB_ADAPTERS if f"{adapter.replace('-', '_')}_img" not in mapped}


def check_staged_adapter_images(settings: Settings) -> None:
    """Refuse adapter images a layout without the module operator cannot deploy.

    The template-staged providers - `_template_staged_adapters` - reach the cluster only
    through the module image's baked manifests-template. A single-operator checkout
    deploys no module operator and takes its operand images from the ConfigMap
    `operand_images`, which carries no provider image keys for them, so an image named
    for one here would be built and recorded as deployed while the cluster keeps the
    operator's pin, and the adapters sections would then fail against an image that
    never ran.
    """
    if deploys_module_operator(settings):
        return
    named = [
        adapter
        for adapter in registry.selected_adapters(settings)
        if adapter in _template_staged_adapters() and getattr(settings, f"{adapter.replace('-', '_')}_img", "")
    ]
    if named:
        flags = ", ".join(f"--{adapter.replace('_', '-')}-img" for adapter in named)
        raise HarnessError(
            f"this checkout deploys the single-operator layout, which stages no provider images "
            f"into a module template (it has none), so {flags} would be built and recorded as "
            "deployed while the cluster keeps the operator's pin. Unset them, or use a modular "
            "checkout whose manifests-template carries the provider image keys."
        )


def check_nemo_load_path(settings: Settings) -> None:
    """Refuse a NeMo server the load path cannot deploy, before anything is built or the record removed.

    The load path has no registry: the server is built under the name the deploy hands the operator,
    and `load` puts that image on the node. So it needs a name, and a name the node keeps.
    """
    if not settings.nemo_repo:
        return
    if not settings.nemo_img:
        raise HarnessError(
            "NEMO_REPO is set but NEMO_IMG is not: name the server image to build, for example "
            "NEMO_IMG=localhost/nemo-guardrails-server:dev, so the deploy uses the image that is loaded"
        )
    if not pinned_reference(settings.nemo_img):
        raise HarnessError(
            f"NEMO_IMG={settings.nemo_img} has no tag other than latest: Kubernetes pulls such an image on "
            "every start, and this one is only on the Kind node, so the server pod would not start. Name it "
            "with an explicit tag, for example NEMO_IMG=localhost/nemo-guardrails-server:dev"
        )


def build_load_path_images(settings: Settings) -> None:
    """Build the images the load path deploys: the operators, and any adapter image this run names."""
    check_staged_adapter_images(settings)
    check_nemo_load_path(settings)
    if settings.images_env_path.exists():
        info(f"removing {settings.images_env_path}: it records references this build replaces")
        settings.images_env_path.unlink()
    load_path_pipeline(settings).build()


def load(settings: Settings) -> None:
    """Load the built images into the Kind cluster.

    `kind load docker-image` shells out to docker even on the podman provider, so export
    each image and hand Kind the archive. One archive per image: `podman save` collapses
    several into a single manifest entry and would load the first under every tag.

    The operator images come from the layout; an adapter image comes from the flag that
    named it, because the load path has no registry to hold it.

    How many images there are is the layout's answer, and the layout comes from the
    checkout. With neither a checkout nor a declared layout the paths below resolve
    against the current directory, so a module tree that happens to sit there would pick
    the modular layout for images built somewhere else; it is refused instead.
    """
    if not settings.operator_repo and not settings.operator_arch:
        raise HarnessError(
            "OPERATOR_REPO is not set and no layout is declared, so there is no telling which operator "
            "images this run built; pass --operator-repo, or --operator-arch single|modular when the "
            "checkout is not at hand"
        )
    built = images(settings)
    missing = [image for image in built if not image_present(settings, image)]
    if missing:
        raise HarnessError(f"{', '.join(missing)} is not in the engine's store; run 'k8s-tests images' first")
    adapters = loadable_adapter_images(settings)
    missing_adapters = [image for _, image in adapters if not image_present(settings, image)]
    if missing_adapters:
        raise HarnessError(
            f"{', '.join(missing_adapters)} is not in the engine's store; run "
            "'k8s-tests --adapters <name> images' first, or drop the adapter image flag"
        )
    built += [image for _, image in adapters]
    for label, image in named_images(settings):
        if image in built:
            continue
        if image_present(settings, image):
            built.append(image)
        else:
            warn(f"{label} image {image} is not in the engine's store; the cluster will pull it")

    kind_env = environment({"KIND_EXPERIMENTAL_PROVIDER": settings.kind_provider})
    with tempfile.TemporaryDirectory(prefix="k8s-tests-images-") as workdir:
        for image in built:
            archive = Path(workdir) / f"image-{image.replace('/', '-').replace(':', '-')}.tar"
            save(settings, image, archive)
            info(f"loading {image} into Kind cluster {settings.kind_cluster}")
            run([settings.kind, "load", "image-archive", "--name", settings.kind_cluster, archive], env=kind_env)
    info(f"loaded {len(built)} image(s) into {settings.kind_cluster}")


def require_cluster(settings: Settings) -> None:
    """Fail in seconds when the registry flow is asked for before the cluster exists."""
    from harness.cluster import clusters

    if settings.kind_cluster not in clusters(settings):
        raise HarnessError(
            f"Kind cluster {settings.kind_cluster} not found; create it with 'k8s-tests cluster' "
            "(or set KIND_PROVIDER to the engine that created it)"
        )


def images_all(settings: Settings) -> None:
    """Build every source image, push it to the local registry, and record the references."""
    require_cluster(settings)
    require_operator_repo(settings)
    check_staged_adapter_images(settings)
    if settings.nemo_repo:
        require_checkout(settings.nemo_repo, "NEMO_REPO")
        if "nemo_img" in settings.explicit:
            # images-all pushes the server under its own registry reference and records that. A
            # NEMO_IMG named here would be deployed in its place while nothing built it, so the
            # pairing is refused before anything is built. `up` is the route that builds under NEMO_IMG.
            raise HarnessError(
                "NEMO_IMG cannot be named with NEMO_REPO under images-all: it builds the server and pushes it "
                "to the local registry under its own reference. Drop NEMO_IMG, or use 'k8s-tests up', which "
                "builds under the name it is given."
            )
    if settings.skip_build and settings.remove_after_push:
        raise HarnessError(
            "SKIP_BUILD reuses the images in the local store, so it cannot be combined with REMOVE_AFTER_PUSH"
        )

    registry.ensure(settings)
    registry.configure_nodes(settings)

    pipeline = registry_pipeline(settings)
    if settings.skip_build:
        pipeline.require_present()
        pipeline.push(discard=settings.remove_after_push)
    elif settings.remove_after_push:
        # One image at a time. Building them all before pushing any would put every image
        # in the store at once, which is the disk this option exists to free.
        pipeline.build_and_push(discard=True)
    else:
        # Build everything first: a failed build then leaves the registry untouched.
        pipeline.build()
        pipeline.push()

    write_record(settings, pipeline.record())
    info(f"pushed {len(pipeline)} images to {settings.registry_host}")
    info(f"image references written to {settings.images_env_path}")
    info("deploy with those images: k8s-tests deploy-registry")


def write_record(settings: Settings, recorded: dict[str, str]) -> None:
    """Write what `images-all` pushed, in the order the checks read it."""
    path = settings.images_env_path
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"# Generated by k8s-tests images-all: images pushed to {settings.registry_host}"]
    lines += [f"{key}={recorded[key]}" for key in IMAGE_RECORD_VARS if key in recorded]
    path.write_text("\n".join(lines) + "\n")


def clean(settings: Settings) -> None:
    """Remove the built images, the local registry and the HTML report, leaving the cluster."""
    if reachable_engine(settings) is None:
        warn("podman/docker is not reachable; leaving the built images and the local registry alone")
    else:
        for image in images(settings):
            remove(settings, image)
        remove_registry(settings)
    report_dir = settings.report_path.parent
    if report_dir.as_posix() not in ("", ".") and report_dir.is_dir():
        info(f"removing {report_dir}")
        shutil.rmtree(report_dir)


def remove_registry(settings: Settings) -> None:
    """Remove the registry container and the recorded images it and the local store hold.

    Removing the container drops the images the cluster pulled from it. Only the images
    the record names are dropped from the local store: one built and tagged there by hand
    is not this command's to delete.
    """
    engine = container_engine(settings)
    name = registry.registry_name(settings)
    if container_state(settings, name):
        info(f"removing local registry {name}")
        if run([engine, "container", "rm", "-f", name], capture=True, check=False).returncode != 0:
            warn(f"could not remove {name}")

    path = settings.images_env_path
    if not path.exists():
        return
    for line in record_lines(path):
        image = line.partition("=")[2]
        if image:
            remove(settings, image)
    info(f"removing {path}: every image it recorded is gone")
    path.unlink()


__all__ = [
    "NAMED_IMAGE_FIELDS",
    "build_load_path_images",
    "check_nemo_load_path",
    "check_operator_repo",
    "clean",
    "images",
    "images_all",
    "load",
    "load_path_pipeline",
    "loadable_adapter_images",
    "named_images",
    "operator_pipeline",
    "registry_pipeline",
    "require_checkout",
    "require_cluster",
    "settings_with_adapter_registry_refs",
    "write_record",
]
