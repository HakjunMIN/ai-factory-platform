"""Runs the repository checks that change nothing in Azure and reports PASS, FAIL, NOT RUN and SKIPPED separately.

  scripts/validate.sh                                    unit tests, Bicep build, Checkov (offline)
  scripts/validate.sh --live --context <outputs.json>    also the live Azure tests (pytest tests/live --run-live)

The unit tests include template, manifest and APIM policy rendering. The Bicep step compiles infra/main.bicep and
every parameter file; unset parameter variables get placeholder values for the build only. Checkov scans the
compiled template offline; findings judged in docs/guides/01-prerequisites.md (infra/checkov-accepted.json) are
accepted, any other finding fails. A missing tool is NOT RUN, never PASS, and skipped tests are listed on their own
row. Live tests need deployed resources and approval; without --live they are NOT RUN.

Exit codes: 0 every check that ran passed, 1 a check failed, 2 usage error, 3 --live was requested but no live
test executed.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

ROOT = Path(__file__).resolve().parents[1]
ACCEPTED = ROOT / "infra/checkov-accepted.json"
GUIDE = "docs/guides/01-prerequisites.md"
PLACEHOLDERS = {
    "AZURE_LOCATION": "eastus2",
    "PRIVATE_SERVING_HOSTNAME": "models.internal.example.com",
    "APIM_PUBLISHER_EMAIL": "platform@example.com",
    "AKS_ADMIN_GROUP_OBJECT_ID": "00000000-0000-0000-0000-000000000001",
    "MODEL_DEVELOPER_GROUP_OBJECT_ID": "00000000-0000-0000-0000-000000000002",
    "OPERATOR_IP_RANGES": "203.0.113.10/32",
    "FOUNDRY_DEPLOYMENT_NAME": "chat",
    "FOUNDRY_MODEL_NAME": "gpt-4.1-mini",
    "FOUNDRY_MODEL_VERSION": "2025-04-14",
    "FOUNDRY_DEPLOYMENT_SKU": "GlobalStandard",
    "FOUNDRY_DEPLOYMENT_CAPACITY": "10",
}
PARAMETER_FILES = ("infra/parameters/example.bicepparam", "infra/parameters/validation-spot.bicepparam")
SUMMARY = re.compile(r"\d+ (passed|failed|skipped|errors?)\b.* in [\d.]+s")
COUNT = re.compile(r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed)\b")
PYTEST = ["-q", "-p", "no:cacheprovider", "-rs"]

Runner = Callable[..., subprocess.CompletedProcess]
Row = tuple[str, str, str]


def run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    kwargs.setdefault("cwd", ROOT)
    return subprocess.run(command, capture_output=True, text=True, check=False, **kwargs)


def tail(result: subprocess.CompletedProcess) -> str:
    lines = (result.stderr or result.stdout or "").strip().splitlines()
    return lines[-1] if lines else f"exit {result.returncode}"


def pytest_rows(name: str, result: subprocess.CompletedProcess) -> list[Row]:
    lines = [line for line in result.stdout.splitlines() if SUMMARY.search(line)]
    tally = [(int(number), word) for number, word in COUNT.findall(lines[-1])] if lines else []
    executed = ", ".join(f"{number} {word}" for number, word in tally if word != "skipped")
    skipped = sum(number for number, word in tally if word == "skipped")
    passed = sum(number for number, word in tally if word == "passed")
    if result.returncode != 0:
        rows = [(name, "FAIL", executed or f"pytest exit {result.returncode}: {tail(result)}")]
    elif passed == 0:
        return [(name, "NOT RUN", f"no test executed ({skipped} skipped)")]
    else:
        rows = [(name, "PASS", executed)]
    if skipped:
        rows.append((name, "SKIPPED", f"{skipped} skipped (not counted as passed)"))
    return rows


def bicep(runner: Runner, which, workdir: Path) -> tuple[Row, Path | None]:
    if not which("az"):
        return ("bicep", "NOT RUN", "az CLI not found"), None
    template = workdir / "main.json"
    built = runner(["az", "bicep", "build", "--file", "infra/main.bicep", "--outfile", str(template)], cwd=ROOT)
    if built.returncode != 0:
        return ("bicep", "FAIL", f"infra/main.bicep: {tail(built)}"), None
    env = {**os.environ, **{name: os.environ.get(name) or value for name, value in PLACEHOLDERS.items()}}
    for parameter_file in PARAMETER_FILES:
        params = runner(["az", "bicep", "build-params", "--file", parameter_file, "--stdout"], cwd=ROOT, env=env)
        if params.returncode != 0:
            return ("bicep", "FAIL", f"{parameter_file}: {tail(params)}"), None
    return ("bicep", "PASS", ", ".join(("infra/main.bicep", *PARAMETER_FILES))), template


def checkov(runner: Runner, which, template: Path | None, workdir: Path) -> Row:
    if template is None:
        return "checkov", "NOT RUN", "needs a successful Bicep build"
    executable = which("checkov")
    if not executable:
        return "checkov", "NOT RUN", "checkov not found (pip install -r requirements-dev.txt)"
    arm = workdir / "arm"
    flattened = runner([sys.executable, "-m", "scripts.flatten_arm", str(template), "--output-dir", str(arm)], cwd=ROOT)
    if flattened.returncode != 0:
        return "checkov", "FAIL", f"flatten_arm: {tail(flattened)}"
    scanned = runner([executable, "-d", str(arm), "--framework", "arm", "--skip-download", "--skip-results-upload",
                      "-o", "json"], cwd=ROOT)
    try:
        reports = json.loads(scanned.stdout)
        reports = reports if isinstance(reports, list) else [reports]
        failed = {check["check_id"] for report in reports for check in report["results"]["failed_checks"]}
        passed = sum(report["summary"]["passed"] for report in reports)
        failures = sum(report["summary"]["failed"] for report in reports)
    except (ValueError, KeyError, TypeError):
        return "checkov", "FAIL", f"could not read Checkov output (exit {scanned.returncode}): {tail(scanned)}"
    accepted = set(json.loads(ACCEPTED.read_text()))
    if new := sorted(failed - accepted):
        return "checkov", "FAIL", f"new findings {', '.join(new)}; fix them or judge them in {GUIDE}"
    detail = f"{passed} passed, {failures} accepted findings ({GUIDE})"
    if stale := sorted(accepted - failed):
        detail += f"; no longer failing: {', '.join(stale)}"
    return "checkov", "PASS", detail


def main(argv=None, *, runner: Runner = run, which=shutil.which, out: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the offline repository checks, and the live tests on request")
    parser.add_argument("--live", action="store_true", help="also run tests/live against a deployment")
    parser.add_argument("--context", type=Path, help="deployment outputs JSON for --live")
    args = parser.parse_args(argv)
    if args.live and not args.context:
        parser.error("--live requires --context <deployment outputs JSON>")
    if args.context and not args.live:
        parser.error("--context is only used with --live")
    if args.context and not args.context.is_file():
        parser.error(f"--context {args.context}: no such file")
    out = out or sys.stdout

    unit = runner([sys.executable, "-m", "pytest", "tests", "--ignore=tests/live", *PYTEST], cwd=ROOT)
    rows = pytest_rows("unit", unit)
    reports = [unit.stdout]
    with tempfile.TemporaryDirectory(prefix="validate-") as directory:
        workdir = Path(directory)
        row, template = bicep(runner, which, workdir)
        rows.append(row)
        rows.append(checkov(runner, which, template, workdir))
    if args.live:
        live = runner([sys.executable, "-m", "pytest", "tests/live", "--run-live", "--context", str(args.context),
                       *PYTEST], cwd=ROOT)
        rows += pytest_rows("live", live)
        reports.append(live.stdout)
    else:
        rows.append(("live", "NOT RUN", "needs approval and a deployment: --live --context <outputs.json>"))

    out.write(f"{'check':<9} {'status':<8} detail\n")
    for name, status, detail in rows:
        out.write(f"{name:<9} {status:<8} {detail}\n")
    reasons = [line for report in reports for line in report.splitlines() if line.startswith("SKIPPED [")]
    if reasons:
        out.write("\nskipped tests (not counted as passed):\n" + "\n".join(reasons) + "\n")

    if any(status == "FAIL" for _, status, _ in rows):
        return 1
    if args.live and any(name == "live" and status == "NOT RUN" for name, status, _ in rows):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
