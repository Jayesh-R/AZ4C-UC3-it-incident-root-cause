# IT incident root-cause desk (use case 3)

Takes one alert, finds the most likely cause with evidence, proposes one allowed fix and opens a ticket. An orchestrator agent picks from four specialist agents, so different alerts get different teams.

**Score:** 100% on the 5 samples and on 18 harder cases of our own. [Tests and score](#tests-and-score) explains what that number does and doesn't show.

## Set up and run

### 1. What you need

- **Python 3.12** and Git
- **A Groq API key**, free from [console.groq.com](https://console.groq.com) (API Keys, then Create API Key)
- **A Gemini API key**, free from [aistudio.google.com](https://aistudio.google.com) (Get API key). Optional but recommended: it takes over when Groq's free quota runs out.

The data comes with the repository. There is no database, server or Docker image to set up.

### 2. Install

Windows PowerShell:

```powershell
git clone https://github.com/Jayesh-R/AZ4C-UC3-it-incident-root-cause.git
cd AZ4C-UC3-it-incident-root-cause\code
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

macOS or Linux:

```bash
git clone https://github.com/Jayesh-R/AZ4C-UC3-it-incident-root-cause.git
cd AZ4C-UC3-it-incident-root-cause/code
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

### 3. Add your keys

Open `code/.env` and fill in these two lines. Leave the other settings as they are.

```
GROQ_API_KEY=your Groq key
GEMINI_API_KEY=your Gemini key
```

### 4. Check the install

```
python -m pytest -q
```

This needs no key and uses no quota. It should end with `246 passed`.

### 5. Run one alert

```
python -m app run --case ../samples/UC3-S01.json --out out/UC3-S01.json
```

It prints each specialist the orchestrator picks and why. For this case the last two lines should look like this:

```
saved ticket INC-UC3-S01-... (awaiting_approval)
rollback / DEPLOY_REGRESSION -> out/UC3-S01.json
```

Each run writes three things:

- the result file named in `--out`
- a ticket in `../mock_system/itsm_incidents.jsonl`, and the fix in `ops_actions.jsonl` if it may run
- a log of every model call in `out/traces/<trace_id>.jsonl`

### All commands

Run these from `code/` with the virtual environment active.

| Command | What it does |
| --- | --- |
| `python -m app run --case <case.json> --out <result.json>` | Runs one case |
| `python -m app run ... --auto-approve` | The same, and approves a fix that needs a person |
| `python -m app eval --cases ../samples` | Runs the 5 samples and prints the score (about 40 model calls) |
| `python -m app eval --cases tests/cases` | Runs our 18 cases and writes `tests/score.json` (about 180 model calls) |
| `python -m pytest -q` | Offline tests |

`eval` always approves. To use another copy of the data pack, set `DATA_DIR` to the folder that holds its `data/` and `docs/`:

- macOS or Linux: `DATA_DIR=/path/to/pack python -m app run ...`
- PowerShell: `$env:DATA_DIR = "C:\path\to\pack"`, then the command

### If something goes wrong

| What you see | What to do |
| --- | --- |
| PowerShell says running scripts is disabled | Run `Set-ExecutionPolicy -Scope Process Bypass`, then activate again |
| `GROQ_API_KEY is not set` | Add the key to `code/.env`, not `.env.example` |
| `No module named app` | Run the command from the `code/` folder |
| `No data pack at ...` | Correct `DATA_DIR`, or remove it to use the data in this repository |
| A run pauses | It is waiting for a free-plan rate limit and continues by itself |
| `The diagnosis did not finish` | The model services were unavailable or out of quota. Try again later. |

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
| ALR-0105, memory leak | Telemetry, Capacity, Provider | `restart` |
| ALR-0148, no cause found | Telemetry, Provider, Change, Capacity | `escalate` |

**How answers are checked.**

1. A specialist's finding must match what its tool returned.
2. The final decision must follow the incident policy, based only on evidence the agents gathered (`app/checker.py`). If a required check is missing, the orchestrator is told which one.
3. A wrong answer goes back with the reason. If no decision passes, the run escalates to a person.

When a complete decision is wrong, the checker says what the policy requires, so it contributes to the score as well as guarding it.

**Approval.** The app doesn't pause for approval. A rollback, config revert or restart is saved as a ticket with status `awaiting_approval`, and the fix is logged only with `--auto-approve`.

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
| Second fallback | `gemini-3.1-flash-lite` | One Gemini model can be overloaded while another still answers |

`ORCHESTRATOR_MODEL`, `SPECIALIST_MODEL`, `GEMINI_MODEL` and `GEMINI_BACKUP_MODEL` in `.env` change them. The graph uses LangGraph.

## Failure handling

| Problem | What happens |
| --- | --- |
| Per-minute rate limit | Waits as long as the provider asks, up to 8 times per call |
| Server error, timeout or malformed tool call | Up to 3 tries on that model, then the next one |
| Daily limit, or a request too large for the model | The next model, at once |
| A model is still busy after its tries | It is skipped for a minute |
| Every model is busy | Waits 15 and then 30 seconds, trying each busy model once more after each wait |
| Wrong or unreadable answer | Sent back with the reason; twice at most for the orchestrator, and within 6 turns for a specialist |
| A reply with no usable content | Counts as a failed try and is repeated |
| A specialist gets its data but can't write a valid finding | The data is kept and the run goes on |
| A specialist fails twice without getting its data | The orchestrator continues without it, and escalates if the policy needed that check |
| Most of the hour's metrics are missing | `escalate` with `INSUFFICIENT_EVIDENCE`, as the policy says |
| Anything that keeps going | The run stops at 40 model requests or 10 minutes and escalates |

A run that ends for a technical reason also says `INSUFFICIENT_EVIDENCE`, because the result schema has no other code for it. To keep the two apart, the result and the ticket have `diagnosis_failed: true` and a `failure_reason`, and our eval scores such a run 0.

`tests/test_limits.py` runs the whole system against 11 kinds of misbehaving model or service and checks that every run ends.

## Tests and score

Our 18 cases are in `tests/cases/`. None is a sample. They cover all five decisions and all six reason codes, and each was chosen because a simple approach would get it wrong:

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

| Eval, on the final code | Score | Time | Answered by |
| --- | --- | --- | --- |
| 5 samples | 100% | 3 min 31 s | Groq, all 42 calls |
| Our 18 cases | 100% | 18 min 23 s | Gemini, 179 of 183 calls, because Groq's daily quota had run out |

What is behind the 100%:

- The root-cause service and change were also right in all 23 cases, although the score doesn't count them.
- The orchestrator's first decision was accepted in 17 of 23. In the other 6 it tried to decide before a required check was done, and the checker sent it back. It never proposed a wrong cause or fix.
- All 65 specialist findings were accepted the first time.
- An earlier run of the 18 cases scored 88.9%. T05 and T14 got no answer because Gemini was overloaded while Groq was out of quota. The second fallback and the longer waits came from that. In the final run Gemini returned the same error 39 times and every case finished.
- The main Groq models have therefore been scored on the 5 samples, but hardly at all on our own cases.
- We wrote the expected answers for our own cases from the incident policy.

## Known limits

- The summary is model text. Code checks the IDs in it but not every statement. The timeline and citations come from the data.
- On free plans a run took 14 seconds to about 2 minutes, partly spent waiting for rate limits or busy models.
- The app doesn't pause for approval, and specialists run one at a time.
