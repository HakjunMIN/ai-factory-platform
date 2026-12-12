"""Live end-to-end check: train on GPU, verify the artifacts, export, serve the export on AKS, call it through APIM.

This is the only check that proves the training-to-serving path; a run without GPUs does not replace it. It costs
GPU time (the training queue's GPUs during training and export, plus a second serving GPU during the NewCluster
upgrade) and changes the deployment: the RayService `qwen-finetuned` moves to the new revision and the APIM policy
publishes it. Run it on a validation deployment, from the VNet-connected management host, signed in with az as a
member of the AKS admin group with Storage Blob Data Reader on the platform storage account.
The catalog is published from a temporary copy, so config/models.json in the repository is not changed;
docs/guides/09-validation.md describes how to return APIM to the repository catalog.

Inputs (environment), required when the deployment has GPUs:
  LIVE_TRAINING_IMAGE, LIVE_EVALUATION_IMAGE, LIVE_SERVING_IMAGE  ACR images pinned by digest
  LIVE_DATASET_REVISION        content revision printed by samples/training/prepare_data.py
  MODEL_API_TOKEN              caller token with the Models.Aks.Invoke app role
                               (replaced by a fresh az token for the API audience once it nears expiry)
  MODEL_API_SUBSCRIPTION_KEY   subscription key of the ai-models product
With gpuEnabled false the test is skipped as not executed. With GPUs and a missing input it fails.
"""

import base64
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

from samples.common.artifacts import MANIFEST_NAME, check_training_manifest, download_artifact
from samples.common.runtime import container_client
from tests.fixtures.stream_backend import assert_streamed_incrementally, read_sse

ROOT = Path(__file__).resolve().parents[2]
INPUTS = (
    "LIVE_TRAINING_IMAGE",
    "LIVE_EVALUATION_IMAGE",
    "LIVE_SERVING_IMAGE",
    "LIVE_DATASET_REVISION",
    "MODEL_API_TOKEN",
    "MODEL_API_SUBSCRIPTION_KEY",
)
ALIAS = "qwen-finetuned"
TRAINING_TIMEOUT_SECONDS = 3 * 3600
EXPORT_TIMEOUT_SECONDS = 2 * 3600
SERVING_TIMEOUT_SECONDS = 3600
POLL_SECONDS = 30
TOKEN_MARGIN_SECONDS = 120


def az_access_token(scope):
    return run("az", "account", "get-access-token", "--scope", scope, "--query", "accessToken", "-o", "tsv").strip()


def caller_token(token, audience, now=time.time, acquire=az_access_token):
    """Returns the caller token, or a fresh az token for the API audience once it is about to expire.

    Training, export and serving take longer than an Entra access token lives, so the token given at the start
    usually expires before the model is called. The fresh token belongs to the signed-in az account.
    """
    claims = token.split(".")[1]
    expires = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["exp"]
    if expires - now() > TOKEN_MARGIN_SECONDS:
        return token
    return acquire(f"{audience}/.default")


@pytest.fixture(scope="module")
def inputs(live_context):
    if not live_context.gpuEnabled:
        pytest.skip("not executed: the deployment has gpuEnabled false, so training and AKS serving cannot run")
    missing = [name for name in INPUTS if not os.environ.get(name)]
    if missing:
        pytest.fail(f"GPU deployment needs these inputs for the training-to-serving check: {', '.join(missing)}")
    return {name: os.environ[name] for name in INPUTS}


@pytest.fixture(scope="module")
def outputs_file(pytestconfig):
    return str(Path(pytestconfig.getoption("--context")).resolve())


def run(*command, timeout=None):
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False, timeout=timeout)
    assert result.returncode == 0, f"{' '.join(command[:3])} failed ({result.returncode}): {result.stderr[-2000:]}"
    return result.stdout


def wait_for_rayjob(context, name, timeout):
    deadline = time.monotonic() + timeout
    while True:
        report = json.loads(run(sys.executable, "-m", "scripts.status", name, "--context", context.aksName, "--json"))
        if report["state"] == "succeeded":
            return
        assert report["state"] not in ("failed", "blocked"), report
        if time.monotonic() > deadline:
            pytest.fail(f"RayJob {name} did not succeed within {timeout}s: {report}")
        time.sleep(POLL_SECONDS)


def read_manifest(container, prefix):
    return json.loads(container.download_blob(f"{prefix}/{MANIFEST_NAME}").readall())


