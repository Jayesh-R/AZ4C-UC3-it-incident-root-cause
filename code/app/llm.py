"""The only place that calls a model: retries, rate-limit waits, fallback, answer checks and the call log.

Each call tries the role's Groq model, then two Gemini models. A busy model is left alone for a
minute. If every model is busy, the call waits and tries them again before it gives up.

Every attempt, failed ones included, becomes one line in out/traces/<trace_id>.jsonl.
"""
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import groq
import jsonschema
from groq.types.chat import ChatCompletion

TRACE_DIR = Path(__file__).resolve().parent.parent / "out" / "traces"
MAX_ATTEMPTS = 3         # tries per model before the next one, not counting rate-limit waits
REST_S = 60              # how long a busy model is skipped
LATE_WAITS = (15, 30)    # when every model is busy: wait, then try each once more
MAX_RATE_WAITS = 8       # rate-limit waits per call; on a free plan several in a row are normal
MAX_WAIT_S = 65          # the per-minute limit clears within this; a longer wait means the daily limit
MAX_CORRECTIONS = 2
# Hard stops for a whole run, whatever the models do. A normal run needs 4 to 20 requests.
MAX_REQUESTS = 40        # rate-limited ones don't count, because they cost no quota
MAX_RUN_S = 600
MAX_OUTPUT_TOKENS = 2000
GEMINI_PATH = "/v1beta/openai/chat/completions"  # Gemini's OpenAI-compatible address
# Gemini wants a signature on past tool calls. Google documents this value for calls another model made.
NO_SIGNATURE = {"google": {"thought_signature": "skip_thought_signature_validator"}}
# Groq returns these 400s when the model itself wrote a malformed tool call or JSON.
BAD_OUTPUT_CODES = {"tool_use_failed", "json_validate_failed", "output_parse_failed"}


class ModelError(RuntimeError):
    """No usable model answer after the allowed retries."""


class ModelUnavailable(ModelError):
    """This model can't answer now, but another one might."""


class ModelBusy(ModelUnavailable):
    """Server errors or timeouts that may clear up with time."""


class BudgetSpent(ModelError):
    """The run reached MAX_REQUESTS or MAX_RUN_S. No other model is tried."""


class UnusableReply(Exception):
    """The provider said OK but sent nothing we can read."""


def model_for(role):
    """Separate models for the two roles, because each has its own rate limit."""
    if role == "orchestrator":
        return os.environ.get("ORCHESTRATOR_MODEL") or "openai/gpt-oss-120b"
    return os.environ.get("SPECIALIST_MODEL") or "openai/gpt-oss-20b"


def gemini_models():
    """The fallbacks in order. One can be overloaded while the other still answers."""
    return list(dict.fromkeys([os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite",
                               os.environ.get("GEMINI_BACKUP_MODEL") or "gemini-3.1-flash-lite"]))


def _gemini_client():
    """Gemini through the same SDK, because its address accepts the same request format."""
    key, url = os.environ.get("GEMINI_API_KEY"), os.environ.get("GEMINI_BASE_URL")
    return groq.Groq(api_key=key, base_url=url, max_retries=0, timeout=60) if key and url else None


