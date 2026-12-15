"""Entry point for your system. Run these from the code/ folder:

    python -m app run --case ../samples/UC3-S01.json --out out/UC3-S01.json
    python -m app run --case <case.json> --out <result.json> --auto-approve
    python -m app approve <run_id> --action approve|reject|change
    python -m app eval --cases tests/cases

One run: app/graph.py investigates, app/result.py builds the result, app/store.py saves it.

eval writes tests/score.json when it runs tests/cases, in this format:
    {"cases": 20, "score": 85.0, "per_case": [{"case_id": "...", "score": 1.0}]}
score is 0 to 100; each per_case score is 0 to 1.
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import jsonschema

from .graph import investigate
from .llm import ModelClient, ModelError
from .result import build_result, compare
from .store import save_decision
from .tools import IncidentTools

CODE_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = CODE_DIR.parent


def load_env_file(path: Path) -> None:
    """Load KEY=value lines from code/.env. Variables already set take priority."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():  # -sig: some Windows editors add a BOM
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


load_env_file(CODE_DIR / ".env")

DATA_DIR = Path(os.environ.get("DATA_DIR") or REPO_DIR)  # blank means not set


MOCK_SYSTEM = REPO_DIR / "mock_system"


def run_case(case: dict, auto_approve: bool, report=print) -> dict:
    """Run one case end to end and return its result (format: ../schema/result.schema.json)."""
    case_id = case["case_id"]
    trace_id = f"{re.sub(r'[^A-Za-z0-9-]', '_', case_id)}-{datetime.now():%Y%m%d%H%M%S}-{uuid4().hex[:4]}"
    state = investigate(ModelClient(trace_id), IncidentTools(DATA_DIR), case["input"]["alert_id"], report)
    result = build_result(case_id, trace_id, state)
    schema = json.loads((DATA_DIR / "schema" / "result.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(result, schema)
    ticket = save_decision(MOCK_SYSTEM, state["scope"]["alert"], result, auto_approve)
    report(f"saved ticket {ticket['ticket_id']} ({ticket['status']})")
    return result


def approve(run_id: str, action: str) -> None:
    """Resume a paused run with the person's decision."""
    sys.exit("The approval step belongs to Part B and is not part of this submission.")


def score_case(result: dict, expected: dict) -> float:
    """Score one result against its expected answer, from 0 to 1.

    A run that failed scores 0. Otherwise it would pass every case whose right answer is to escalate.
    """
    if result["diagnosis_failed"]:
        return 0.0
    checks = compare(result, expected)
    return sum(checks.values()) / len(checks)


def cmd_run(args) -> None:
    case = json.loads(Path(args.case).read_text(encoding="utf-8"))
    try:
        result = run_case(case, args.auto_approve)
    except (LookupError, ModelError) as error:
        sys.exit(f"{case.get('case_id', args.case)} could not run: {error}")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{result['decision']} / {result['reason_code']} -> {out}")
    if result["diagnosis_failed"]:
        print(f"The diagnosis did not finish: {result['failure_reason']}")


def _short_progress(line: str) -> None:
    print(f"  {line.splitlines()[0][:110]}", flush=True)


def cmd_eval(args) -> None:
    cases_dir = Path(args.cases).resolve()
    expected_dir = cases_dir / "expected"
    if not expected_dir.is_dir():
        expected_dir = cases_dir.parent / "expected"
    per_case = []
    for case_file in sorted(cases_dir.glob("*.json")):
        case = json.loads(case_file.read_text(encoding="utf-8"))
        expected = json.loads((expected_dir / case_file.name).read_text(encoding="utf-8"))
        print(f"{case['case_id']} running", flush=True)
        try:
            result = run_case(case, auto_approve=True, report=_short_progress)
            out = CODE_DIR / "out" / case_file.name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
            score = score_case(result, expected)
            wrong = [field for field, right in compare(result, expected).items() if not right]
            if wrong:
                print(f"  wrong: {', '.join(wrong)}")
            if result["diagnosis_failed"]:
                print(f"  the diagnosis did not finish: {result['failure_reason']}")
        except Exception as e:
            print(f"{case['case_id']}: {type(e).__name__}: {e}", file=sys.stderr)
            score = 0.0
        per_case.append({"case_id": case["case_id"], "score": score})
        print(f"{case['case_id']}  {score:.2f}")
    total = round(100 * sum(c["score"] for c in per_case) / len(per_case), 1) if per_case else 0.0
    print(f"Score: {total}% over {len(per_case)} cases")
    if cases_dir.is_relative_to(CODE_DIR / "tests"):
        report = {"cases": len(per_case), "score": total, "per_case": per_case}
        (CODE_DIR / "tests" / "score.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


def cmd_approve(args) -> None:
    approve(args.run_id, args.action)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app", description="UC3: IT incident root-cause desk")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="run one case end to end and write the result")
    p.add_argument("--case", required=True, help="case JSON file")
    p.add_argument("--out", required=True, help="where to write the result JSON")
    p.add_argument("--auto-approve", action="store_true", help="approve at the approval step without waiting")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("eval", help="run every case in a folder and print the score")
    p.add_argument("--cases", required=True, help="folder of case JSON files")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("approve", help="resume a paused run")
    p.add_argument("run_id")
    p.add_argument("--action", required=True, choices=["approve", "reject", "change"])
    p.set_defaults(func=cmd_approve)

    args = parser.parse_args()
    # The Windows console can't show every character a model writes. Print "?" instead of crashing.
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
    if not (DATA_DIR / "data" / "ops.sqlite").is_file():
        sys.exit(f"No data pack at {DATA_DIR.resolve()}. Set DATA_DIR to the folder that holds data/ and docs/.")
    args.func(args)


if __name__ == "__main__":
    main()
