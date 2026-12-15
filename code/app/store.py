"""Writes the final decision to the mock systems. Nothing else in the app writes there."""
import json
from datetime import datetime


def save_decision(folder, alert, result, approved):
    """Open a ticket, and log the fix only if it may run (IP11)."""
    waiting = result["needs_human"] and not approved
    escalated = result["decision"] == "escalate"
    status = "escalated" if escalated else "awaiting_approval" if waiting else "approved"
    ticket = {
        "ticket_id": f"INC-{result['trace_id']}",
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "alert_id": alert["alert_id"], "severity": alert["severity"], "service": alert["service"],
        "status": status,
        **{k: result[k] for k in ("case_id", "decision", "reason_code", "root_cause_service", "root_cause_ref",
                                  "summary", "next_step", "citations", "needs_human", "diagnosis_failed",
                                  "failure_reason", "trace_id")}}
    _append(folder / "itsm_incidents.jsonl", ticket)
    if not escalated and not waiting:
        _append(folder / "ops_actions.jsonl", {
            "ticket_id": ticket["ticket_id"], "logged_at": ticket["created_at"], "action": result["decision"],
            "service": result["fix_target"], "ref": result["root_cause_ref"],
            "approved_by": "auto-approve" if result["needs_human"] else "not required",
            "trace_id": result["trace_id"]})
    return ticket


def _append(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(record, ensure_ascii=False) + "\n")
