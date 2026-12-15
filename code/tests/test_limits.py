"""Every run must end, whatever the models, the quota or the data do.

These use the real client, graph, specialists and checker. Only the network is fake.
"""
import json
from pathlib import Path

import groq
import httpx
import pytest

from app import evidence
from app.graph import investigate
from app.llm import MAX_REQUESTS, MAX_RUN_S, ModelClient
from app.tools import IncidentTools

ROOT = Path(__file__).resolve().parents[2]
tools = IncidentTools(ROOT)


def reply(content=None, calls=()):
    return httpx.Response(200, json={
        "id": "1", "object": "chat.completion", "created": 1, "model": "m",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {
            "role": "assistant", "content": content, "tool_calls": [
                {"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
                for i, (n, a) in enumerate(calls)] or None}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})


def fail(status, code="x", **headers):
    return httpx.Response(status, headers=headers, json={"error": {"message": "m", "code": code}})


def step(action, services=(), decision=None):
    return reply(json.dumps({"action": action, "services": list(services), "why": "w", "decision": decision}))


GUESS = {"decision": "rollback", "reason_code": "DEPLOY_REGRESSION", "root_cause_service": "checkout-api",
         "root_cause_ref": "DEP-3037", "summary": "s"}
ALERTING = ["checkout-api"]


def is_orchestrator(body):
    return "tools" not in body


# What a badly behaved model or service does on every single request.
MISBEHAVIOUR = {
    "always guesses without checking": lambda b: step("decide", decision=GUESS),
    "always asks for the same specialist": lambda b: step("telemetry", ALERTING) if is_orchestrator(b)
    else reply(calls=[("submit_finding", {})]),
    "specialists only chat": lambda b: step("telemetry", ALERTING) if is_orchestrator(b) else reply("Hello!"),
    "specialists look up forever": lambda b: step("telemetry", ALERTING) if is_orchestrator(b)
    else reply(calls=[("get_telemetry", {"services": ALERTING})]),
    "answers nothing": lambda b: reply(""),
    "answers broken JSON": lambda b: reply('{"action": '),
    "malformed tool calls": lambda b: step("telemetry", ALERTING) if is_orchestrator(b)
    else fail(400, "tool_use_failed"),
    "server errors": lambda b: fail(503),
    "rate limit that never clears": lambda b: fail(429, **{"retry-after": "30"}),
    "daily limit reached": lambda b: fail(429, **{"retry-after": "5000"}),
    "no retry time given": lambda b: fail(429),
}


def run_against(behave, tmp_path, gemini, data=tools, alert_id="ALR-0137"):
    """Run one alert on a fake network and clock. Returns the last step, requests sent and seconds passed."""
    sent, now = [], [0.0]

    def handle(request):
        sent.append(request.url.path)
        now[0] += 1
        assert len(sent) < 500, "this run does not stop"
        return behave(json.loads(request.content))

    def sleep(seconds):
        now[0] += seconds

    sdk = groq.Groq(api_key="k", base_url="http://test", max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(handle)))
    client = ModelClient("t", trace_dir=tmp_path, client=sdk, gemini=sdk if gemini else None,
                         sleep=sleep, clock=lambda: now[0])
    return investigate(client, data, alert_id)["steps"][-1], len(sent), now[0]


@pytest.mark.parametrize("gemini", [False, True], ids=["groq only", "with gemini"])
@pytest.mark.parametrize("name", MISBEHAVIOUR)
def test_run_always_ends_by_escalating(name, gemini, tmp_path):
    last, requests, seconds = run_against(MISBEHAVIOUR[name], tmp_path, gemini)
    assert last["failed"] and last["decision"]["decision"] == "escalate"
    assert seconds <= MAX_RUN_S + 1
    if "limit" not in name and "retry time" not in name:  # rate-limited requests cost no quota
        assert requests <= MAX_REQUESTS


def submit_always_fails(body):
    """The look-up works, but Groq rejects every finding. This is what once made ALR-0131 repeat itself."""
    if is_orchestrator(body):
        seen = json.loads(body["messages"][1]["content"])["findings"]
        done = [f["agent"] for f in seen]
        services = json.loads(body["messages"][1]["content"])["services"]
        for agent in ("telemetry", "provider", "change"):
            if agent not in done:
                return step(agent, services)
        return step("decide", decision={"decision": "revert_config", "reason_code": "CONFIG_CHANGE", "summary": "s",
                                        "root_cause_service": "inventory-service", "root_cause_ref": "CHG-7021"})
    if any(m["role"] == "tool" for m in body["messages"]):
        return fail(400, "tool_use_failed")
    tool = body["tools"][0]["function"]["name"]
    return reply(calls=[(tool, {"services": json.loads(body["messages"][1]["content"])["services_to_check"]})])


def test_run_still_finds_the_cause_when_findings_cannot_be_written(tmp_path):
    last, requests, _ = run_against(submit_always_fails, tmp_path, gemini=True, alert_id="ALR-0131")
    assert last["decision"]["root_cause_ref"] == "CHG-7021" and "failed" not in last
    assert requests <= MAX_REQUESTS


def test_budget_stops_a_run_that_keeps_making_progress_look_possible(tmp_path):
    """Slow specialists that use every turn: each part is within its own cap, the total is not."""
    asked = []

    def behave(body):
        if not is_orchestrator(body):
            return reply("thinking...")
        asked.append(1)
        return step(["telemetry", "provider", "change", "capacity"][(len(asked) - 1) % 4], ALERTING)

    last, requests, _ = run_against(behave, tmp_path, gemini=True)
    assert last["failed"] and requests <= MAX_REQUESTS


def test_circular_dependencies_end(pack):
    looped = pack("INSERT INTO dependencies VALUES ('inventory-service', 'web-frontend', 1)",
                  "INSERT INTO dependencies VALUES ('auth-service', 'auth-service', 1)")
    services = evidence.scope(looped, "ALR-0164")["services"]
    assert len(services) == len(set(services)) == 8


def test_service_without_metrics_is_not_enough_data(pack):
    empty = pack("DELETE FROM metrics WHERE service='checkout-api'")
    facts = evidence.telemetry(empty, "checkout-api", "2026-10-12T17:00")
    assert (facts["enough_data"], facts["onset"], facts["abnormal_now"]) == (False, None, False)
    signals = evidence.capacity(empty, "checkout-api", "2026-10-12T17:00")
    assert not signals["memory_leak"] and not signals["load_saturation"]


def test_service_that_never_was_healthy_has_no_start_time(pack):
    broken = pack("UPDATE metrics SET error_rate_pct=50 WHERE service='checkout-api'")
    facts = evidence.telemetry(broken, "checkout-api", "2026-10-12T17:00")
    assert facts["abnormal_now"] and facts["onset"] is None


def test_service_without_a_runbook_is_still_diagnosed(pack, tmp_path):
    (tmp_path / "pack" / "docs" / "runbooks" / "checkout-api.md").unlink()
    facts = evidence.telemetry(pack(), "checkout-api", "2026-10-12T17:00")
    assert facts["onset"] == "2026-10-12T16:55"
    assert "checkout-api" in evidence.scope(pack(), "ALR-0137")["services"]


def test_unreadable_metrics_end_the_run(pack, tmp_path):
    damaged = pack("DROP TABLE metrics")
    behave = MISBEHAVIOUR["specialists look up forever"]
    last, requests, _ = run_against(behave, tmp_path, gemini=True, data=damaged)
    assert last["failed"] and requests <= MAX_REQUESTS
