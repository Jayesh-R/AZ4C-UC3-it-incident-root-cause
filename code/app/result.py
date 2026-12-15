"""Turns a finished run into the result file, and scores results against expected answers.

Facts come from the evidence the agents gathered. Only `summary` and `plan` are model text.
"""
from .checker import FAILED_SUMMARY, policy_answer
from .evidence import runbook_name

NEEDS_APPROVAL = {"rollback", "revert_config", "restart"}  # IP11


def build_result(case_id, trace_id, state):
    scope, results, last = state["scope"], state["results"], state["steps"][-1]
    alert, decision = scope["alert"], last["decision"]
    service, ref = decision["root_cause_service"], decision["root_cause_ref"]
    rule, _, missing = policy_answer(scope, results)
    failure = _failure(last, results, missing)
    rule = "IP9" if failure else rule
    return {
        "case_id": case_id,
        "decision": decision["decision"],
        "reason_code": decision["reason_code"],
        "amount": None,  # this use case has no amounts
        "citations": [alert["alert_id"], *([ref] if ref else []),
                      runbook_name(service or alert["service"]), f"incident_policy.md#{rule}"],
        "needs_human": decision["decision"] in NEEDS_APPROVAL,
        "trace_id": trace_id,
        "root_cause_service": service,
        "root_cause_ref": ref,
        "fix_target": service if decision["decision"] != "escalate" else None,
        "timeline": _timeline(alert, results),
        "summary": FAILED_SUMMARY if failure else decision["summary"],
        "next_step": "Diagnose this alert by hand." if failure else _next_step(rule, alert["service"], ref),
        "plan": [{k: step[k] for k in ("action", "services", "why")} for step in state["steps"]],
        "diagnosis_failed": failure is not None,
        "failure_reason": failure,
    }


def _failure(last, results, missing):
    """The technical reason a run ended without a real diagnosis, or None.

    The result schema has no reason code for this, so such a run also says INSUFFICIENT_EVIDENCE.
    """
    if last.get("failed"):
        return last["why"]
    if missing:  # the decision was accepted only because a required check could not be done
        agent, services = missing
        errors = [r["error"] for r in results if r["agent"] == agent and "error" in r]
        return f"{agent} could not check {services}: {errors[-1] if errors else 'no specialist runs left'}"
    return None


def _timeline(alert, results):
    events = {(alert["fired_at"], alert["service"], f"{alert['alert_id']} fired: {alert['metric']} {alert['value']}")}
    for result in results:
        for service, facts in result["evidence"].items():
            if result["agent"] == "telemetry" and facts["onset"]:
                events.add((facts["onset"], service, "errors or latency started to go wrong"))
            elif result["agent"] == "provider":
                events.update((row["start_at"], service, f"{row['provider']}: {row['status']}") for row in facts)
            elif result["agent"] == "change":
                events.update((c["ts"], service, f"{c['ref']} {c['kind']}: {c['detail']}") for c in facts["changes"])
    return [{"ts": ts, "service": service, "event": event} for ts, service, event in sorted(events)]


def _next_step(rule, service, ref):
    if rule == "IP2":
        return f"Ask the {service} team to restore monitoring."
    if rule == "IP3" and ref:
        return f"Open a ticket with {ref}."
    return None


def compare(result, expected):
    """Each scored field and whether it is right. `amount` counts only when there is one."""
    checks = {
        "decision": result["decision"] == expected["decision"],
        "reason_code": result["reason_code"] in expected["reason_code"],
        "must_cite": set(expected["must_cite"]) <= set(result["citations"]),
        "needs_human": result["needs_human"] == expected["needs_human"],
    }
    if result["amount"] is not None or expected.get("amount") is not None:
        checks["amount"] = result["amount"] == expected.get("amount")
    return checks
