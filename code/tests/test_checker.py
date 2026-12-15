"""The policy check, on evidence from the supplied pack."""
from pathlib import Path

import pytest

from app import evidence
from app.agents import SPECIALISTS
from app.checker import NOTHING_FOUND, find_problem, policy_answer
from app.tools import IncidentTools

tools = IncidentTools(Path(__file__).resolve().parents[2])
ROLLBACK, REVERT = ("rollback", "DEPLOY_REGRESSION"), ("revert_config", "CONFIG_CHANGE")
RESTART, SCALE = ("restart", "MEMORY_LEAK"), ("scale_up", "LOAD_SATURATION")
PROVIDER, UNKNOWN = ("escalate", "EXTERNAL_PROVIDER"), ("escalate", "INSUFFICIENT_EVIDENCE", None, None)

# The policy's answer for each alert. The five samples agree with the pack's expected answers.
ANSWERS = {
    "ALR-0105": (*RESTART, "order-service", None),
    "ALR-0109": (*PROVIDER, "notification-service", "TextRelay SMS gateway"),
    "ALR-0110": (*ROLLBACK, "order-service", "DEP-3007"),
    "ALR-0117": (*ROLLBACK, "inventory-service", "DEP-3013"),
    "ALR-0122": (*REVERT, "order-service", "CHG-7014"),
    "ALR-0127": (*RESTART, "notification-service", None),
    "ALR-0128": (*PROVIDER, "payment-adapter", "PayNimbus payment gateway"),
    "ALR-0131": (*REVERT, "inventory-service", "CHG-7021"),
    "ALR-0137": (*ROLLBACK, "checkout-api", "DEP-3037"),
    "ALR-0143": (*REVERT, "payment-adapter", "CHG-7023"),
    "ALR-0144": (*SCALE, "search-service", None),
    "ALR-0154": (*SCALE, "checkout-api", None),
    "ALR-0155": (*ROLLBACK, "web-frontend", "DEP-3052"),
    "ALR-0159": (*ROLLBACK, "payment-adapter", "DEP-3054"),
    "ALR-0162": (*REVERT, "checkout-api", "CHG-7038"),
    "ALR-0164": (*ROLLBACK, "payment-adapter", "DEP-3058"),
    "ALR-0168": (*REVERT, "auth-service", "CHG-7041"),
    **{f"ALR-{n}": UNKNOWN for n in ("0114", "0121", "0126", "0129", "0130", "0134", "0139", "0147", "0148",
                                     "0149", "0153")},
}


def gather(alert_id, *agents):
    """Scope and full evidence from the named specialists (all of them by default)."""
    scope = evidence.scope(tools, alert_id)
    return scope, [{"agent": name, "evidence": {
        s: SPECIALISTS[name].look_up(tools, s, scope["alert"]["fired_at"]) for s in scope["services"]}}
        for name in agents or SPECIALISTS]


def answer(decision, reason, service, ref, summary="s"):
    return {"decision": decision, "reason_code": reason, "root_cause_service": service,
            "root_cause_ref": ref, "summary": summary}


def test_every_alert_is_covered():
    assert {r["alert_id"] for r in tools._rows("SELECT alert_id FROM alerts")} == set(ANSWERS)


@pytest.mark.parametrize("alert_id", ANSWERS)
def test_right_answer_passes_and_is_the_only_one(alert_id):
    scope, results = gather(alert_id)
    assert find_problem(answer(*ANSWERS[alert_id]), scope, results) is None
    assert len(policy_answer(scope, results)[1]) == 1


@pytest.mark.parametrize("alert_id,wrong,rule", [
    ("ALR-0121", (*ROLLBACK, "order-service", "DEP-3014"), "IP2"),
    ("ALR-0109", (*ROLLBACK, "notification-service", "DEP-3005"), "IP3"),
    ("ALR-0131", (*ROLLBACK, "checkout-api", "DEP-3034"), "IP6"),
    ("ALR-0162", UNKNOWN, "IP5"),
    ("ALR-0129", (*ROLLBACK, "search-service", "DEP-3028"), "IP9"),
    ("ALR-0144", (*RESTART, "search-service", None), "IP8"),
])
def test_wrong_answers_are_rejected_with_the_rule(alert_id, wrong, rule):
    assert find_problem(answer(*wrong), *gather(alert_id)).startswith(rule)


@pytest.mark.parametrize("gathered,needed", [
    (["provider"], "ask telemetry"),
    (["telemetry"], "ask provider"),
    (["telemetry", "provider"], "ask change"),
])
def test_missing_checks_are_named(gathered, needed):
    assert needed in find_problem(answer(*ANSWERS["ALR-0131"]), *gather("ALR-0131", *gathered))


def test_checks_that_cannot_matter_are_not_demanded():
    assert find_problem(answer(*UNKNOWN), *gather("ALR-0121", "telemetry")) is None
    # Nothing is failing in ALR-0105, so no change could be supported.
    assert find_problem(answer(*ANSWERS["ALR-0105"]), *gather("ALR-0105", "telemetry", "provider", "capacity")) is None


def test_unavailable_specialist_means_escalate():
    scope, results = gather("ALR-0137", "telemetry")
    assert find_problem(answer(*ANSWERS["ALR-0137"]), scope, results, {"provider"}).startswith("IP3 could not")
    assert find_problem({**NOTHING_FOUND, "summary": "s"}, scope, results, {"provider"}) is None


def test_fix_that_is_not_allowed_goes_to_a_person():
    scope, results = gather("ALR-0144")
    scope["allowed_fixes"]["search-service"].remove("scale_up")
    assert find_problem(answer(*SCALE, "search-service", None), scope, results)
    assert find_problem(answer("escalate", "LOAD_SATURATION", "search-service", None), scope, results) is None


def test_made_up_ids_in_the_summary_are_rejected():
    scope, results = gather("ALR-0137")
    assert "DEP-9999" in find_problem(answer(*ANSWERS["ALR-0137"], "Not DEP-9999."), scope, results)
    assert find_problem(answer(*ANSWERS["ALR-0137"], "ALR-0137 came from DEP-3037."), scope, results) is None