def call_model(context, inputs, stream):
    url = f"{context.apimGatewayUrl.rstrip('/')}/ai/v1/chat/completions"
    audience = json.loads((ROOT / "config/api-auth.json").read_text())["audience"]
    headers = {
        "Authorization": f"Bearer {caller_token(inputs['MODEL_API_TOKEN'], audience)}",
        "Ocp-Apim-Subscription-Key": inputs["MODEL_API_SUBSCRIPTION_KEY"],
    }
    body = {"model": ALIAS, "stream": stream, "max_completion_tokens": 64,
            "messages": [{"role": "user", "content": "Describe the game Portal 2."}]}
    if stream:
        return read_sse(url, body, headers, timeout=120)
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={**headers, "Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:  # noqa: S310 - URL from the deployment
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.read().decode(errors="replace")


def test_trained_model_is_served_at_its_export_revision_through_apim(live_context, inputs, outputs_file, tmp_path):
    suffix = uuid.uuid4().hex[:6]
    run_id, export_id = f"live-train-{suffix}", f"live-export-{suffix}"

    run("bash", "samples/training/submit.sh", outputs_file, "--image", inputs["LIVE_TRAINING_IMAGE"],
        "--dataset-revision", inputs["LIVE_DATASET_REVISION"], "--run-id", run_id)
    wait_for_rayjob(live_context, run_id, TRAINING_TIMEOUT_SECONDS)

    artifacts = container_client(live_context.storageAccountName, "artifacts")
    training = download_artifact(artifacts, f"training/{run_id}", tmp_path / "adapter")
    checked = check_training_manifest(training, f"training/{run_id}")
    assert (checked["runId"], checked["datasetRevision"], checked["imageDigest"]) == (
        run_id, inputs["LIVE_DATASET_REVISION"], inputs["LIVE_TRAINING_IMAGE"]
    )

    run("bash", "samples/evaluation/submit.sh", outputs_file, "--image", inputs["LIVE_EVALUATION_IMAGE"],
        "--training-run-id", run_id, "--export-id", export_id)
    wait_for_rayjob(live_context, export_id, EXPORT_TIMEOUT_SECONDS)

    evaluation = download_artifact(artifacts, f"evaluation/{export_id}", tmp_path / "evaluation")
    assert (evaluation["runId"], evaluation["evaluationPrefix"]) == (run_id, f"evaluation/{export_id}")
    models = container_client(live_context.storageAccountName, "models")
    serving = read_manifest(models, f"serving/{export_id}")
    assert (serving["runId"], serving["servingPrefix"]) == (run_id, f"serving/{export_id}")
    # Sizes here; the serving init container verifies every SHA-256 before the RayService can become ready.
    listed = {blob.name: blob.size for blob in models.list_blobs(name_starts_with=f"serving/{export_id}/")}
    expected = {f"serving/{export_id}/{entry['path']}": entry["sizeBytes"] for entry in serving["files"]}
    assert {name: size for name, size in listed.items() if not name.endswith(f"/{MANIFEST_NAME}")} == expected

    catalog = tmp_path / "models.json"
    shutil.copy(ROOT / "config/models.json", catalog)
    # This test republishes the alias right after the switch, so it acknowledges the published revision change.
    run("bash", "samples/serving/deploy.sh", outputs_file, "--image", inputs["LIVE_SERVING_IMAGE"],
        "--export-id", export_id, "--wait", str(SERVING_TIMEOUT_SECONDS), "--models", str(catalog),
        "--allow-published-change", timeout=SERVING_TIMEOUT_SECONDS + 600)
    readiness = json.loads(run(sys.executable, "-m", "scripts.status", "--serving", "--context", live_context.aksName,
                               "--expect-revision", export_id, "--json"))
    assert (readiness["ready"], readiness["artifactRevision"]) == (True, export_id)

    run(sys.executable, "-m", "scripts.publish_model", "--context", outputs_file, "--alias", ALIAS,
        "--revision", export_id, "--models", str(catalog))
    (entry,) = [model for model in json.loads(catalog.read_text())["models"] if model["alias"] == ALIAS]
    assert (entry["published"], entry["artifactRevision"]) == (True, export_id)

    status, reply = call_model(live_context, inputs, stream=False)
    assert status == 200, reply
    assert reply["model"] == ALIAS
    assert reply["choices"][0]["message"]["content"].strip()
    status, _, events = call_model(live_context, inputs, stream=True)
    assert status == 200
    assert events[-1][1] == "[DONE]"
    assert any(json.loads(data).get("choices") for _, data in events[:-1])
    # The gateway test streams from a fixture backend; only this path covers Istio, Envoy and Ray Serve buffering.
    assert_streamed_incrementally(events)
