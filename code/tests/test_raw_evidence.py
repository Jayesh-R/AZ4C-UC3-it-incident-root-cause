"""The raw facts behind the expected answers of cases T11 to T18.

Read straight from the CSV files with nothing imported from app/, so a mistake in the app can't
hide a mistake in an expected answer. "Bad" is IP5: errors above 3%, or p95 above twice the
normal level given in the service's runbook.
"""
import csv
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MINUTE = timedelta(minutes=1)
NORMAL_P95 = {"auth-service": 45, "inventory-service": 60, "notification-service": 80, "order-service": 140,
              "payment-adapter": 310, "web-frontend": 180}


def table(name):
    with (ROOT / "data" / "csv" / f"{name}.csv").open(encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file))


@pytest.fixture(scope="module")
def metrics():
    return {(r["service"], datetime.fromisoformat(r["ts"])): r for r in table("metrics")}


# case: readings in the hour before, first bad minute, changes in that hour on the service or anything
# it depends on, and why the policy gives the expected answer
FACTS = {
    "UC3-T11": (1, None, [], "IP2: 59 of 60 readings are missing"),
    "UC3-T12": (60, "06:56", ["DEP-3054"], "IP5: errors start 2 minutes after the deployment"),
    "UC3-T13": (60, None, [], "IP7: memory climbs for two hours to 96.8%, with no errors and no change"),
    "UC3-T14": (60, "14:10", ["CHG-7041"], "IP5: errors start 5 minutes after the change"),
    "UC3-T15": (60, "07:44", ["DEP-3007"], "IP5: errors start 4 minutes after the deployment"),
    "UC3-T16": (60, "06:21", [], "IP9: a real fault with no change, leak or load to explain it"),
    "UC3-T17": (60, "02:56", [], "IP4 and IP9: the search-service deployments are over two hours old"),
    "UC3-T18": (60, "18:01", [], "IP4 and IP9: CHG-7008 on inventory-service is 89 minutes old"),
}


@pytest.mark.parametrize("case_id", FACTS)
def test_raw_facts(case_id, metrics):
    readings, first_bad, changes, _ = FACTS[case_id]
    alert_id = json.loads((ROOT / f"code/tests/cases/{case_id}.json").read_text(encoding="utf-8"))["input"]["alert_id"]
    alert = next(a for a in table("alerts") if a["alert_id"] == alert_id)
    service, at = alert["service"], datetime.fromisoformat(alert["fired_at"])

    assert sum((service, at - MINUTE * i) in metrics for i in range(1, 61)) == readings

    def bad(minute):
        row = metrics.get((service, minute))
        return row and (float(row["error_rate_pct"]) > 3 or float(row["p95_latency_ms"]) > 2 * NORMAL_P95[service])

    if first_bad:
        start = at
        while bad(start - MINUTE):
            start -= MINUTE
        assert bad(at) and start.strftime("%H:%M") == first_bad

    reachable = [service]
    for name in reachable:
        reachable += [d["depends_on"] for d in table("dependencies")
                      if d["service"] == name and d["depends_on"] not in reachable]
    recent = [r["deploy_id"] for r in table("deployments")
              if r["service"] in reachable and at - 60 * MINUTE <= datetime.fromisoformat(r["deployed_at"]) < at]
    recent += [r["change_id"] for r in table("config_changes")
               if r["service"] in reachable and at - 60 * MINUTE <= datetime.fromisoformat(r["changed_at"]) < at]
    assert recent == changes

    # No provider problem explains any of these (IP3).
    assert not [r for r in table("external_status") if r["service_affected"] in reachable
                and datetime.fromisoformat(r["start_at"]) < at
                and datetime.fromisoformat(r["end_at"]) >= at - 60 * MINUTE]


def test_memory_in_t13_climbs_for_two_hours(metrics):
    at = datetime(2026, 10, 9, 13, 23)
    levels = [float(metrics["notification-service", at - MINUTE * i]["mem_pct"]) for i in (120, 90, 60, 30, 0)]
    assert levels == sorted(levels) and levels[0] < 85 and levels[-1] > 90


def test_tempting_changes_in_t17_and_t18_are_outside_the_hour():
    deployed = {r["deploy_id"]: r["deployed_at"] for r in table("deployments")}
    changed = {r["change_id"]: r["changed_at"] for r in table("config_changes")}
    assert (deployed["DEP-3046"], deployed["DEP-3047"]) == ("2026-10-15T00:13", "2026-10-15T00:33")  # alert 02:58
    assert changed["CHG-7008"] == "2026-10-06T16:34"  # alert 18:03
