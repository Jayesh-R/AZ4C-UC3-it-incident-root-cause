"""The result file, the tickets and the score."""
import json
from pathlib import Path

import jsonschema
import pytest

import app.__main__ as cli
from app.result import build_result, compare
from app.store import save_decision
from test_checker import ANSWERS, answer, gather

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / "schema" / "result.schema.json").read_text(encoding="utf-8"))


def finished(alert_id):
    scope, results = gather(alert_id)
    step = {"action": "decide", "services": [], "why": "w", "decision": answer(*ANSWERS[alert_id])}
    return {"scope": scope, "results": results, "steps": [step]}


def result_for(alert_id, case_id="C1"):
    return build_result(case_id, "t1", finished(alert_id))


def records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


@pytest.mark.parametrize("alert_id", ANSWERS)
def test_results_fit_the_schema(alert_id):
    jsonschema.validate(result_for(alert_id), SCHEMA)


@pytest.mark.parametrize("sample", sorted((ROOT / "samples").glob("*.json")), ids=lambda p: p.stem)
def test_right_decisions_get_full_marks_on_the_samples(sample):
    case = json.loads(sample.read_text(encoding="utf-8"))
    expected = json.loads((ROOT / "samples" / "expected" / sample.name).read_text(encoding="utf-8"))
    result = result_for(case["input"]["alert_id"], case["case_id"])
    assert cli.score_case(result, expected) == 1
    assert (result["root_cause_service"], result["root_cause_ref"]) == (
        expected["root_cause_service"], expected["root_cause_ref"])


def test_score_counts_each_wrong_field():
    expected = {"decision": "rollback", "reason_code": ["CONFIG_CHANGE"], "amount": None,
                "must_cite": ["ALR-0143", "CHG-0000"], "needs_human": True}
    result = result_for("ALR-0143")
    assert compare(result, expected) == {"decision": False, "reason_code": True, "must_cite": False,
                                         "needs_human": True}
    assert cli.score_case(result, expected) == 0.5


def failed_runs():
    """The two ways a run can end without a diagnosis, on an alert whose right answer is to escalate."""
    stopped = finished("ALR-0129")
    stopped["steps"][-1].update(failed=True, why="out of quota")
    unchecked = finished("ALR-0129")
    unchecked["results"] = [{"agent": "telemetry", "services": ["search-service"], "error": "tool_use_failed",
                             "evidence": {}}] * 2
    return {"out of quota": stopped, "tool_use_failed": unchecked}


@pytest.mark.parametrize("reason", ["out of quota", "tool_use_failed"])
def test_technical_failure_is_visible_and_scores_nothing(tmp_path, reason):
    state = failed_runs()[reason]
    result = build_result("UC3-T07", "t1", state)
    jsonschema.validate(result, SCHEMA)
    assert result["diagnosis_failed"] and reason in result["failure_reason"]
    assert "did not finish" in result["summary"] and "by hand" in result["next_step"]
    expected = json.loads((ROOT / "code/tests/expected/UC3-T07.json").read_text(encoding="utf-8"))
    assert all(compare(result, expected).values()) and cli.score_case(result, expected) == 0

    ticket = save_decision(tmp_path, state["scope"]["alert"], result, approved=True)
    assert ticket["diagnosis_failed"] and reason in ticket["failure_reason"]
    assert not (tmp_path / "ops_actions.jsonl").exists()


def test_real_lack_of_evidence_is_not_a_failure():
    for alert_id in ("ALR-0121", "ALR-0129"):
        result = result_for(alert_id)
        assert not result["diagnosis_failed"] and result["failure_reason"] is None


def test_timeline_is_in_order_and_citations_name_the_evidence():
    result = result_for("ALR-0131")
    times = [e["ts"] for e in result["timeline"]]
    assert times == sorted(times)
    assert [e["event"][:8] for e in result["timeline"]] == ["CHG-7021", "errors o", "errors o", "DEP-3034", "ALR-0131"]
    assert result["citations"] == ["ALR-0131", "CHG-7021", "runbooks/inventory-service.md", "incident_policy.md#IP6"]


def test_next_step_follows_the_policy():
    assert "restore monitoring" in result_for("ALR-0121")["next_step"]
    assert "PayNimbus" in result_for("ALR-0128")["next_step"]
    assert result_for("ALR-0137")["next_step"] is None


@pytest.mark.parametrize("alert_id,approved,status,actions", [
    ("ALR-0137", False, "awaiting_approval", 0),
    ("ALR-0137", True, "approved", 1),
    ("ALR-0144", False, "approved", 1),
    ("ALR-0121", True, "escalated", 0),
])
def test_fixes_are_logged_only_when_they_may_run(tmp_path, alert_id, approved, status, actions):
    state = finished(alert_id)
    save_decision(tmp_path, state["scope"]["alert"], build_result("C1", "t1", state), approved)
    ticket, = records(tmp_path / "itsm_incidents.jsonl")
    assert ticket["status"] == status
    assert len(records(tmp_path / "ops_actions.jsonl")) == actions


def test_run_command_writes_the_result_and_ticket(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "MOCK_SYSTEM", tmp_path / "mock")
    monkeypatch.setattr(cli, "ModelClient", lambda trace_id: None)
    monkeypatch.setattr(cli, "investigate", lambda client, tools, alert_id, report: finished(alert_id))
    out = tmp_path / "new" / "r.json"
    monkeypatch.setattr("sys.argv", ["app", "run", "--case", str(ROOT / "samples" / "UC3-S01.json"), "--out", str(out)])
    cli.main()
    result = json.loads(out.read_text(encoding="utf-8"))
    assert (result["case_id"], result["decision"], result["needs_human"]) == ("UC3-S01", "rollback", True)
    assert records(tmp_path / "mock" / "itsm_incidents.jsonl")[0]["trace_id"] == result["trace_id"]


def test_unknown_alert_gives_a_clear_message(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ModelClient", lambda trace_id: None)
    case = tmp_path / "c.json"
    case.write_text('{"case_id": "X", "input": {"alert_id": "ALR-9999"}}', encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["app", "run", "--case", str(case), "--out", str(tmp_path / "o.json")])
    with pytest.raises(SystemExit, match="Unknown alert ID"):
        cli.main()


@pytest.mark.parametrize("case_file", sorted((ROOT / "code" / "tests" / "cases").glob("*.json")), ids=lambda p: p.stem)
def test_our_cases_agree_with_the_policy_and_are_not_samples(case_file):
    case = json.loads(case_file.read_text(encoding="utf-8"))
    expected = json.loads((case_file.parents[1] / "expected" / case_file.name).read_text(encoding="utf-8"))
    alert_id = case["input"]["alert_id"]
    assert cli.score_case(result_for(alert_id, case["case_id"]), expected) == 1
    assert ANSWERS[alert_id][2:] == (expected["root_cause_service"], expected["root_cause_ref"])
    assert all(alert_id not in p.read_text(encoding="utf-8") for p in (ROOT / "samples").glob("*.json"))
