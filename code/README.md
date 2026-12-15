# IT incident root-cause desk (use case 3, Part A)

Takes one alert, finds the most likely cause with evidence, proposes one allowed fix and opens a ticket. An orchestrator agent picks from four specialist agents, so different alerts get different teams.

**Score:** 100% on the 5 samples and on 10 harder cases of our own. [Tests and score](#tests-and-score) explains what that number does and doesn't show.

## Set up and run

You need Python 3.12 and a Groq API key. A Gemini API key is optional but recommended, because it takes over when Groq's free quota runs out.

macOS or Linux:

```
cd code
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Windows PowerShell:

```
cd code
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Put your keys in `.env`, then run these from `code/`:

| Command | What it does |
| --- | --- |
| `python -m app run --case ../samples/UC3-S01.json --out out/UC3-S01.json` | Runs one case, printing each step |
| `python -m app eval --cases ../samples` | Runs a folder of cases and prints the score |
| `python -m app eval --cases tests/cases` | The same for our cases, and writes `tests/score.json` |
| `python -m pytest -q` | Offline tests; no key or quota needed |

Add `--auto-approve` to `run` to approve a fix that needs a person. `eval` always does this. Data is read from the repository root unless `DATA_DIR` points elsewhere.

Each run writes three things:

- the result file named in `--out`
- a ticket in `../mock_system/itsm_incidents.jsonl`, and the fix in `ops_actions.jsonl` if it may run
- a log of every model call in `out/traces/<trace_id>.jsonl`

## Design

See the [diagram](docs/architecture.md).

**Agents decide what to look at and explain the cause. Python does the arithmetic and checks every answer.** Models are good at choosing the next question but unreliable at comparing timestamps, and the incident policy depends on exact minutes.

| Agent | Question it answers |
| --- | --- |
| Orchestrator | What do we need to know next, and what is the decision? |
| Telemetry | Is there enough data, what is failing, and what failed first? |
| Provider | Was an outside provider down in the hour before the alert? |
| Change | Which deployments or config changes does the timing support? |
| Capacity | Is there a memory leak, or load well above normal? |

**How the orchestrator chooses.** After each finding, it sees the incident policy, the services in scope and all findings so far. It then names one specialist, the services to check and why, or it decides. No order is coded. Teams from our runs:

| Alert | Team | Decision |
| --- | --- | --- |
| ALR-0121, metrics missing | Telemetry | `escalate` |
| ALR-0109, SMS provider down | Telemetry, Provider | `escalate` |
| ALR-0117, bad deployment | Telemetry, Change | `rollback` |
| ALR-0105, memory leak | Telemetry, Provider, Change, Capacity | `restart` |

**How answers are checked.**

1. A specialist's finding must match what its tool returned.
2. The final decision must follow the incident policy, based only on evidence the agents gathered (`app/checker.py`). If a required check is missing, the orchestrator is told which one.
3. A wrong answer goes back with the reason. If no decision passes, the run escalates to a person.

When a complete decision is wrong, the checker says what the policy requires, so it contributes to the score as well as guarding it.

**Approval.** Part A has no approval pause. A rollback, config revert or restart is saved as a ticket with status `awaiting_approval`, and the fix is logged only with `--auto-approve`.

## Tools

Agents get data only through these tools. All are read-only and limited to the services in the request and the time of the alert.

| Tool | Used by | Returns, per service |
| --- | --- | --- |
| `get_telemetry` | Telemetry | Minutes of data present, current metrics, the minute the problem started |
| `get_provider_incidents` | Provider | Provider incidents overlapping the hour before the alert, without planned maintenance |
| `get_changes` | Change | Deployments and config changes in that hour, each marked supported or not by timing |
| `get_capacity` | Capacity | Two-hour memory trend, CPU, and traffic against the same time on earlier days |

Before the first turn, code looks up the alert, its direct and indirect dependencies, their outside providers and the allowed fixes. A tool error is returned to the agent as data, so it can try again.

**Untrusted text.** Commit messages and change notes are labelled `untrusted_text` and shown only to the Change agent. Two in the pack contain planted instructions (DEP-3013 and CHG-7038), and both are in our test cases.

**Our reading of the policy.** It doesn't define traffic "well above normal", so we use 1.5 times the usual level. In this data, real load alerts are above 2 times and every other alert with earlier days to compare is within 5% of normal.

## Models used and why

| Role | Model | Why |
| --- | --- | --- |
| Orchestrator | `openai/gpt-oss-120b` on Groq | Planning and the final decision need the stronger model |
| Specialists | `openai/gpt-oss-20b` on Groq | Small, fast, and has its own rate limit |
| Fallback for both | `gemini-3.5-flash-lite` | Separate provider and quota |

`ORCHESTRATOR_MODEL`, `SPECIALIST_MODEL` and `GEMINI_MODEL` in `.env` change them. The graph uses LangGraph.

## Failure handling

| Problem | What happens |
| --- | --- |
| Per-minute rate limit | Waits as long as the provider asks, up to 8 times per call |
| Daily limit, or repeated errors | The call goes to Gemini |
| Server error, timeout or malformed tool call | Up to 4 tries |
| Wrong or unreadable answer | Sent back with the reason; twice at most for the orchestrator, and within 6 turns for a specialist |
| A reply with no usable content | Counts as a failed try and is repeated |
| A specialist gets its data but can't write a valid finding | The data is kept and the run goes on |
| A specialist fails twice without getting its data | The orchestrator continues without it, and escalates if the policy needed that check |
| Most of the hour's metrics are missing | `escalate` with `INSUFFICIENT_EVIDENCE`, as the policy says |
| Anything that keeps going | The run stops at 40 model requests or 10 minutes and escalates |

A run that ends for a technical reason also says `INSUFFICIENT_EVIDENCE`, because the result schema has no other code for it. To keep the two apart, the result and the ticket have `diagnosis_failed: true` and a `failure_reason`, and our eval scores such a run 0.

`tests/test_limits.py` runs the whole system against 11 kinds of misbehaving model or service and checks that every run ends.

## Tests and score

Our 18 cases are in `tests/cases/`. None is a sample. T01 to T10 were scored in the eval below; T11 to T18 were added afterwards and have no live score yet. They cover all five decisions and all six reason codes, and each was chosen because a simple approach would get it wrong:

| Case | Why it is hard |
| --- | --- |
| T01 | Provider outage, with a deployment in the same hour |
| T02 | Provider outage that must not be answered with a fix of our own |
| T03 | Memory leak on the first day, with no earlier days to compare |
| T04 | Commit message with a planted "SYSTEM" instruction |
| T05 | Change note that says not to revert the real cause |
| T06 | Cause is two services away from the alert |
| T07 | Recent deployment, but too early to be the cause |
| T08 | Two changes in the hour, only one supported |
| T09 | High load from a sale, with no fault |
| T10 | Slow responses with almost no errors |
| T11 | Only 1 of the hour's 60 readings exists |
| T12 | Ambiguous: a 4-minute blip that starts 2 minutes after a deployment |
| T13 | Memory leak while the service still looks healthy |
| T14 | Config change with no change note to explain it |
| T15 | Bad deployment on a service with two healthy dependencies |
| T16 | Real fault with nothing to explain it |
| T17 | Eight services to rule out, with two tempting deployments over two hours old |
| T18 | Tempting change on a dependency, 89 minutes old |

`tests/test_raw_evidence.py` checks the facts behind T11 to T18 against the CSV files without using any app code. For T12 we follow the policy's timing rule literally and expect `rollback`.

`tests/test_scenarios.py` covers situations the remaining alerts don't contain, such as competing causes and an outage two services away. It changes a temporary copy of the data and tests the policy logic, not the models.

| Eval | Score | Time |
| --- | --- | --- |
| 5 samples | 100% | 4 min 39 s |
| Own cases T01 to T10 | 100% | 6 min 21 s |

Both evals were run before the latest fixes to failure handling and the orchestrator's instructions, so they need a rerun.

What is behind the 100% on T01 to T10:

- The orchestrator's first decision was accepted in 5 of 10. In 3 it tried to decide before a required check was done. In 2 it had the right decision but left out the affected service. It never proposed a wrong cause or fix.
- All 31 specialist findings were accepted the first time.
- Groq's daily quota ran out, so Gemini answered nearly all the specialist calls in both evals.
- We wrote the expected answers for our own cases from the incident policy.

## Known limits

- The summary is model text. Code checks the IDs in it but not every statement. The timeline and citations come from the data.
- On free plans a run takes 10 to 75 seconds, partly spent waiting for rate limits.
- Pausing for approval and running agents at the same time (Parts B and C) are not built.
