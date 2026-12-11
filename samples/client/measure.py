"""Measures streaming latency through the platform gateway: time to first token, end-to-end latency, generation rate.

  python -m samples.client.measure --model qwen-finetuned --prompt "..." --requests 20 --concurrency 4 [--json]

Each request streams with stream_options.include_usage and max_completion_tokens. The figures describe this run
from this client: the network path, prompt, output length and concurrent load all change them. They are a baseline
to set an SLO from after measurement, not an SLO. Replies are never printed.

  time to first token   request start to the first chunk with content
  latency               request start to the end of the stream
  generation rate       (completion tokens - 1) / (latency - time to first token), the inverse of time per output
                        token. Token counts come only from the backend's usage chunk; when successful requests
                        return none, the rate is reported as null rather than estimated from chunk counts.

Percentiles use the nearest-rank method over successful requests. Failed requests are counted by cause (HTTP status
and error code, stream error code, connection error) and excluded from the timing figures. Exit codes: 0 every
request succeeded, 1 at least one failed; configuration and token failures as in samples/client/platform_client.py.
"""

import argparse
import json
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import openai

from samples.client.platform_client import run

RANKS = (50, 90, 99)


@dataclass(frozen=True)
class Sample:
    latency: float
    ttft: float | None = None
    completion_tokens: int | None = None
    failure: str | None = None

    @property
    def generation_rate(self) -> float | None:
        if self.completion_tokens is None or self.completion_tokens < 2 or self.ttft is None:
            return None
        generating = self.latency - self.ttft
        return (self.completion_tokens - 1) / generating if generating > 0 else None


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def percentiles(values, ranks=RANKS) -> dict:
    ordered = sorted(values)
    count = len(ordered)
    return {f"p{rank}": ordered[max((rank * count + 99) // 100, 1) - 1] if ordered else None for rank in ranks}


def error_code(error: openai.APIError) -> str:
    return error.code or (error.body.get("code") if isinstance(error.body, dict) else None) or "unknown"


def measure_one(client: openai.OpenAI, model: str, prompt: str, max_completion_tokens: int) -> Sample:
    started = time.monotonic()
    first = None
    tokens = None
    try:
        chunks = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            stream=True,
            stream_options={"include_usage": True},
            max_completion_tokens=max_completion_tokens,
        )
        for chunk in chunks:
            if first is None and any(choice.delta and choice.delta.content for choice in chunk.choices):
                first = time.monotonic()
            if chunk.usage is not None:
                tokens = chunk.usage.completion_tokens
    except openai.APIStatusError as error:
        return Sample(time.monotonic() - started, failure=f"HTTP {error.status_code} {error_code(error)}")
    except openai.APIConnectionError:
        return Sample(time.monotonic() - started, failure="connection error")
    except openai.APIError as error:
        return Sample(time.monotonic() - started, failure=f"stream error {error_code(error)}")
    latency = time.monotonic() - started
    if first is None:
        return Sample(latency, failure="no content")
    return Sample(latency, first - started, tokens)


def summarize(samples: list[Sample], model: str, concurrency: int) -> dict:
    succeeded = [sample for sample in samples if sample.failure is None]
    rates = [rate for rate in (sample.generation_rate for sample in succeeded) if rate is not None]
    tokens = [sample.completion_tokens for sample in succeeded if sample.completion_tokens is not None]
    return {
        "model": model,
        "requests": len(samples),
        "concurrency": concurrency,
        "succeeded": len(succeeded),
        "failures": dict(Counter(sample.failure for sample in samples if sample.failure is not None)),
        "ttft_seconds": percentiles(sample.ttft for sample in succeeded),
        "latency_seconds": percentiles(sample.latency for sample in succeeded),
        "generation_tokens_per_second": percentiles(rates) if rates or not succeeded else None,
        "output_tokens": sum(tokens) if tokens else None,
    }


def format_row(label: str, values: dict | None, unit: str) -> str:
    if values is None:
        return f"{label}: not reported, the backend returned no usage chunk"
    cells = " ".join(f"{rank} {'-' if value is None else f'{value:.3f}'}" for rank, value in values.items())
    return f"{label} ({unit}): {cells}"


def format_report(report: dict) -> str:
    failures = ", ".join(f"{cause} x{count}" for cause, count in report["failures"].items()) or "none"
    lines = [
        f"model {report['model']}: {report['requests']} requests, concurrency {report['concurrency']}, "
        f"{report['succeeded']} succeeded",
        format_row("time to first token", report["ttft_seconds"], "s"),
        format_row("latency", report["latency_seconds"], "s"),
        format_row("generation rate", report["generation_tokens_per_second"], "tokens/s"),
        f"output tokens: {'-' if report['output_tokens'] is None else report['output_tokens']}",
        f"failures: {failures}",
        "Baseline from this client, prompt and load; not an SLO.",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None, *, credential=None, out=None, err=None) -> int:
    parser = argparse.ArgumentParser(description="Measure streaming latency through the platform gateway")
    parser.add_argument("--model", required=True, help="model alias whose capabilities.streaming is true")
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--requests", type=positive_int, default=10)
    parser.add_argument("--concurrency", type=positive_int, default=1)
    parser.add_argument("--max-completion-tokens", type=positive_int, default=256)
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    out = out or sys.stdout

    def measure(client) -> int:
        with ThreadPoolExecutor(max_workers=min(args.concurrency, args.requests)) as pool:
            futures = [
                pool.submit(measure_one, client, args.model, args.prompt, args.max_completion_tokens)
                for _ in range(args.requests)
            ]
            samples = [future.result() for future in futures]
        report = summarize(samples, args.model, args.concurrency)
        out.write(json.dumps(report, indent=2) + "\n" if args.json else format_report(report))
        out.flush()
        return 0 if report["succeeded"] == report["requests"] else 1

    return run(measure, credential=credential, err=err)


if __name__ == "__main__":
    sys.exit(main())
