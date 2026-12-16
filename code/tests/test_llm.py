"""Model client behaviour with a fake server, so no key or quota is needed."""
import json

import groq
import httpx
import pytest

from app.llm import (LATE_WAITS, MAX_ATTEMPTS, MAX_CORRECTIONS, MAX_RATE_WAITS, REST_S, ModelClient, ModelError,
                     gemini_models, model_for)

SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"],
          "additionalProperties": False}
ASK = [{"role": "user", "content": "hi"}]


def ok(content="hello"):
    return httpx.Response(200, json={
        "id": "1", "object": "chat.completion", "created": 1, "model": "m",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}})


def fail(status, code="x", **headers):
    return httpx.Response(status, headers=headers, json={"error": {"message": "org_secret", "code": code}})


@pytest.fixture
def make(tmp_path):
    def build(*responses, gemini=False):
        queue, sent, waits, now = list(responses), [], [], [0.0]

        def handle(request):
            sent.append({**json.loads(request.content), "path": request.url.path})
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        def sleep(seconds):
            waits.append(seconds)
            now[0] += seconds

        sdk = groq.Groq(api_key="test", base_url="http://test", max_retries=0,
                        http_client=httpx.Client(transport=httpx.MockTransport(handle)))
        client = ModelClient("t1", trace_dir=tmp_path, client=sdk, gemini=sdk if gemini else None,
                             sleep=sleep, clock=lambda: now[0])
        client.now = now
        return client, sent, waits
    return build


def log(client):
    return [json.loads(line) for line in client.trace_path.read_text(encoding="utf-8").splitlines()]


def test_success_is_logged(make):
    client, _, waits = make(ok())
    assert client.chat("telemetry", ASK).content == "hello"
    entry, = log(client)
    assert (entry["agent"], entry["tokens_in"], entry["tokens_out"]) == ("telemetry", 5, 2)
    assert entry["messages"] == ASK and entry["response"]["content"] == "hello" and waits == []


def test_rate_limit_waits_as_told_and_logs_both_attempts(make):
    client, _, waits = make(fail(429, **{"retry-after": "7"}), ok())
    client.chat("telemetry", ASK)
    assert waits == [8]
    assert [e["attempt"] for e in log(client)] == [1, 2]
    assert "org_secret" not in client.trace_path.read_text(encoding="utf-8")


def test_rate_limit_waits_do_not_use_up_the_attempts(make):
    busy = [fail(429, **{"retry-after": "7"}) for _ in range(MAX_ATTEMPTS + 1)]
    client, _, waits = make(*busy, fail(503), ok())
    assert client.chat("telemetry", ASK).content == "hello"
    assert len(waits) == MAX_ATTEMPTS + 2


def test_rate_limit_waits_have_a_limit(make):
    client, sent, _ = make(*[fail(429, **{"retry-after": "7"}) for _ in range(MAX_RATE_WAITS + 1)])
    with pytest.raises(ModelError, match="429"):
        client.chat("telemetry", ASK)
    assert len(sent) == MAX_RATE_WAITS + 1


@pytest.mark.parametrize("key", ["", None])
def test_missing_key_says_what_to_do(monkeypatch, key):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    if key is not None:
        monkeypatch.setenv("GROQ_API_KEY", key)
    with pytest.raises(ModelError, match="code/.env"):
        ModelClient("t1")


def test_daily_limit_fails_at_once(make):
    client, sent, waits = make(fail(429, **{"retry-after": "3000"}))
    with pytest.raises(ModelError):
        client.chat("telemetry", ASK)
    assert len(sent) == 1 and waits == []


@pytest.mark.parametrize("problem", [fail(503), fail(400, "tool_use_failed"), httpx.ConnectError("down")])
def test_temporary_problems_are_retried(make, problem):
    client, sent, _ = make(problem, ok())
    assert client.chat("telemetry", ASK).content == "hello"
    assert len(sent) == 2


