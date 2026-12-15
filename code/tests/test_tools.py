"""Evidence checks against the supplied pack, independent of model credentials."""
import sqlite3
from pathlib import Path

import pytest

from app import evidence
from app.tools import IncidentTools, shift

tools = IncidentTools(Path(__file__).resolve().parents[2])


def load_alert(alert_id):
    found = evidence.scope(tools, alert_id)
    return found["alert"]["service"], found["alert"]["fired_at"], found["services"]


def supported_refs(service, at):
    return [c["ref"] for c in evidence.change_evidence(tools, service, at)["changes"] if c["supported"]]


class FakeTools:
    """Serves made-up metrics, to test gaps the pack doesn't contain."""

    def __init__(self, rows, usual=None):
        self.rows, self.usual = rows, usual

    def metrics(self, service, at):
        return self.rows

    def usual_rps(self, service, start, end):
        return self.usual


AT = "2026-10-05T08:00"


def metric_rows(minutes=180, **fields):
    """One row a minute up to AT. A field may be a number or a function of minutes before AT."""
    base = dict(error_rate_pct=0.3, p95_latency_ms=100, cpu_pct=50, mem_pct=50, rps=100) | fields
    return [{"ts": shift(AT, -i)} | {k: v(i) if callable(v) else v for k, v in base.items()}
            for i in range(minutes, -1, -1)]


def test_read_only():
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        tools._rows("UPDATE alerts SET severity=severity WHERE 0")


def test_unknown_alert():
    with pytest.raises(LookupError):
        tools.alert("absent")


def test_docs():
    assert "cache.ttl_s" in tools.document("change_notes/CHG-7021.md")
    assert tools.postmortems("service")
    with pytest.raises(ValueError):
        tools.document("../code/.env")


def test_dependency_graph():
    services = tools.dependencies("web-frontend")
    assert len(services) == len(set(services)) == 7
    assert "notification-service" in services


def test_scope_lists_providers_and_fixes():
    found = evidence.scope(tools, "ALR-0131")
    assert found["outside_providers"] == {"notification-service": "TextRelay SMS gateway",
                                          "payment-adapter": "PayNimbus payment gateway"}
    assert "scale_up" not in found["allowed_fixes"]["inventory-service"]
    assert evidence.scope(tools, "ALR-0168")["outside_providers"] == {}


@pytest.mark.parametrize("alert,root,ref", [
    ("ALR-0131", "inventory-service", "CHG-7021"),
    ("ALR-0164", "payment-adapter", "DEP-3058"),
])
def test_cascade(alert, root, ref):
    service, at, services = load_alert(alert)
    assert root in services
    assert evidence.telemetry(tools, root, at)["onset"] < evidence.telemetry(tools, service, at)["onset"]
    assert supported_refs(root, at) == [ref]
    assert supported_refs(service, at) == []


def test_provider_with_deployment():
    service, at, services = load_alert("ALR-0109")
    assert evidence.provider_incidents(tools, services, at)[0]["provider"].startswith("TextRelay")
    assert supported_refs(service, at) == ["DEP-3005"]


def test_maintenance_is_not_an_incident():
    assert evidence.provider_incidents(tools, ["payment-adapter"], "2026-10-13T16:00") == []


@pytest.mark.parametrize("time,expected", [("12:44", False), ("12:45", True), ("13:00", True), ("13:01", False)])
def test_change_boundaries(time, expected):
    assert evidence.is_supported("2026-10-12T" + time, "2026-10-12T13:00") is expected


def test_no_onset_supports_nothing():
    assert evidence.is_supported("2026-10-12T12:50", None) is False


def test_change_text_is_labelled_untrusted():
    service, at, _ = load_alert("ALR-0162")
    change = evidence.change_evidence(tools, service, at)["changes"][0]
    assert "must not be reverted" in change["untrusted_text"]
    assert change["supported"] and change["detail"] == "retry.max_attempts: 3 -> 0"


def test_change_timing_is_spelled_out():
    _, at, _ = load_alert("ALR-0131")
    cause, = evidence.change_evidence(tools, "inventory-service", at)["changes"]
    later, = evidence.change_evidence(tools, "checkout-api", at)["changes"]
    assert (cause["kind"], cause["fix"]) == ("config_change", "revert_config")
    assert "3 minutes after the change" in cause["timing"]
    assert "made 3 minutes after" in later["timing"] and later["kind"] == "deployment"


def test_change_without_a_note():
    service, at, _ = load_alert("ALR-0122")
    change = next(c for c in evidence.change_evidence(tools, service, at)["changes"] if c["ref"] == "CHG-7014")
    assert change["supported"] and change["untrusted_text"] is None


@pytest.mark.parametrize("alert,enough", [("ALR-0121", False), ("ALR-0134", False), ("ALR-0137", True)])
def test_data_coverage(alert, enough):
    service, at, _ = load_alert(alert)
    assert evidence.telemetry(tools, service, at)["enough_data"] is enough


def test_signals_fire_only_for_the_right_alerts():
    leaks, loads = set(), set()
    for row in tools._rows("SELECT alert_id, service, fired_at FROM alerts"):
        result = evidence.capacity(tools, row["service"], row["fired_at"])
        if result["memory_leak"]:
            leaks.add(row["alert_id"])
        if result["load_saturation"]:
            loads.add(row["alert_id"])
    assert leaks == {"ALR-0105", "ALR-0127"}
    assert loads == {"ALR-0144", "ALR-0154"}


def test_leak_survives_small_gaps_but_not_large_ones():
    rows = metric_rows(mem_pct=lambda i: 96 - 0.2 * i)
    few_missing = [r for n, r in enumerate(rows) if n % 10 != 5]  # keeps the alert minute
    assert evidence.capacity(FakeTools(few_missing, 100), "x", AT)["memory_leak"]
    hole = [r for r in rows if not shift(AT, -60) <= r["ts"] <= shift(AT, -30)]
    assert not evidence.capacity(FakeTools(hole, 100), "x", AT)["memory_leak"]


def test_high_but_flat_memory_is_not_a_leak():
    assert not evidence.capacity(FakeTools(metric_rows(mem_pct=95), 100), "x", AT)["memory_leak"]


def test_load_needs_sustained_cpu_and_traffic():
    busy = metric_rows(cpu_pct=95, rps=210)
    assert evidence.capacity(FakeTools(busy, 100), "x", AT)["load_saturation"]
    assert not evidence.capacity(FakeTools(busy, 200), "x", AT)["load_saturation"]  # usual traffic
    spike = metric_rows(cpu_pct=lambda i: 99 if i == 0 else 50, rps=lambda i: 300 if i == 0 else 100)
    assert not evidence.capacity(FakeTools(spike, 100), "x", AT)["load_saturation"]


def test_load_without_earlier_days_uses_the_hours_before():
    rows = metric_rows(cpu_pct=lambda i: 95 if i < 30 else 50, rps=lambda i: 210 if i < 30 else 100)
    result = evidence.capacity(FakeTools(rows), "x", AT)
    assert result["load_saturation"] and result["normal_rps"] == 100
