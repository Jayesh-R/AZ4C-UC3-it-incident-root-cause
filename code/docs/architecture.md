# Agents, tools and data

```mermaid
flowchart TD
    case([Case: alert ID]) --> scope[Look up alert, dependencies,<br/>providers, allowed fixes]
    scope --> orch{{Orchestrator<br/>gpt-oss-120b}}

    orch -->|picks one| tel[Telemetry agent]
    orch -->|picks one| prov[Provider agent]
    orch -->|picks one| chg[Change agent]
    orch -->|picks one| cap[Capacity agent]

    tel --> t1[get_telemetry]
    prov --> t2[get_provider_incidents]
    chg --> t3[get_changes]
    cap --> t4[get_capacity]

    t1 & t2 & t3 & t4 --> data[(ops.sqlite and docs/<br/>read-only)]

    orch -->|decides| check[Policy checker<br/>plain Python]
    check -->|rejected, with the reason| orch
    check -->|accepted| result[Result file]
    check -->|accepted| mock[(mock_system/<br/>ticket and fix)]
```

Each specialist's finding is checked against its tool's result and then returns to the orchestrator, which chooses again. The specialists use gpt-oss-20b. Gemini takes over any model call that Groq can't answer.

## One run: ALR-0131

checkout-api raised the alert, but the cause is in inventory-service.

```mermaid
sequenceDiagram
    participant O as Orchestrator
    participant T as Telemetry
    participant P as Provider
    participant C as Change
    participant K as Checker
    O->>T: Check checkout-api and its dependencies
    T-->>O: inventory-service failed first (02:20), then checkout-api (02:25)
    O->>P: Any incident at TextRelay or PayNimbus?
    P-->>O: None
    O->>C: Any changes on the failing services?
    C-->>O: CHG-7021 supported (3 min before). DEP-3034 not (made after the start)
    O->>K: revert_config CHG-7021 on inventory-service
    K-->>O: Accepted
```

## Where each part lives

| File | Part |
| --- | --- |
| `app/__main__.py` | Commands |
| `app/graph.py` | Orchestrator and routing |
| `app/agents.py` | The four specialists and the check on their findings |
| `app/evidence.py` | Policy arithmetic behind the tools |
| `app/tools.py` | Read-only access to the tables and documents |
| `app/checker.py` | Policy check on the decision |
| `app/llm.py` | Model calls, retries, fallback, limits and the call log |
| `app/result.py`, `app/store.py` | Result file, score and tickets |
