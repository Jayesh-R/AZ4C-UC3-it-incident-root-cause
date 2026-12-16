# How I used AI coding tools

## Tools

- **Claude Code** (Claude Opus 5.5, in VS Code) for planning, code, tests and documents.
- TODO: list any other AI tools you used, or delete this line.

## What Claude Code did

| Area | Use |
| --- | --- |
| Planning | Read the brief and the pack, and proposed the architecture and the order of work |
| Data tools and evidence | Reviewed the first version of `tools.py` and `evidence.py`, then reworked them into one tool per specialist |
| Agents, orchestrator, model client, checker, commands | Wrote the code and tests |
| Test cases | Proposed the 18 cases and their expected answers from the incident policy |
| Documents | Drafted the README, the diagram and this file |

## Problems found along the way

- The Change agent picked the right change but described its timing wrongly. The tool now states the timing in words.
- I ran one alert myself and it stopped making progress. The Telemetry agent was copying too much data into its answer and the small model broke the JSON. Findings are now short, and each run has a hard limit on requests and time.
- My first eval of all 18 cases scored 88.9%. Two cases got no answer because Gemini was overloaded while Groq was out of quota. The app now has a second fallback model and waits longer.
- The tests failed when I ran them from the repository root. They now run from any folder.

## What I checked or changed myself

TODO, in your own words. For example:

- how the first version of `tools.py` and `evidence.py` was written
- which runs you did yourself and what you compared
- which expected answers you checked by hand against the policy and the data
- anything you changed or decided against
