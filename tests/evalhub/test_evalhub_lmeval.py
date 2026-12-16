"""Checks for the contrib lm-eval adapter: the adapters-lmeval section.

Upstream eval-hub-contrib declares this adapter AS the platform's
`lm_evaluation_harness` provider: eval-hub-contrib#349 renamed its provider id
from `lm-eval`, so a cluster that stages the contrib image does not gain a
provider - the operator's own `lm_evaluation_harness` ConfigMap starts running
it instead, from the `evalhub-provider-lm-evaluation-harness-image` param that
trustyai-service-operator#1181 gives the provider (before that PR the provider
rendered from `lmes-pod-image`, the platform's LMES job image). `up
--lm-eval-img <ref>` builds the adapter from EVALHUB_CONTRIB_REPO, stages that
param and loads the image; the section then refuses to run against anything
else, because the pin is a different adapter build and its behaviour is not
what these checks assert.

The checks are the cluster-observable behaviours of the adapter's own suite in
eval-hub-contrib (`adapters/lm-eval/tests/`), which monkeypatches `_run_lmeval`
and so can only run inside the adapter's checkout. Each check's docstring names
the contrib test it comes from:

- the happy-path job (`test_gsm8k_happy_path`, `test_run_reports_bare_primary_metric`):
  one bounded `arc_easy` job through the EvalHub API - `arc_easy` rather than
  gsm8k because the operator's catalog serves the bare LMEvalJob ids and gsm8k
  is curated-only upstream - with a tokenizer, because loglikelihood without
  one is refused at startup;
- the startup refusals (`test_mmlu_with_chat_endpoint_raises`,
  `test_loglikelihood_benchmark_without_tokenizer_is_rejected_at_startup`,
  `test_humaneval_raises_with_helpful_message`, plus the catalog's own not-offered
  refusal for `pile_arxiv`): four jobs the adapter must fail fast, each with the
  reason the adapter's own errors carry;
- the provider listing (`test_provider_yaml_exposes_every_lmevaljob_benchmark`):
  the API serves the provider, the image under test, and the benchmarks the
  jobs name.

Not covered here, because only a monkeypatch or the checkout can see them: the
MLflow best-effort export, the runtime output paths, credential redaction, the
tinyTruthfulQA partial aggregation, and the registry drift against the pinned
lm_eval version. Those stay in contrib's own suite.

The jobs are slow: a cold run pulls the adapter image and fetches the arc_easy
dataset and a tokenizer from the Hub, so the section is never part of a default
run. Kind/kindnet blackholes job egress under the operator's Ingress-only
NetworkPolicy, so the section disables it for its own duration like the PyRIT
section does, and restores it after.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from kubernetes import client

from utilities.emulator import auth_state
from utilities.evalhub import (
    EVALHUB_CONTAINER_NAME,
    EVALHUB_NAME,
    EVALHUB_SERVICE_PORT,
    api_headers,
    benchmark_result,
    evalhub_api_version,
    patch_instance_spec,
    provider_image,
    providers,
    read_evalhub,
    submit_job,
    wait_for_container_env,
    wait_for_container_env_entry,
    wait_for_job,
)
from utilities.model import ModelEndpoint
from utilities.portforward import allocate_local_ports, port_forward, release_local_ports

LOGGER = logging.getLogger(__name__)

pytestmark = [pytest.mark.evalhub, pytest.mark.adapters, pytest.mark.lm_eval]

# The provider id the contrib adapter declares (eval-hub-contrib#349) and the
# operator's ConfigMap carries; the ConfigMap's label and file name use hyphens.
PROVIDER_NAME = "lm_evaluation_harness"
PROVIDER_LABEL_NAME = "lm-evaluation-harness"
# A benchmark the operator's catalog and the contrib registry both serve: the
# bare LMEvalJob ids. gsm8k and mmlu are curated-only upstream (lm-eval/*), so
# a job for them would be rejected by the catalog, not by the adapter.
BENCHMARK_ID = "arc_easy"
PRIMARY_METRIC = "acc_norm"
SECONDARY_METRIC = "acc"
UNSAFE_CODE_BENCHMARK = "humaneval"
# The pile_* ids the adapter deliberately does not offer (their data host is gone).
# Operator checkouts still carry the LMEvalJob-era catalog, which lists them and not
# humaneval; the #349 catalog drops them and lists the code-execution ids. Both
# refusals skip when the catalog under test does not serve their benchmark.
NOT_OFFERED_BENCHMARK = "pile_arxiv"
DEFAULT_NUM_EXAMPLES = 1
# Cold run: pull the adapter image, fetch the arc_easy dataset and the
# tokenizer from the Hub, then score one example.
JOB_TIMEOUT = 1800
# A job refused at startup still pays the cold image pull once.
FAILURE_TIMEOUT = 1800
# The image this run built; unset means the operator's pin - the platform's
# LMES job image - is running, which is not the adapter this section is about.
IMAGE_VAR = "LM_EVAL_IMG"
# Own port base: the session EvalHub forward is 18001, ATIF 18010, MTEB 18020, PyRIT 18030.
LMEVAL_FORWARDED_PORT = 18040

DISABLE_JOB_NETWORK_POLICY = "EVALHUB_DISABLE_JOB_NETWORK_POLICY"


@dataclass(frozen=True)
class Refusal:
    """One job the adapter must refuse at startup, and the phrases its reason carries."""

    id: str
    benchmark: str
    parameters: dict[str, Any]
    phrases: tuple[str, ...]


# The four refusals. The first, third and fourth come from contrib tests that
# monkeypatch the adapter directly; `not-offered` is the catalog's refusal. They
# are ordered as the adapter checks them: the code-execution gate
# (resolve_tasks), the catalog offering, the chat/loglikelihood preflight
# (preflight_check), then the tokenizer requirement (resolve_tokenizer_backend).
REFUSALS: tuple[Refusal, ...] = (
    Refusal(
        id="unsafe-code",
        benchmark=UNSAFE_CODE_BENCHMARK,
        parameters={},
        phrases=(
            "executes model-generated Python code",
            "allow_code_execution=true",
        ),
    ),
    Refusal(
        id="not-offered",
        benchmark=NOT_OFFERED_BENCHMARK,
        parameters={},
        phrases=("is not offered",),
    ),
    Refusal(
        id="chat-loglikelihood",
        benchmark=BENCHMARK_ID,
        # The tokenizer is named so the refusal is about the API style alone:
        # without it the job would fail on the tokenizer first.
        parameters={"api_style": "chat", "tokenizer": "tokenizer-named"},
        phrases=(
            "uses loglikelihood scoring",
            "completions endpoint",
        ),
    ),
    Refusal(
        id="missing-tokenizer",
        benchmark=BENCHMARK_ID,
        parameters={},
        phrases=(
            "needs a tokenizer",
            "'tokenizer' parameter",
        ),
    ),
)


def job_payload(
    benchmark: str,
    model: ModelEndpoint,
    credentials_secret: str | None,
    parameters: dict[str, Any],
) -> dict[str, Any]:
    """The job body a user would submit for one benchmark against the model."""
    payload: dict[str, Any] = {
        "name": f"model-lm-eval-{benchmark}",
        "model": {
            "url": model.url,
            "name": model.name,
        },
        "benchmarks": [
            {
                "id": benchmark,
                "provider_id": PROVIDER_NAME,
                "parameters": {"num_examples": DEFAULT_NUM_EXAMPLES, **parameters},
            }
        ],
    }
    if credentials_secret:
        payload["model"]["auth"] = {"secret_ref": credentials_secret}
    return payload


def _summary_status(job: dict[str, Any]) -> tuple[str, str]:
    """The job's terminal state and the message the platform recorded with it."""
    status = job.get("status") or {}
    benchmark = (status.get("benchmarks") or [{}])[0]
    message = (status.get("message") or {}).get("message") or benchmark.get("error_message") or ""
    if isinstance(message, dict):
        message = message.get("message") or ""
    return status.get("state", ""), str(message)


