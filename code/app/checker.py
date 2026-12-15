"""Checks a proposed decision against docs/incident_policy.md, using only evidence the agents gathered.

It never looks anything up. If a check the policy requires is missing, it says which one, and the
orchestrator has to go and get it. "IPn" refers to the policy's rules.
"""
import re

NOTHING_FOUND = {"decision": "escalate", "reason_code": "INSUFFICIENT_EVIDENCE",
                 "root_cause_service": None, "root_cause_ref": None}
# Used when the models failed, so nobody mistakes a technical failure for a finding about the incident.
FAILED_SUMMARY = "The automatic diagnosis did not finish, so no cause was established and a person needs to look."
REASON_FOR_KIND = {"deployment": "DEPLOY_REGRESSION", "config_change": "CONFIG_CHANGE"}


def find_problem(decision, scope, results, unavailable=()):
    """Why the decision can't stand, or None. `unavailable` names specialists that can't be asked again."""
    rule, accepted, missing = policy_answer(scope, results)
    if missing:
        agent, services = missing
        if agent not in unavailable:
            return f"{rule} is not settled: ask {agent} about {services} before deciding"
        # The check can't be done, so nothing can be concluded.
        rule, accepted = f"{rule} could not be checked ({agent} is unavailable), so IP9", [NOTHING_FOUND]
    if {k: decision[k] for k in NOTHING_FOUND} not in accepted:
        return f"{rule} applies, so the answer must be {' or '.join(map(str, accepted))}"
    unknown = set(re.findall(r"\b(?:ALR|DEP|CHG)-\d+", decision["summary"])) - _known_ids(scope, results)
    return f"the summary mentions {sorted(unknown)}, which is not in the findings" if unknown else None


def policy_answer(scope, results):
    """Apply the policy in order. Returns (rule, accepted answers, missing check or None)."""
    alerting, services = scope["alert"]["service"], scope["services"]
    seen = _evidence(results)

    def unchecked(agent, wanted):
        return [s for s in wanted if s not in seen[agent]]

    telemetry = seen["telemetry"]
    if alerting not in telemetry:
        return "IP2", [], ("telemetry", [alerting])
    if not telemetry[alerting]["enough_data"]:
        return "IP2", [NOTHING_FOUND], None

    if todo := unchecked("provider", scope["outside_providers"]):
        return "IP3", [], ("provider", todo)
    incidents = [(name, row["provider"]) for name, rows in seen["provider"].items() for row in rows]
    if incidents:
        return "IP3", [_answer("escalate", "EXTERNAL_PROVIDER", *incident) for incident in incidents], None

    if todo := unchecked("telemetry", services):
        return "IP6", [], ("telemetry", todo)
    # Only a service with a problem start time can have a supported change (IP5), and a dependency
    # counts only if it started failing before the alerting service did (IP6).
    onset = {name: telemetry[name]["onset"] for name in services if telemetry[name]["onset"]}
    suspects = [name for name in onset
                if name == alerting or alerting not in onset or onset[name] < onset[alerting]]
    if todo := unchecked("change", suspects):
        return "IP4", [], ("change", todo)
    supported = {name: [c for c in seen["change"][name]["changes"] if c["supported"]] for name in suspects}
    explained = [name for name in suspects if supported[name]]
    if explained:
        first = min(onset[name] for name in explained)
        return ("IP5" if onset.get(alerting) == first else "IP6"), [
            _fix(scope, change["fix"], REASON_FOR_KIND[change["kind"]], name, change["ref"])
            for name in explained if onset[name] == first for change in supported[name]], None

    capacity = seen["capacity"]
    leaking = [name for name in services if capacity.get(name, {}).get("memory_leak")]
    if leaking:
        return "IP7", [_fix(scope, "restart", "MEMORY_LEAK", name, None) for name in leaking], None
    if todo := unchecked("capacity", services):
        return "IP7", [], ("capacity", todo)
    if capacity[alerting]["load_saturation"]:
        return "IP8", [_fix(scope, "scale_up", "LOAD_SATURATION", alerting, None)], None
    return "IP9", [NOTHING_FOUND], None


def _answer(decision, reason, service, ref):
    return {"decision": decision, "reason_code": reason, "root_cause_service": service, "root_cause_ref": ref}


def _fix(scope, fix, reason, service, ref):
    """IP10: a fix that isn't allowed for the service goes to a person, with the cause still recorded."""
    return _answer(fix if fix in scope["allowed_fixes"][service] else "escalate", reason, service, ref)


def _evidence(results):
    seen = {name: {} for name in ("telemetry", "provider", "change", "capacity")}
    for result in results:
        seen[result["agent"]].update(result["evidence"])
    return seen


def _known_ids(scope, results):
    changes = _evidence(results)["change"].values()
    return {scope["alert"]["alert_id"]} | {c["ref"] for facts in changes for c in facts["changes"]}
