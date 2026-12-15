"""Policy evidence for the specialist agents, one function per specialist.

The agents choose which of these to call and what the results mean. The time
arithmetic and thresholds live here because models get them wrong.
"IPn" refers to the rules in docs/incident_policy.md.
"""
import re
from statistics import median

from .tools import minutes_between, shift

LOOKBACK_MIN = 60        # IP2, IP4
MIN_COVERAGE = 30        # IP2: fewer readings than this means most of the hour is missing
SUPPORT_MIN = 15         # IP5
BUCKET_MIN = 15          # smoothing window for memory and load
MIN_BUCKET_ROWS = 8      # a smoothing window needs more than half of its minutes
LOAD_RATIO = 1.5         # IP8 says "well above normal" without giving a number


def scope(tools, alert_id):
    """The alert, every service that could explain it (IP4, IP6), and what can be done about each."""
    alert = tools.alert(alert_id)
    services = [alert["service"], *tools.dependencies(alert["service"])]
    providers = {name: _outside_provider(tools, name) for name in services}
    return {"alert": alert, "services": services,
            "outside_providers": {name: p for name, p in providers.items() if p},
            "allowed_fixes": {name: sorted(tools.fixes(name)) for name in services}}


def _runbook(tools, service):
    try:
        return tools.document(runbook_name(service))
    except FileNotFoundError:
        return ""  # a service without a runbook can still be diagnosed from its metrics


def _outside_provider(tools, service):
    match = re.search(r"\*\*Outside provider:\*\* *([^\n·]+)", _runbook(tools, service))
    return match[1].strip() if match else None


def runbook_name(service):
    return f"runbooks/{service}.md"


def telemetry(tools, service, at):
    """Is there enough data (IP2), and when did the service start to go wrong (IP5)?"""
    by_time = {row["ts"]: row for row in tools.metrics(service, at)}
    coverage = sum(shift(at, -i) in by_time for i in range(1, LOOKBACK_MIN + 1))
    normal = _normal_latency(tools, service, by_time, at)

    def abnormal(row):
        return row["error_rate_pct"] > 3 or bool(normal and row["p95_latency_ms"] > 2 * normal)

    now = by_time.get(at)
    onset = None
    if now and abnormal(now):
        # Walk back through the abnormal run that is still going on at alert time.
        ts = at
        while ts in by_time and abnormal(by_time[ts]):
            ts = shift(ts, -1)
        # If the run reaches a gap in the data, its first minute is unknown.
        if ts in by_time:
            onset = shift(ts, 1)
    return {
        "service": service,
        "minutes_present": coverage,
        "enough_data": coverage >= MIN_COVERAGE,
        "current": now,
        "normal_p95_ms": normal,
        "abnormal_now": bool(now and abnormal(now)),
        "onset": onset,
    }


def provider_incidents(tools, services, at):
    """Outside incidents overlapping the hour before the alert (IP3)."""
    return [row for name in services for row in tools.outages(name, at)]


def change_evidence(tools, service, at):
    """Changes in the look-back (IP4), each marked supported or not by timing (IP5)."""
    onset = telemetry(tools, service, at)["onset"]
    changes = tools.changes(service, at)
    for change in changes:
        change["supported"] = is_supported(change["ts"], onset)
        change["timing"] = _timing(change["ts"], onset)
    return {"service": service, "onset": onset, "changes": changes}


def is_supported(changed_at, onset):
    """IP5: the problem starts within 15 minutes after the change, never before it."""
    return bool(onset) and shift(onset, -SUPPORT_MIN) <= changed_at <= onset


def _timing(changed_at, onset):
    """The timing in words, because models misstate it when left to work it out."""
    if not onset:
        return "this service has no problem start time, so timing can't support the change"
    gap = minutes_between(changed_at, onset)
    if gap < 0:
        return f"made {-gap} minutes after this service's problem had already started"
    return f"this service's problem started {gap} minutes after the change"


def capacity(tools, service, at):
    """Memory leak (IP7) and load (IP8) signals."""
    rows = tools.metrics(service, at)
    return {"service": service, **_memory(rows, at), **_load(tools, service, rows, at)}


def _normal_latency(tools, service, by_time, at):
    match = re.search(r"p95 latency around (\d+) ms", _runbook(tools, service), re.I)
    if match:
        return int(match[1])
    earlier = [r["p95_latency_ms"] for ts, r in by_time.items() if ts < shift(at, -LOOKBACK_MIN)]
    return median(earlier) if earlier else None


def _bucket(rows, end, field):
    """Median of the 15 minutes ending at `end`, or None if too many are missing."""
    start = shift(end, 1 - BUCKET_MIN)
    values = [r[field] for r in rows if start <= r["ts"] <= end]
    return median(values) if len(values) >= MIN_BUCKET_ROWS else None


def _memory(rows, at):
    # Nine 15-minute medians, so the first and last are two hours apart.
    trend = [_bucket(rows, shift(at, -BUCKET_MIN * i), "mem_pct") for i in range(8, -1, -1)]
    current = next((r["mem_pct"] for r in rows if r["ts"] == at), None)
    climbing = None not in trend and all(a < b for a, b in zip(trend, trend[1:]))
    return {"mem_pct": current, "memory_trend": trend,
            "memory_leak": bool(climbing and current is not None and current > 90)}


def _load(tools, service, rows, at):
    cpu, rps = _bucket(rows, at, "cpu_pct"), _bucket(rows, at, "rps")
    # Traffic has a strong daily cycle, so compare with the same time on earlier days.
    normal, basis = tools.usual_rps(service, shift(at, 1 - BUCKET_MIN), at), "same time on earlier days"
    if normal is None:
        earlier = [r["rps"] for r in rows if r["ts"] < shift(at, -LOOKBACK_MIN)]
        normal, basis = (median(earlier) if earlier else None), "two hours before the look-back"
    ratio = round(rps / normal, 2) if rps is not None and normal else None
    return {"cpu_pct_15m": cpu, "rps_15m": rps, "normal_rps": normal, "normal_rps_basis": basis,
            "traffic_ratio": ratio,
            "load_saturation": bool(cpu is not None and cpu > 90 and ratio and ratio >= LOAD_RATIO)}