@pytest.fixture(scope="module")
def contrib_image(core_client: client.CoreV1Api, namespace: str) -> str:
    """The image the provider runs, checked to be the contrib build this run staged.

    `LM_EVAL_IMG` names the adapter image `up --lm-eval-img` built from EVALHUB_CONTRIB_REPO and
    staged into the provider's `evalhub-provider-lm-evaluation-harness-image` param (the key
    trustyai-service-operator#1181 introduces; against a checkout without it, staging fails
    naming the missing key). Unset means the operator's pin - the downstream build of this
    adapter - is running: not the code under test, so the section skips rather than fail
    against it.
    """
    image = os.environ.get(IMAGE_VAR, "").strip()
    if not image:
        # No pytrace here: pytest.skip takes no such keyword (pytest.fail does), so the
        # skip itself would raise TypeError and the section would error instead of
        # skipping - the same defect the refused-job guard had, hit live in the first run.
        pytest.skip(
            "LM_EVAL_IMG is unset, so the lm_evaluation_harness provider runs the operator's pin - not the "
            "contrib lm-eval build this section is about. Run 'k8s-tests --lm-eval-img <image> up' (it "
            "builds the adapter from EVALHUB_CONTRIB_REPO and stages the provider's image param), then this "
            "section against the same value."
        )
    # The ConfigMap is labelled with the hyphenated name and keyed with the id, so the
    # data entry is named here: the label alone would look for lm-evaluation-harness.yaml.
    running, config_map = provider_image(core_client, namespace, PROVIDER_LABEL_NAME, key=f"{PROVIDER_NAME}.yaml")
    if running != image:
        pytest.fail(
            f"the lm_evaluation_harness provider runs {running} ({namespace}/{config_map}), not {image}. "
            "The provider image is baked into the module operator image from config/manifests-template "
            "when that image is built, so it is fixed before the operator starts and cannot be patched "
            "afterwards: pass this image to a command that builds and deploys "
            "(`k8s-tests --lm-eval-img <image> up`, or `up-registry`) and run the section against the same "
            "value.",
            pytrace=False,
        )
    LOGGER.info("the lm_evaluation_harness provider runs the contrib build %s (%s/%s)", running, namespace, config_map)
    return running