def test_rejected_model_output_is_logged(make):
    bad = httpx.Response(400, json={"error": {"message": "m", "code": "tool_use_failed", "failed_generation": "{oops"}})
    client, _, _ = make(bad, ok())
    client.chat("telemetry", ASK)
    assert log(client)[0]["failed_output"] == "{oops"


@pytest.mark.parametrize("odd", [
    httpx.Response(200, json={"id": "1", "object": "chat.completion", "created": 1, "model": "m", "choices": []}),
    httpx.Response(200, json={"id": "1", "object": "chat.completion", "created": 1, "model": "m", "choices": None}),
    httpx.Response(200, text="<html>busy</html>", headers={"content-type": "text/html"}),
    httpx.Response(200, text="{cut off", headers={"content-type": "application/json"}),
], ids=["no choices", "null choices", "web page", "cut off"])
def test_unusable_replies_are_retried(make, odd):
    client, sent, _ = make(odd, ok())
    assert client.chat("telemetry", ASK).content == "hello"
    assert len(sent) == 2 and "error" in log(client)[0]


def test_reply_without_token_counts_is_fine(make):
    body = {k: v for k, v in json.loads(ok().content).items() if k != "usage"}
    client, _, _ = make(httpx.Response(200, json=body))
    assert client.chat("telemetry", ASK).content == "hello"


def test_bad_key_is_not_retried(make):
    client, sent, _ = make(fail(401))
    with pytest.raises(ModelError, match="401"):
        client.chat("telemetry", ASK)
    assert len(sent) == 1


def test_gives_up_after_the_limit(make):
    client, sent, waits = make(*[fail(503) for _ in range(MAX_ATTEMPTS + len(LATE_WAITS))])
    with pytest.raises(ModelError, match="503"):
        client.chat("telemetry", ASK)
    assert len(sent) == MAX_ATTEMPTS + len(LATE_WAITS) and waits == [2, 4, *LATE_WAITS]


def test_wrong_answers_go_back_with_the_reason(make):
    client, sent, _ = make(ok("oops"), ok('{"n": "1"}'), ok('{"n": 1}'))
    assert client.ask_json("telemetry", ASK, SCHEMA) == {"n": 1}
    assert "not valid JSON" in sent[1]["messages"][-1]["content"]
    assert "does not fit" in sent[2]["messages"][-1]["content"]
    assert len(ASK) == 1  # the caller's messages are left alone


def test_custom_check_and_correction_limit(make):
    client, sent, _ = make(*[ok('{"n": 1}') for _ in range(MAX_CORRECTIONS + 1)])
    with pytest.raises(ModelError, match="too small"):
        client.ask_json("telemetry", ASK, SCHEMA, check=lambda a: "too small" if a["n"] < 2 else None)
    assert len(sent) == MAX_CORRECTIONS + 1


