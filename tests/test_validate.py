import io
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import validate

ROOT = Path(__file__).resolve().parents[1]
ROW = re.compile(r"^(?P<check>\S+)\s+(?P<status>PASS|FAIL|NOT RUN|SKIPPED)\s+(?P<detail>.*)$")


def checkov_report(*failed_ids, passed=99):
    failed = [{"check_id": check_id, "resource": "r", "file_path": "/f.json"} for check_id in failed_ids]
    summary = {"passed": passed, "failed": len(failed), "resource_count": 60}
    return json.dumps({"check_type": "arm", "results": {"failed_checks": failed}, "summary": summary})


ACCEPTED = sorted(json.loads((ROOT / "infra/checkov-accepted.json").read_text()))


class Fake:
    """Answers each command with the first rule whose fragments all occur in it; unmatched commands succeed."""

    def __init__(self, *rules):
        self.rules = [*rules, (["-m pytest", "tests --ignore=tests/live"], 0, "310 passed in 3.0s\n"),
                      (["checkov"], 1, checkov_report(*ACCEPTED))]
        self.calls: list[list[str]] = []

    def __call__(self, command, **kwargs):
        self.calls.append([str(part) for part in command])
        line = " ".join(self.calls[-1])
        for fragments, code, stdout in self.rules:
            if all(fragment in line for fragment in fragments):
                return subprocess.CompletedProcess(command, code, stdout, "")
        return subprocess.CompletedProcess(command, 0, "", "")


def run(argv=(), runner=None, tools=("az", "checkov")):
    out = io.StringIO()
    runner = runner or Fake()
    code = validate.main(list(argv), runner=runner, which=lambda name: f"/bin/{name}" if name in tools else None, out=out)
    rows = {}
    for line in out.getvalue().splitlines():
        if match := ROW.match(line):
            rows.setdefault(match["check"], []).append((match["status"], match["detail"]))
    return code, rows, getattr(runner, "calls", []), out.getvalue()


def test_real_runner_accepts_the_working_directory_every_step_passes(tmp_path):
    result = validate.run([sys.executable, "-c", "import os; print(os.getcwd())"], cwd=tmp_path)
    assert result.returncode == 0
    assert Path(result.stdout.strip()).resolve() == tmp_path.resolve()


def test_default_run_is_offline_and_reports_live_as_not_run():
    code, rows, calls, _ = run()
    assert code == 0
    assert [status for status, _ in rows["unit"]] == ["PASS"]
    assert rows["bicep"][0][0] == "PASS"
    assert rows["checkov"][0][0] == "PASS"
    assert rows["live"][0][0] == "NOT RUN"
    assert any("--ignore=tests/live" in call for call in calls)
    assert not any("--run-live" in call for call in calls)
    for call in calls:
        if call[0] == "az":
            assert call[1:3] in (["bicep", "build"], ["bicep", "build-params"]), call


def test_skipped_tests_are_reported_separately_and_not_as_pass():
    runner = Fake((["tests --ignore=tests/live"], 0, "SKIPPED [1] tests/x.py:3: needs kubectl\n300 passed, 11 skipped in 2s\n"))
    code, rows, _, out = run(runner=runner)
    assert code == 0
    assert rows["unit"] == [("PASS", "300 passed"), ("SKIPPED", "11 skipped (not counted as passed)")]
    assert "needs kubectl" in out


def test_failing_unit_tests_fail_the_run():
    runner = Fake((["tests --ignore=tests/live"], 1, "2 failed, 298 passed in 2s\n"))
    code, rows, _, _ = run(runner=runner)
    assert code == 1
    assert rows["unit"][0] == ("FAIL", "2 failed, 298 passed")


def test_missing_tools_are_not_run_rather_than_passed():
    code, rows, calls, _ = run(tools=())
    assert code == 0
    assert rows["bicep"][0][0] == "NOT RUN"
    assert rows["checkov"][0][0] == "NOT RUN"
    assert not any(call[0] in ("az", "checkov") for call in calls)


def test_bicep_failure_fails_and_skips_checkov():
    runner = Fake((["az bicep build --file"], 1, ""))
    code, rows, calls, _ = run(runner=runner)
    assert code == 1
    assert rows["bicep"][0][0] == "FAIL"
    assert rows["checkov"][0][0] == "NOT RUN"
    assert not any("checkov" in call[0] for call in calls)