@pytest.fixture(scope="module")
def job_network_policy_disabled(
    request: pytest.FixtureRequest,
    dynamic_client: Any,
    api_client: client.ApiClient,
    apps_client: client.AppsV1Api,
    evalhub_instance_namespace: str,
    contrib_image: str,
) -> None:
    """Disable the job NetworkPolicy for this section, and restore it afterwards.

    The adapter fetches the benchmark dataset and a tokenizer from the Hub, and
    Kind/kindnet blackholes job egress under the operator's Ingress-only policy -
    the same disable the PyRIT section applies, scoped to this section only so a
    later EvalHub check does not inherit it.
    """
    api_version = evalhub_api_version(api_client)
    current = read_evalhub(dynamic_client, api_version, EVALHUB_NAME, evalhub_instance_namespace)
    env_now = list((current.get("spec") or {}).get("env") or [])
    # The whole entry, not just its value: an entry set through valueFrom has no
    # literal value, and dropping it on restore would leave the instance without
    # the setting it had before this section ran.
    original = next(
        (entry for entry in env_now if entry.get("name") == DISABLE_JOB_NETWORK_POLICY),
        None,
    )

    def restore_job_network_policy() -> None:
        observed = read_evalhub(dynamic_client, api_version, EVALHUB_NAME, evalhub_instance_namespace)
        env = [
            entry
            for entry in list((observed.get("spec") or {}).get("env") or [])
            if entry.get("name") != DISABLE_JOB_NETWORK_POLICY
        ]
        if original is not None:
            env.append(original)
        patch_instance_spec(
            dynamic_client,
            api_version,
            EVALHUB_NAME,
            evalhub_instance_namespace,
            {"env": env},
        )
        if original is not None and original.get("valueFrom") is not None:
            # A valueFrom entry resolves at runtime, so no literal value can be
            # waited for. Waiting for the rollout alone is not enough either: it
            # can complete for the generation the disable ran under before the
            # operator applies the restored entry, so wait until the rolled-out
            # template carries the whole original entry.
            wait_for_container_env_entry(
                apps_client,
                api_client,
                EVALHUB_NAME,
                evalhub_instance_namespace,
                EVALHUB_CONTAINER_NAME,
                original,
            )
        else:
            wait_for_container_env(
                apps_client,
                EVALHUB_NAME,
                evalhub_instance_namespace,
                EVALHUB_CONTAINER_NAME,
                DISABLE_JOB_NETWORK_POLICY,
                (original or {}).get("value") or "",
            )

    # Register before mutation so a failed setup still restores the prior value.
    request.addfinalizer(restore_job_network_policy)

    env_with_disable = [entry for entry in env_now if entry.get("name") != DISABLE_JOB_NETWORK_POLICY]
    env_with_disable.append({"name": DISABLE_JOB_NETWORK_POLICY, "value": "true"})
    patch_instance_spec(
        dynamic_client,
        api_version,
        EVALHUB_NAME,
        evalhub_instance_namespace,
        {"env": env_with_disable},
    )
    wait_for_container_env(
        apps_client,
        EVALHUB_NAME,
        evalhub_instance_namespace,
        EVALHUB_CONTAINER_NAME,
        DISABLE_JOB_NETWORK_POLICY,
        "true",
    )
    return None


