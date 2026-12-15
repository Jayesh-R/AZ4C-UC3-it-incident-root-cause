"""Situations the pack's alerts don't contain, built by changing a temporary copy of the data.

Each answer is worked out by hand from docs/incident_policy.md. These test the evidence and the
policy check, not the models.
"""
import pytest

from app import evidence
from app.agents import SPECIALISTS
from app.checker import policy_answer

PAYNIMBUS = "PayNimbus payment gateway"
CHECKOUT_DEPLOY = ("rollback", "DEPLOY_REGRESSION", "checkout-api", "DEP-3037")  # the normal answer for ALR-0137


def answers(tools, alert_id):
    """Every answer the policy accepts, given full evidence."""
    scope = evidence.scope(tools, alert_id)
    at = scope["alert"]["fired_at"]
    results = [{"agent": name, "evidence": {s: agent.look_up(tools, s, at) for s in scope["services"]}}
               for name, agent in SPECIALISTS.items()]
    _, accepted, missing = policy_answer(scope, results)
    assert missing is None
    return [tuple(a.values()) for a in accepted]


def outage(start, end, status="partial outage"):
    return f"INSERT INTO external_status VALUES ('{PAYNIMBUS}', 'payment-adapter', '{start}', '{end}', '{status}', 1)"


def config_change(ref, service, at):
    return f"INSERT INTO config_changes VALUES ('{ref}', '{service}', 'k', '1', '2', '{at}', 'x', 1)"


def set_metrics(service, start, end, values):
    return f"UPDATE metrics SET {values} WHERE service='{service}' AND ts BETWEEN '{start}' AND '{end}'"


def climbing_memory(service, start, end):
    """From about 70% up to 97% over the period."""
    share = f"(julianday(ts) - julianday('{start}')) / (julianday('{end}') - julianday('{start}'))"
    return set_metrics(service, start, end, f"mem_pct = 70 + 27 * {share}")


# Provider outages (IP3)

def test_provider_outage_two_services_away_beats_a_supported_deployment(pack):
    # web-frontend -> checkout-api -> payment-adapter, where DEP-3058 would otherwise be the cause.
    tools = pack(outage("2026-10-18T06:10", "2026-10-18T07:00"))
    assert answers(tools, "ALR-0164") == [("escalate", "EXTERNAL_PROVIDER", "payment-adapter", PAYNIMBUS)]


@pytest.mark.parametrize("end,status,counts", [
    ("2026-10-12T16:00", "degraded", True),       # ends exactly as the hour begins
    ("2026-10-12T15:59", "degraded", False),      # over before the hour begins
    ("2026-10-12T17:30", "maintenance", False),   # planned work is not an incident
])
def test_only_incidents_that_overlap_the_hour_count(pack, end, status, counts):
    result, = answers(pack(outage("2026-10-12T15:00", end, status)), "ALR-0137")
    assert result == (("escalate", "EXTERNAL_PROVIDER", "payment-adapter", PAYNIMBUS) if counts else CHECKOUT_DEPLOY)


# Cascades and competing causes (IP5, IP6)

def test_earlier_dependency_beats_a_supported_change_on_the_alerting_service(pack):
    # Both are supported by timing: CHG-7021 (inventory fails 02:20) and DEP-3034 moved to 02:24 (checkout 02:25).
    tools = pack("UPDATE deployments SET deployed_at='2026-10-12T02:24' WHERE deploy_id='DEP-3034'")
    assert answers(tools, "ALR-0131") == [("revert_config", "CONFIG_CHANGE", "inventory-service", "CHG-7021")]


def test_dependency_that_failed_later_is_not_the_cause(pack):
    # checkout-api fails at 16:55. inventory-service fails at 16:58, right after its own change.
    tools = pack(config_change("CHG-9001", "inventory-service", "2026-10-12T16:57"),
                 set_metrics("inventory-service", "2026-10-12T16:58", "2026-10-12T17:00", "error_rate_pct = 20"))
    assert answers(tools, "ALR-0137") == [CHECKOUT_DEPLOY]


def test_failing_dependency_without_a_change_does_not_hide_the_real_cause(pack):
    # IP6 needs a supported change on the dependency as well as an earlier failure.
    tools = pack(set_metrics("inventory-service", "2026-10-12T16:40", "2026-10-12T17:00", "error_rate_pct = 20"))
    assert answers(tools, "ALR-0137") == [CHECKOUT_DEPLOY]


def test_two_supported_changes_on_one_service_are_both_accepted(pack):
    # The policy doesn't rank them, and says being the most recent proves nothing (IP9).
    tools = pack(config_change("CHG-9002", "checkout-api", "2026-10-12T16:50"))
    assert set(answers(tools, "ALR-0137")) == {
        CHECKOUT_DEPLOY, ("revert_config", "CONFIG_CHANGE", "checkout-api", "CHG-9002")}


# Memory and load (IP7, IP8)

def test_supported_change_beats_a_memory_leak(pack):
    tools = pack(climbing_memory("checkout-api", "2026-10-12T14:00", "2026-10-12T17:00"))
    assert answers(tools, "ALR-0137") == [CHECKOUT_DEPLOY]


def test_leak_in_a_dependency_is_restarted_there(pack):
    tools = pack(climbing_memory("notification-service", "2026-10-06T15:03", "2026-10-06T18:03"))
    assert answers(tools, "ALR-0114") == [("restart", "MEMORY_LEAK", "notification-service", None)]


def test_leak_beats_load(pack):
    tools = pack(climbing_memory("search-service", "2026-10-14T03:45", "2026-10-14T06:45"))
    assert answers(tools, "ALR-0144") == [("restart", "MEMORY_LEAK", "search-service", None)]


def test_high_cpu_at_normal_traffic_is_not_load(pack):
    # About 220 requests a second is usual for search-service at this time of day.
    tools = pack(set_metrics("search-service", "2026-10-14T06:00", "2026-10-14T06:45", "rps = 220"))
    assert answers(tools, "ALR-0144") == [("escalate", "INSUFFICIENT_EVIDENCE", None, None)]


def test_load_on_a_dependency_is_not_the_alerting_services_load(pack):
    # IP8 is only about the alerting service.
    tools = pack(set_metrics("notification-service", "2026-10-06T17:30", "2026-10-06T18:03", "cpu_pct = 97, rps = 900"))
    assert answers(tools, "ALR-0114") == [("escalate", "INSUFFICIENT_EVIDENCE", None, None)]


# Missing data (IP2)

@pytest.mark.parametrize("first_kept,expected", [
    ("2026-10-12T16:30", CHECKOUT_DEPLOY),                              # 30 of 60: half, so not "most" missing
    ("2026-10-12T16:31", ("escalate", "INSUFFICIENT_EVIDENCE", None, None)),  # 29 of 60
])
def test_most_of_the_hour_missing_means_more_than_half(pack, first_kept, expected):
    tools = pack(f"DELETE FROM metrics WHERE service='checkout-api' AND ts BETWEEN '2026-10-12T16:00' AND "
                 f"'2026-10-12T16:59' AND ts < '{first_kept}'")
    assert answers(tools, "ALR-0137") == [expected]


def test_missing_data_outranks_a_provider_outage(pack):
    tools = pack(outage("2026-10-12T16:30", "2026-10-12T17:30"), "DELETE FROM metrics WHERE service='checkout-api'")
    assert answers(tools, "ALR-0137") == [("escalate", "INSUFFICIENT_EVIDENCE", None, None)]