class ModelClient:
    def __init__(self, trace_id, trace_dir=TRACE_DIR, client=None, gemini=None, sleep=time.sleep,
                 clock=time.monotonic):
        self.trace_id = trace_id
        self.trace_path = Path(trace_dir) / f"{trace_id}.jsonl"
        self._sleep = sleep
        self._clock = clock
        self._started = clock()
        self._requests = 0
        if client is None and not os.environ.get("GROQ_API_KEY"):
            raise ModelError("GROQ_API_KEY is not set. Add it to code/.env")
        # The SDK reads GROQ_API_KEY and GROQ_BASE_URL itself. Its own retries are off
        # because they would not appear in the log.
        self._client = client or groq.Groq(max_retries=0, timeout=60)
        self._gemini = gemini or (None if client else _gemini_client())
        self._used_up = set()  # models that can't answer again in this run, such as at the daily limit
        self._rest_until = {}  # busy models and when to try them again

    def chat(self, agent, messages, tools=None, schema=None):
        """One model reply. `schema` asks for JSON in that shape and can't be combined with `tools`."""
        request = {"messages": messages, "reasoning_effort": "low", "max_completion_tokens": MAX_OUTPUT_TOKENS}
        if tools:
            request["tools"] = tools
        if schema:
            request["response_format"] = {
                "type": "json_schema", "json_schema": {"name": "answer", "schema": schema}}

        routes = [(model_for(agent), self._ask_groq)]
        if self._gemini:
            routes += [(model, self._ask_gemini) for model in gemini_models()]
        error = ModelUnavailable("every model is out of quota")
        for wait in (0, *LATE_WAITS):
            if wait:
                self._check_budget(wait)
                self._sleep(wait)
            busy = []
            for model, ask in routes:
                if model in self._used_up:
                    continue
                if not wait and self._clock() < self._rest_until.get(model, 0):
                    busy.append((model, ask))
                    continue
                try:
                    return self._attempt(agent, {**request, "model": model}, ask, 1 if wait else MAX_ATTEMPTS)
                except ModelBusy as problem:
                    error = problem
                    self._rest_until[model] = self._clock() + REST_S
                    busy.append((model, ask))
                except ModelUnavailable as problem:
                    error = problem
            routes = busy  # waiting only helps the busy ones
            if not routes:
                break
        raise error

    def _ask_groq(self, request):
        messages = [_with_signatures(m, None) for m in request["messages"]]
        raw = self._client.chat.completions.with_raw_response.create(**{**request, "messages": messages})
        return raw.parse(), raw.headers.get("x-ratelimit-remaining-requests")

    def _ask_gemini(self, request):
        messages = [_with_signatures(m, NO_SIGNATURE) for m in request["messages"]]
        return self._gemini.post(GEMINI_PATH, cast_to=ChatCompletion, body={**request, "messages": messages}), None

    def _check_budget(self, wait=0):
        if self._requests >= MAX_REQUESTS:
            raise BudgetSpent(f"stopped after {MAX_REQUESTS} model requests in one run")
        if self._clock() - self._started + wait > MAX_RUN_S:
            raise BudgetSpent(f"stopped because the run would take more than {MAX_RUN_S} seconds")

    def _attempt(self, agent, request, ask, tries):
        """Call one model until it answers, the retries run out, or a retry can't help."""
        failures = rate_waits = 0
        while True:
            attempt = failures + rate_waits + 1
            self._check_budget()
            # A repeat at temperature 0 tends to repeat the same malformed output.
            request["temperature"] = 0.3 if failures else 0
            started = time.monotonic()
            self._requests += 1
            try:
                reply, requests_left = ask(request)
                if not getattr(reply, "choices", None) or not reply.choices[0].message:
                    raise UnusableReply
            except (groq.APIError, UnusableReply, json.JSONDecodeError) as error:
                rate_limited = isinstance(error, groq.RateLimitError)
                if rate_limited:
                    self._requests -= 1
                told = _told_wait(error) if rate_limited else None
                if told is not None:
                    rate_waits += 1
                    wait = told if told <= MAX_WAIT_S else None
                    give_up = rate_waits > MAX_RATE_WAITS
                else:
                    failures += 1
                    wait = _retry_wait(error, failures)
                    give_up = failures >= tries
                self._log(agent, request, attempt, started, error=_describe(error), retry_in_s=wait,
                          **_failed_output(error))
                if wait is None or give_up:
                    raise self._give_up(request["model"], error, wait, told) from error
                self._check_budget(wait)
                self._sleep(wait)
                continue
            choice = reply.choices[0]
            self._log(agent, request, attempt, started,
                      response=choice.message.model_dump(exclude_none=True),
                      finish_reason=choice.finish_reason,
                      tokens_in=reply.usage.prompt_tokens if reply.usage else None,
                      tokens_out=reply.usage.completion_tokens if reply.usage else None,
                      requests_left=requests_left)
            return choice.message

    def _give_up(self, model, error, wait, told):
        """The exception that says what to try next: another model, the same one later, or nothing."""
        status = getattr(error, "status_code", None)
        if wait is None:
            if status in (404, 429):  # no such model, or the daily limit
                self._used_up.add(model)
            kind = ModelUnavailable if status in (404, 413, 429) else ModelError  # 413: too large for this model
        else:
            kind = ModelUnavailable if told is not None or _error_code(error) in BAD_OUTPUT_CODES else ModelBusy
        return kind(f"{model} failed: {_describe(error)}")

    def ask_json(self, agent, messages, schema, check=None):
        """A JSON answer that fits `schema` and passes `check`, which returns a problem or None.

        A wrong answer goes back to the model with the reason, MAX_CORRECTIONS times at most.
        """
        messages = list(messages)
        for _ in range(MAX_CORRECTIONS + 1):
            text = self.chat(agent, messages, schema=schema).content or ""
            try:
                answer = json.loads(text)
                jsonschema.validate(answer, schema)
                problem = check(answer) if check else None
            except json.JSONDecodeError as error:
                problem = f"not valid JSON: {error}"
            except jsonschema.ValidationError as error:
                problem = f"does not fit the schema: {error.message}"
            if not problem:
                return answer
            self._write({"event": "answer_rejected", "agent": agent, "problem": problem})
            messages += [{"role": "assistant", "content": text},
                         {"role": "user", "content": f"That answer was rejected: {problem}. Send a corrected answer."}]
        raise ModelError(f"{agent} gave no valid answer: {problem}")

    def _log(self, agent, request, attempt, started, **outcome):
        self._write({"event": "model_call", "agent": agent, "model": request["model"], "attempt": attempt,
                     "latency_s": round(time.monotonic() - started, 2), "messages": request["messages"],
                     "tools": [t["function"]["name"] for t in request.get("tools", [])], **outcome})

    def _write(self, entry):
        entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "trace_id": self.trace_id, **entry}
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        with self.trace_path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _with_signatures(message, default):
    """Give each past tool call its Gemini signature or `default`. None removes them, as Groq needs."""
    if "tool_calls" not in message:
        return message
    calls = []
    for call in message["tool_calls"]:
        call = dict(call)
        signature = call.pop("extra_content", None) or default
        calls.append({**call, "extra_content": signature} if default else call)
    return {**message, "tool_calls": calls}