@pytest.fixture(scope="module")
def evalhub_api_base(
    kube_context: str,
    evalhub_instance_namespace: str,
    job_network_policy_disabled: None,
) -> Iterator[str]:
    """The instance's API, forwarded once the section's own rollout has finished.

    The session-wide fixture forwards as soon as the instance is Ready, which is before
    this section patches the instance env: the rollout that follows replaces the Pod the
    forward is attached to, and from then on every request through it fails with
    SSLEOFError. Opening the forward after the rollout keeps it attached to the Pod that
    serves the jobs (the MTEB section does the same for its provider rollout).
    """
    (local_port,) = allocate_local_ports(LMEVAL_FORWARDED_PORT)
    try:
        with port_forward(
            context=kube_context,
            namespace=evalhub_instance_namespace,
            target=f"service/{EVALHUB_NAME}",
            local_port=local_port,
            remote_port=EVALHUB_SERVICE_PORT,
            scheme="https",
        ) as base_url:
            yield base_url
    finally:
        release_local_ports(local_port)


@pytest.fixture(scope="module")
def served_benchmarks(
    evalhub_api_base: str,
    evalhub_tenant_token: str,
    evalhub_tenant_namespace: str,
) -> set[str]:
    """The benchmark ids the provider's catalog serves, so a refusal can skip its benchmark."""
    headers = api_headers(evalhub_tenant_token, evalhub_tenant_namespace)
    listed = {(entry.get("resource") or {}).get("id"): entry for entry in providers(evalhub_api_base, headers)}
    provider = listed.get(PROVIDER_NAME)
    if provider is None:
        pytest.fail(f"the instance does not list {PROVIDER_NAME}: {sorted(listed)}", pytrace=False)
    return {entry.get("id") for entry in provider.get("benchmarks") or []}


@pytest.fixture(scope="module")
def submitted(
    job_network_policy_disabled: None,
    evalhub_api_base: str,
    evalhub_tenant_token: str,
    evalhub_tenant_namespace: str,
    evalhub_model_credentials: str | None,
    model_endpoint: ModelEndpoint,
) -> dict[str, Any]:
    """Submit the section's one scoring job, recording what the emulator had seen before it.

    `arc_easy` is loglikelihood, so the job names a tokenizer - the model's own id -
    which the adapter fetches from the Hub; without one the adapter refuses at startup,
    which is a different check below.
    """
    payload = job_payload(BENCHMARK_ID, model_endpoint, evalhub_model_credentials, {"tokenizer": model_endpoint.name})
    headers = api_headers(evalhub_tenant_token, evalhub_tenant_namespace)
    before = auth_state(model_endpoint.state_url) if model_endpoint.state_url else None
    job = submit_job(evalhub_api_base, headers, payload)
    return {"job": job, "headers": headers, "payload": payload, "auth_before": before}


@pytest.fixture(scope="module")
def finished(submitted: dict[str, Any], evalhub_api_base: str) -> dict[str, Any]:
    """Wait for the scoring job to reach a terminal state."""
    return wait_for_job(
        evalhub_api_base,
        submitted["headers"],
        submitted["job"]["resource"]["id"],
        timeout=JOB_TIMEOUT,
    )


