"""Specialist behaviour with scripted model replies, so no key or quota is needed."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from app.agents import MAX_TURNS, run_specialist
from app.llm import ModelError
from app.tools import IncidentTools

tools = IncidentTools(Path(__file__).resolve().parents[2])


class ScriptedClient:
    """Each reply is a list of (tool name, arguments) calls."""

    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def chat(self, agent, messages, tools=None):
        self.seen.append((list(messages), tools))
        return NS(content=None, tool_calls=[
            NS(id=f"c{i}", function=NS(name=name, arguments=args if isinstance(args, str) else json.dumps(args)))
            for i, (name, args) in enumerate(self.replies.pop(0))])

    def last_message(self):
        return self.seen[-1][0][-1]["content"]


def run(name, client, alert_id, *services, data=tools):
    return run_specialist(name, client, data, tools.alert(alert_id), services)


def change(service, ref):
    return {"service": service, "ref": ref}


LOOK = ("get_changes", {"services": ["checkout-api"]})
GOOD = ("submit_finding", {"supported_changes": [change("checkout-api", "CHG-7038")],
                           "unsupported_changes": [], "summary": "s"})


def test_finding_is_returned_with_its_evidence():
    result = run("change", ScriptedClient([LOOK], [GOOD]), "ALR-0162", "checkout-api")
    assert result["finding"]["supported_changes"][0]["ref"] == "CHG-7038"
    assert result["evidence"]["checkout-api"]["onset"] == "2026-10-17T15:11"


def test_prefixed_tool_names_are_understood():
    client = ScriptedClient([("functions.get_changes", LOOK[1])], [("functions.submit_finding", GOOD[1])])
    run("change", client, "ALR-0162", "checkout-api")
    assert len(client.seen) == 2


def test_each_specialist_sees_only_its_own_tool():
    client = ScriptedClient([LOOK], [GOOD])
    run("change", client, "ALR-0162", "checkout-api")
    assert [t["function"]["name"] for t in client.seen[0][1]] == ["get_changes", "submit_finding"]


def test_wrong_finding_is_sent_back_then_corrected():
    wrong = ("submit_finding", {"supported_changes": [], "unsupported_changes": [], "summary": "s"})
    client = ScriptedClient([LOOK], [wrong], [GOOD])
    run("change", client, "ALR-0162", "checkout-api")
    assert "CHG-7038" in client.last_message()


@pytest.mark.parametrize("first,problem", [
    ([GOOD], "not checked"),
    ([LOOK, GOOD], "read the tool results first"),
    ([("get_changes", {"services": ["auth-service"]})], "not in scope"),
    ([("get_changes", "{bad")], "JSONDecodeError"),
    ([("get_telemetry", {"services": ["checkout-api"]})], "unknown tool"),
    ([], "Use your tools"),
])
def test_bad_replies_are_explained_and_recovered(first, problem):
    client = ScriptedClient(first, [LOOK], [GOOD])
    run("change", client, "ALR-0162", "checkout-api")
    assert problem in client.seen[1][0][-1]["content"]


def test_failed_tool_is_reported_to_the_model():
    class Flaky:
        def __getattr__(self, name):
            raise OSError("disk")
    client = ScriptedClient([LOOK], [GOOD], *[[GOOD]] * (MAX_TURNS - 2))
    result = run("change", client, "ALR-0162", "checkout-api", data=Flaky())
    assert "no valid finding" in result["error"] and result["evidence"] == {}
    assert "OSError" in client.seen[1][0][-1]["content"]


def test_evidence_survives_when_the_finding_fails():
    class FailsAfterLookUp(ScriptedClient):
        def chat(self, *args, **kwargs):
            if not self.replies:
                raise ModelError("tool_use_failed")
            return super().chat(*args, **kwargs)
    result = run("change", FailsAfterLookUp([LOOK]), "ALR-0162", "checkout-api")
    assert result["error"] == "tool_use_failed" and "finding" not in result
    assert result["evidence"]["checkout-api"]["changes"][0]["ref"] == "CHG-7038"


@pytest.mark.parametrize("name,alert,service,tool,wrong,right", [
    ("telemetry", "ALR-0121", "order-service", "get_telemetry",
     {"failing_services": ["order-service"], "services_without_enough_data": [], "first_failing_service": None},
     {"failing_services": ["order-service"], "services_without_enough_data": ["order-service"],
      "first_failing_service": None}),
    ("provider", "ALR-0109", "notification-service", "get_provider_incidents",
     {"incidents": []},
     {"incidents": [{"service": "notification-service", "provider": "TextRelay SMS gateway"}]}),
    ("capacity", "ALR-0105", "order-service", "get_capacity",
     {"memory_leak_services": [], "load_saturated_services": ["order-service"]},
     {"memory_leak_services": ["order-service"], "load_saturated_services": []}),
])
def test_findings_must_match_the_evidence(name, alert, service, tool, wrong, right):
    look = (tool, {"services": [service]})
    client = ScriptedClient([look], [("submit_finding", {**wrong, "summary": "s"})],
                            [("submit_finding", {**right, "summary": "s"})])
    assert run(name, client, alert, service)["finding"] == {**right, "summary": "s"}
    assert len(client.seen) == 3


def test_first_failing_service_has_the_earliest_onset():
    services = ("checkout-api", "inventory-service")
    replies = [[("submit_finding", {"failing_services": list(services), "services_without_enough_data": [],
                                    "first_failing_service": s, "summary": "s"})] for s in services]
    client = ScriptedClient([("get_telemetry", {"services": list(services)})], *replies)
    result = run("telemetry", client, "ALR-0131", *services)
    assert result["finding"]["first_failing_service"] == "inventory-service"
    assert "earliest onset" in client.last_message()