def _error_detail(error):
    body = getattr(error, "body", None)
    detail = body.get("error", body) if isinstance(body, dict) else None
    return detail if isinstance(detail, dict) else {}


def _error_code(error):
    return _error_detail(error).get("code")


def _failed_output(error):
    """What the model wrote when Groq rejected it, so the log shows why."""
    text = _error_detail(error).get("failed_generation")
    return {"failed_output": text} if text else {}


def _describe(error):
    # Not the full message: provider errors can include account details.
    parts = [type(error).__name__, getattr(error, "status_code", None), _error_code(error)]
    return " ".join(str(p) for p in parts if p)


def _told_wait(error):
    """Seconds a rate-limit reply asks us to wait, infinity at a daily limit, or None if it doesn't say."""
    text = error.response.text
    if "PerDay" in text:  # Gemini names the limit, and its suggested delay would be too short
        return float("inf")
    # Groq uses the header, Gemini a field in the body.
    delay = error.response.headers.get("retry-after") or re.search(r'"retryDelay":\s*"([\d.]+)s"', text)
    try:
        return float(delay[1] if isinstance(delay, re.Match) else delay) + 1
    except (TypeError, ValueError):
        return None


def _retry_wait(error, count):
    """Seconds to wait before trying again, or None when a retry can't help."""
    if _error_code(error) in BAD_OUTPUT_CODES:
        return 0
    # Timeouts are connection errors. A 429 gets here only when it doesn't say how long to wait.
    if isinstance(error, (groq.APIConnectionError, groq.RateLimitError, UnusableReply, json.JSONDecodeError)):
        return 2 ** count
    if isinstance(error, groq.APIStatusError) and error.status_code >= 500:
        return 2 ** count
    return None