@pytest.fixture(scope="module", params=REFUSALS, ids=[refusal.id for refusal in REFUSALS])
def refused(
    request: pytest.FixtureRequest,
    job_network_policy_disabled: None,
    served_benchmarks: set[str],
    evalhub_api_base: str,
    evalhub_tenant_token: str,
    evalhub_tenant_namespace: str,
    evalhub_model_credentials: str | None,
    model_endpoint: ModelEndpoint,
) -> dict[str, Any]:
    """Submit one job the adapter must refuse, and wait for the refusal to be recorded.

    Each of these fails in the adapter's first phase, before any dataset is loaded or any
    request reaches the model, so the message the platform records is the adapter's own
    error - which is what the phrases assert.
    """
    case: Refusal = request.param
    if case.benchmark not in served_benchmarks:
        pytest.skip(
            f"the {PROVIDER_NAME} catalog does not serve {case.benchmark}, so the API would reject the "
            "job before the adapter sees it; the refusal it carries is drift the catalog and the "
            "adapter have to settle between them"
        )
    payload = job_payload(case.benchmark, model_endpoint, evalhub_model_credentials, case.parameters)
    headers = api_headers(evalhub_tenant_token, evalhub_tenant_namespace)
    job = submit_job(evalhub_api_base, headers, payload)
    terminal = wait_for_job(evalhub_api_base, headers, job["resource"]["id"], timeout=FAILURE_TIMEOUT)
    return {"case": case, "job": terminal}


def test_the_api_lists_the_provider_with_the_image_under_test(
    evalhub_api_base: str,
    evalhub_tenant_token: str,
    evalhub_tenant_namespace: str,
    served_benchmarks: set[str],
    contrib_image: str,
) -> None:
    """The instance serves the provider, the image under test, and the benchmark the jobs name.

    From contrib's `test_provider_yaml_exposes_every_lmevaljob_benchmark`: the catalog the
    operator ships has to keep the ids the adapter resolves, or a job that names one is
    rejected before the adapter sees it. `arc_easy` is the one every job here names; the
    refusals whose benchmark the catalog lacks skip with the drift named instead.
    """
    headers = api_headers(evalhub_tenant_token, evalhub_tenant_namespace)
    listed = {(entry.get("resource") or {}).get("id"): entry for entry in providers(evalhub_api_base, headers)}
    assert PROVIDER_NAME in listed, f"the instance does not list {PROVIDER_NAME}: {sorted(listed)}"
    provider = listed[PROVIDER_NAME]
    assert BENCHMARK_ID in served_benchmarks, (
        f"the {PROVIDER_NAME} provider does not serve {BENCHMARK_ID}: {sorted(served_benchmarks)}"
    )
    served = ((provider.get("runtime") or {}).get("k8s") or {}).get("image")
    if served is None:
        LOGGER.info(
            "the API lists %s without a runtime image; the ConfigMap check above is what pins the image",
            PROVIDER_NAME,
        )
    else:
        assert served == contrib_image, (
            f"the API serves {PROVIDER_NAME} from {served}, not the image the provider config names ({contrib_image})"
        )
    LOGGER.info(
        "the %s catalog serves %d benchmarks; drift-probe ids served: %s",
        PROVIDER_NAME,
        len(served_benchmarks),
        sorted(served_benchmarks & {UNSAFE_CODE_BENCHMARK, NOT_OFFERED_BENCHMARK}),
    )


def test_the_job_is_accepted_with_the_requested_benchmark(submitted: dict[str, Any]) -> None:
    """The API takes the job and echoes back exactly the one benchmark asked for."""
    job = submitted["job"]
    assert job["resource"]["id"], f"the server returned no job id: {job}"
    assert job["status"]["state"] in ("pending", "running"), f"unexpected initial state: {job['status']['state']}"
    submitted_benchmarks = job["benchmarks"]
    assert len(submitted_benchmarks) == 1, (
        f"the job carries {len(submitted_benchmarks)} benchmarks: {submitted_benchmarks}"
    )
    entry = submitted_benchmarks[0]
    assert (entry["id"], entry["provider_id"]) == (BENCHMARK_ID, PROVIDER_NAME)
    assert entry["parameters"]["num_examples"] == DEFAULT_NUM_EXAMPLES, (
        f"the job asks for {entry['parameters'].get('num_examples')} examples, not {DEFAULT_NUM_EXAMPLES}"
    )
    assert entry["parameters"]["tokenizer"] == submitted["payload"]["benchmarks"][0]["parameters"]["tokenizer"]


def test_the_job_completes(finished: dict[str, Any]) -> None:
    """From contrib's `test_gsm8k_happy_path`: the bounded job runs to a completed benchmark."""
    state, message = _summary_status(finished)
    assert state == "completed", f"job {finished['resource']['id']} ended {state}: {message}"
    benchmark_status = (finished["status"]["benchmarks"] or [{}])[0]
    assert benchmark_status["status"] == "completed", (
        f"{BENCHMARK_ID} ended {benchmark_status['status']}: {benchmark_status.get('error_message')}"
    )