def test_bicep_param_file_builds_with_placeholders_for_unset_variables(monkeypatch):
    monkeypatch.delenv("AZURE_LOCATION", raising=False)
    captured = {}

    def runner(command, **kwargs):
        if "build-params" in command:
            captured.update(kwargs.get("env") or {})
        return Fake()(command)

    run(runner=runner)
    assert captured.get("AZURE_LOCATION")
    assert captured.get("AKS_ADMIN_GROUP_OBJECT_ID")


def test_every_parameter_file_is_built(monkeypatch):
    monkeypatch.delenv("OPERATOR_IP_RANGES", raising=False)
    builds = {}

    def runner(command, **kwargs):
        if "build-params" in command:
            builds[command[command.index("--file") + 1]] = kwargs.get("env") or {}
        return Fake()(command)

    code, rows, _, _ = run(runner=runner)
    assert code == 0
    assert set(builds) == {"infra/parameters/example.bicepparam", "infra/parameters/validation-spot.bicepparam"}
    assert builds["infra/parameters/validation-spot.bicepparam"].get("OPERATOR_IP_RANGES")
    assert "infra/parameters/validation-spot.bicepparam" in rows["bicep"][0][1]


def test_failing_parameter_file_is_named():
    runner = Fake((["build-params", "validation-spot.bicepparam"], 1, ""))
    code, rows, _, _ = run(runner=runner)
    assert code == 1
    assert rows["bicep"][0][0] == "FAIL"
    assert "validation-spot.bicepparam" in rows["bicep"][0][1]


def test_new_checkov_finding_fails_with_its_id():
    runner = Fake((["checkov"], 1, checkov_report(*ACCEPTED, "CKV_AZURE_999")))
    code, rows, _, _ = run(runner=runner)
    assert code == 1
    assert rows["checkov"][0][0] == "FAIL"
    assert "CKV_AZURE_999" in rows["checkov"][0][1]


def test_unreadable_checkov_output_fails():
    runner = Fake((["checkov"], 2, "Traceback: boom"))
    code, rows, _, _ = run(runner=runner)
    assert code == 1
    assert rows["checkov"][0][0] == "FAIL"


def test_accepted_checkov_findings_are_the_ones_judged_in_guide_01():
    guide = (ROOT / "docs/guides/01-prerequisites.md").read_text()
    judged = set(re.findall(r"^\| (CKV_AZURE_\d+) \|", guide, re.MULTILINE))
    assert ACCEPTED and set(ACCEPTED) <= judged


def test_live_runs_the_guarded_live_suite(tmp_path):
    context = tmp_path / "outputs.json"
    context.write_text("{}")
    runner = Fake((["tests/live", "--run-live"], 0, "7 passed, 2 skipped in 90s\n"))
    code, rows, calls, _ = run(["--live", "--context", str(context)], runner=runner)
    assert code == 0
    live = next(call for call in calls if "--run-live" in call)
    assert live[live.index("--context") + 1] == str(context)
    assert rows["live"] == [("PASS", "7 passed"), ("SKIPPED", "2 skipped (not counted as passed)")]


def test_all_skipped_live_run_is_not_reported_as_run(tmp_path):
    context = tmp_path / "outputs.json"
    context.write_text("{}")
    runner = Fake((["tests/live", "--run-live"], 0, "9 skipped in 1s\n"))
    code, rows, _, _ = run(["--live", "--context", str(context)], runner=runner)
    assert code == 3
    assert rows["live"][0][0] == "NOT RUN"


def test_live_failure_fails_the_run(tmp_path):
    context = tmp_path / "outputs.json"
    context.write_text("{}")
    runner = Fake((["tests/live", "--run-live"], 1, "1 failed, 6 passed in 90s\n"))
    code, rows, _, _ = run(["--live", "--context", str(context)], runner=runner)
    assert code == 1
    assert rows["live"][0][0] == "FAIL"


@pytest.mark.parametrize(
    "argv", [["--live"], ["--live", "--context", "/nonexistent/outputs.json"], ["--context", "x.json"], ["--unknown"]]
)
def test_invalid_arguments_are_usage_errors_and_run_nothing(argv):
    runner = Fake()
    with pytest.raises(SystemExit) as raised:
        run(argv, runner=runner)
    assert raised.value.code == 2
    assert runner.calls == []


def test_wrapper_passes_arguments_to_the_python_core():
    result = subprocess.run(["bash", str(ROOT / "scripts/validate.sh"), "--live"], capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert "--context" in result.stderr
