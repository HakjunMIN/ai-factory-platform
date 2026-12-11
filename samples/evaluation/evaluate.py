"""Evaluation of a merged viggo model on the held-out test split with vLLM.

Scoring follows the AKS KubeRay batch inference sample (exact match and function match) and adds a slot match
that ignores attribute order. The prompt is built the way LLaMA-Factory built it during training: one user
message ``instruction + "\\n" + input`` rendered by the model's chat template, which adds the default Qwen system
prompt exactly like the ``qwen`` template used for fine-tuning.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from samples.common.artifacts import ArtifactError

TRAIN_SPLIT = "viggo-train"
TEST_FILE = "test.jsonl"
COLUMNS = {"prompt": "instruction", "query": "input", "response": "output"}
DECODING = {"temperature": 0.0, "top_p": 1.0, "max_tokens": 250, "seed": 0}
MAX_MODEL_LEN = 2048
FUNCTION = re.compile(r"([a-z_]+)\(")
SLOT = re.compile(r"(\w+)\[([^\]]*)\]")
METRICS = ("exactMatch", "functionMatch", "slotMatch")


def load_test_rows(data_dir: Path) -> list[dict[str, str]]:
    """Read the test split after checking it is mapped to prompt/response columns the same way as training."""
    data_dir = Path(data_dir)
    info = json.loads((data_dir / "dataset_info.json").read_text())
    train = info.get(TRAIN_SPLIT) if isinstance(info, Mapping) else None
    if not isinstance(train, Mapping) or train.get("formatting") != "alpaca" or train.get("columns") != COLUMNS:
        raise ArtifactError(f"{TRAIN_SPLIT} must be alpaca formatted with columns {COLUMNS}")
    rows = [json.loads(line) for line in (data_dir / TEST_FILE).read_text().splitlines() if line.strip()]
    if not rows or not all(
        isinstance(row, dict) and all(isinstance(row.get(column), str) for column in COLUMNS.values()) for row in rows
    ):
        raise ArtifactError(f"{TEST_FILE} needs rows with string fields {sorted(COLUMNS.values())}")
    return rows


def build_messages(row: Mapping[str, str]) -> list[dict[str, str]]:
    content = "\n".join(part for part in (row[COLUMNS["prompt"]], row[COLUMNS["query"]]) if part)
    return [{"role": "user", "content": content}]


def _parse(text: str) -> tuple[str | None, frozenset[tuple[str, str]]]:
    match = FUNCTION.match(text)
    return (match.group(1) if match else None), frozenset(SLOT.findall(text))


def score(expected: str, generated: str) -> dict[str, bool]:
    expected, generated = expected.strip(), generated.strip()
    expected_function, expected_slots = _parse(expected)
    function, slots = _parse(generated)
    function_match = function is not None and function == expected_function
    return {
        "exactMatch": generated == expected,
        "functionMatch": function_match,
        "slotMatch": function_match and slots == expected_slots,
    }


def summarize(scores: Sequence[Mapping[str, bool]]) -> dict[str, Any]:
    if not scores:
        raise ArtifactError("No evaluation examples were scored")
    total = len(scores)
    return {"examples": total, **{name: round(sum(item[name] for item in scores) / total, 4) for name in METRICS}}


def generate(model_dir: Path, rows: Sequence[Mapping[str, str]]) -> list[str]:
    """Greedy-decode every row with vLLM on the local GPU."""
    from vllm import LLM, SamplingParams

    llm = LLM(
        model=str(model_dir),
        dtype="bfloat16",
        max_model_len=MAX_MODEL_LEN,
        seed=DECODING["seed"],
        tensor_parallel_size=1,
        trust_remote_code=False,
    )
    outputs = llm.chat([build_messages(row) for row in rows], SamplingParams(**DECODING), use_tqdm=False)
    return [output.outputs[0].text for output in outputs]