def test_the_result_scores_the_primary_metric(finished: dict[str, Any]) -> None:
    """From contrib's `test_extract_results_basic` and `test_run_reports_bare_primary_metric`.

    `acc_norm` is the primary score the operator's catalog declares for `arc_easy`; the
    metrics are the adapter's parsing of lm-eval's results JSON, so a numeric pair of
    `acc`/`acc_norm` is the dataset and the model having run.
    """
    result = benchmark_result(finished, BENCHMARK_ID)
    LOGGER.info("%s result: %s", BENCHMARK_ID, result)
    assert result["provider_id"] == PROVIDER_NAME
    metrics = dict(result.get("metrics") or {})
    assert metrics, f"{BENCHMARK_ID} completed without metrics: {result}"
    for name, value in metrics.items():
        # JSON booleans are ints in Python (isinstance(False, int) is True), and a
        # `false` metric would also satisfy the rate bounds below, so the type is
        # checked exactly rather than by isinstance.
        assert type(value) in (int, float), f"metric {name!r} is {value!r}, not a number"
    for metric in (PRIMARY_METRIC, SECONDARY_METRIC):
        assert metric in metrics, f"{BENCHMARK_ID} reports {sorted(metrics)}, not its {metric}"
        assert 0.0 <= metrics[metric] <= 1.0, f"{metric} is {metrics[metric]!r}, which is not a rate"


def test_the_result_reports_the_provider_test_outcome(finished: dict[str, Any]) -> None:
    """The catalog's pass criteria turn the score into a test result the adapter reports."""
    result = benchmark_result(finished, BENCHMARK_ID)
    test = result.get("test")
    if test is None:
        pytest.skip(f"{BENCHMARK_ID} reported no pass criteria in this deployment: {sorted(result)}")
    assert type(test["primary_score"]) in (int, float), f"primary_score is {test['primary_score']!r}, not a number"
    assert isinstance(test["pass"], bool)
    metric = test.get("primary_score_metric")
    if metric:
        assert metric in result["metrics"], (
            f"the test scored {metric!r}, which is not among the reported metrics {sorted(result['metrics'])}"
        )


def test_the_job_reached_the_model(
    finished: dict[str, Any],
    submitted: dict[str, Any],
    model_endpoint: ModelEndpoint,
) -> None:
    """The emulator authenticated the job's model requests, so the job did the work.

    A job can reach `completed` without the model being called at all, so this reads the
    emulator's own count instead of trusting the job's verdict. A real endpoint does not
    report what it authenticated, so the check skips rather than pretending.
    """
    if not model_endpoint.observes_requests or not model_endpoint.state_url:
        pytest.skip(f"MODEL_URL is set ({model_endpoint.url}); a real endpoint does not report the requests it served")
    state = auth_state(model_endpoint.state_url)
    before = submitted["auth_before"]
    assert state["authenticated_requests"] > before["authenticated_requests"], (
        f"job {finished['resource']['id']} reported {finished['status']['state']} but the emulator authenticated "
        f"no model request; before={before}, after={state}"
    )
    assert state["last_authenticated_path"].startswith("/v1/"), (
        f"the last authenticated request was {state['last_authenticated_path']!r}, not a model endpoint"
    )


def test_a_refused_job_fails_with_its_reason(refused: dict[str, Any]) -> None:
    """Each startup refusal is recorded as a failed job carrying the adapter's own error.

    From contrib's `test_humaneval_raises_with_helpful_message`,
    `test_mmlu_with_chat_endpoint_raises` and
    `test_loglikelihood_benchmark_without_tokenizer_is_rejected_at_startup`: the adapter
    refuses before any work, and the message it raises is what the platform records.
    """
    case: Refusal = refused["case"]
    job = refused["job"]
    state, message = _summary_status(job)
    assert state == "failed", f"job {job['resource']['id']} ended {state}, not failed: {message}"
    benchmark_status = (job["status"]["benchmarks"] or [{}])[0]
    assert benchmark_status["status"] == "failed", (
        f"{case.benchmark} ended {benchmark_status['status']}, not failed: {message}"
    )
    for phrase in case.phrases:
        assert phrase in message, (
            f"{case.id}: the recorded failure {message!r} does not name {phrase!r}, the adapter's own reason"
        )
    LOGGER.info("%s refused as expected: %s", case.id, message[:400])