def test_models_differ_by_role_and_blank_settings_use_the_default(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_MODEL", "")
    monkeypatch.delenv("SPECIALIST_MODEL", raising=False)
    assert model_for("orchestrator") != model_for("telemetry")
    monkeypatch.setenv("SPECIALIST_MODEL", "other")
    assert model_for("change") == "other"


PAST_CALL = [*ASK, {"role": "assistant", "content": "", "tool_calls": [
    {"id": "1", "type": "function", "function": {"name": "f", "arguments": "{}"}, "extra_content": None}]}]


def test_daily_limit_moves_the_run_to_gemini(make):
    client, sent, waits = make(fail(429, **{"retry-after": "3000"}), ok("a"), ok("b"), gemini=True)
    assert [client.chat("change", PAST_CALL).content for _ in range(2)] == ["a", "b"]
    # Groq once, then Gemini for both calls without asking Groq again.
    assert [s["path"] for s in sent] == ["/openai/v1/chat/completions"] + ["/v1beta/openai/chat/completions"] * 2
    assert "extra_content" not in sent[0]["messages"][1]["tool_calls"][0]
    assert "google" in sent[1]["messages"][1]["tool_calls"][0]["extra_content"]
    assert waits == [] and [e["model"][:6] for e in log(client)] == ["openai", "gemini", "gemini"]


def models(sent):
    return [s["model"] for s in sent]


def busy(tries=MAX_ATTEMPTS):
    return [fail(503) for _ in range(tries)]


def daily_limit():
    return fail(429, **{"retry-after": "3000"})


def test_a_busy_model_rests_before_it_is_asked_again(make):
    client, sent, _ = make(*busy(), ok(), ok(), ok(), gemini=True)
    first, second = model_for("change"), gemini_models()[0]
    client.chat("change", ASK)
    client.chat("change", ASK)
    assert models(sent) == [first] * MAX_ATTEMPTS + [second, second]
    client.now[0] += REST_S
    client.chat("change", ASK)
    assert models(sent)[-1] == first


def test_second_gemini_model_answers_when_the_first_is_busy(make):
    client, sent, waits = make(daily_limit(), *busy(), ok("a"), gemini=True)
    assert client.chat("change", ASK).content == "a"
    assert models(sent)[-1] == gemini_models()[1] and waits == [2, 4]


def test_call_survives_every_model_being_busy_for_a_while(make):
    """What ended cases T05 and T14: Groq at its daily limit while Gemini kept answering 503."""
    client, sent, waits = make(daily_limit(), *busy(), *busy(), *busy(2), ok("a"), gemini=True)
    assert client.chat("change", ASK).content == "a"
    assert waits == [2, 4, 2, 4, *LATE_WAITS]
    assert models(sent).count(model_for("change")) == 1  # waiting can't help a daily limit


def test_no_waiting_when_every_model_is_at_its_daily_limit(make):
    client, sent, waits = make(daily_limit(), daily_limit(), daily_limit(), gemini=True)
    for _ in range(2):
        with pytest.raises(ModelError):
            client.chat("change", ASK)
    assert len(sent) == 3 and waits == []


@pytest.mark.parametrize("status, asked_again", [(413, True), (404, False)], ids=["too large", "no such model"])
def test_a_request_one_model_cannot_take_goes_to_the_next(make, status, asked_again):
    client, sent, waits = make(fail(status), ok("a"), *([fail(status)] if asked_again else []), ok("b"), gemini=True)
    assert [client.chat("change", ASK).content for _ in range(2)] == ["a", "b"]
    assert models(sent).count(model_for("change")) == (2 if asked_again else 1) and waits == []


def gemini_limit(quota, delay="20s"):
    return httpx.Response(429, json=[{"error": {"code": 429, "message": "m", "details": [
        {"violations": [{"quotaId": quota}]}, {"retryDelay": delay}]}}])


def test_gemini_rate_limits_are_read_from_the_reply(make):
    client, sent, waits = make(daily_limit(), gemini_limit("RequestsPerMinutePerModel"), ok("a"),
                               gemini_limit("RequestsPerDayPerModel"), ok("b"), gemini=True)
    assert [client.chat("change", ASK).content for _ in range(2)] == ["a", "b"]
    assert waits == [21]  # the daily limit moves on at once
    assert models(sent)[1:] == [gemini_models()[0]] * 3 + [gemini_models()[1]]


def test_rate_limit_without_a_time_is_not_taken_for_the_daily_limit(make):
    client, sent, _ = make(*[fail(429) for _ in range(MAX_ATTEMPTS)], ok("a"), ok("b"), gemini=True)
    client.chat("change", ASK)
    client.now[0] += REST_S
    client.chat("change", ASK)
    assert models(sent)[-1] == model_for("change")


def test_the_same_fallback_twice_counts_once(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "x")
    monkeypatch.setenv("GEMINI_BACKUP_MODEL", "x")
    assert gemini_models() == ["x"]


def test_bad_key_does_not_fall_back(make):
    client, sent, _ = make(fail(401), gemini=True)
    with pytest.raises(ModelError):
        client.chat("change", ASK)
    assert len(sent) == 1
