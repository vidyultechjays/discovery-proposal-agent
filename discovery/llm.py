"""Model client: OpenAI-compatible endpoint (subAPI by default), traced, no sampling params."""
from __future__ import annotations

import time

import openai
from openai import OpenAI
from pydantic import BaseModel

from discovery.config import Settings
from discovery.retry import with_retries
from discovery.trace import Tracer

MODEL_ATTEMPTS = 3
MALFORMED_ATTEMPTS = 3  # subAPI's "bad model output" 502: seen twice in a row in live runs, so allow a third try


def _transient_model_error(e: Exception) -> bool:
    """Worth another try: a dropped connection, a timeout, a rate limit or a server error (502 has its own rule)."""
    if isinstance(e, openai.APIConnectionError):
        return True
    return isinstance(e, openai.APIStatusError) and (e.status_code == 429 or e.status_code >= 500)


class ModelError(Exception):
    """The endpoint is up but the model's reply was unusable (fails one run, not the whole session)."""


class ModelUnavailable(Exception):
    pass


class ChatResult(BaseModel):
    content: str | None = None
    tool_calls: list[dict] = []
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0


class LLMClient:
    def __init__(self, settings: Settings, tracer: Tracer):
        self.settings = settings
        self.tracer = tracer
        self._client = OpenAI(base_url=settings.openai_base_url, api_key=settings.openai_api_key,
                              max_retries=0, timeout=150)

    def chat(self, messages: list[dict], *, step: str, tools: list[dict] | None = None,
             json_mode: bool = False, model: str | None = None, tool_choice: str | None = None) -> ChatResult:
        if tools and json_mode:
            raise ValueError("tools and json_mode can't be combined (subAPI limit)")
        model = model or self.settings.model
        kwargs: dict = {"model": model, "messages": messages}
        if tools:
            kwargs["tools"] = tools
            if tool_choice:
                kwargs["tool_choice"] = tool_choice
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        start = time.perf_counter()
        bad_output = 0

        def once():
            nonlocal bad_output
            try:
                return self._client.chat.completions.create(**kwargs)
            except openai.APIStatusError as e:
                if e.status_code != 502:
                    raise
                bad_output += 1  # subAPI: the model's reply was malformed; usually fine on a retry
                if bad_output >= MALFORMED_ATTEMPTS:
                    raise ModelError(f"{step}: the model returned malformed output {bad_output} times (502)") from e
                self.tracer.event(step, "retry", reason="502 bad model output", attempt=bad_output)
                return once()

        def on_retry(n: int, e: Exception, delay: float) -> None:
            code = getattr(e, "status_code", None)
            self.tracer.event(step, "retry", attempt=n, reason=type(e).__name__ + (f" {code}" if code else ""),
                              delay_s=round(delay, 2))

        try:
            resp = with_retries(once, attempts=MODEL_ATTEMPTS, base_delay=self.settings.retry_base_delay,
                                retry_on=_transient_model_error, on_retry=on_retry)
        except openai.APIConnectionError as e:  # includes APITimeoutError
            raise self._unavailable(e) from e
        except openai.APIStatusError as e:
            if _transient_model_error(e):
                raise self._unavailable(e) from e
            raise
        latency = int((time.perf_counter() - start) * 1000)
        msg = resp.choices[0].message
        calls = [{"id": c.id, "name": c.function.name, "arguments": c.function.arguments}
                 for c in (msg.tool_calls or [])]
        usage = resp.usage
        result = ChatResult(content=msg.content, tool_calls=calls,
                            tokens_in=getattr(usage, "prompt_tokens", 0) or 0,
                            tokens_out=getattr(usage, "completion_tokens", 0) or 0,
                            latency_ms=latency)
        self.tracer.event(step, "llm", model=model, tokens_in=result.tokens_in, tokens_out=result.tokens_out,
                          latency_ms=latency, tool_calls=[c["name"] for c in calls],
                          response_chars=len(msg.content or ""))
        self.tracer.transcript({"step": step, "kind": "llm", "model": model, "messages": messages,
                                "reply": {"content": msg.content, "tool_calls": calls}})
        return result

    def _unavailable(self, e: Exception) -> ModelUnavailable:
        return ModelUnavailable(
            f"Model endpoint unreachable at {self.settings.openai_base_url} — is subAPI running? (npm start) "
            f"[{type(e).__name__}]"
        )


class FakeLLM:
    """Test double: returns scripted results in order and records each call."""

    def __init__(self, script: list[ChatResult]):
        self.script = list(script)
        self.calls: list[dict] = []

    def chat(self, messages: list[dict], *, step: str, tools: list[dict] | None = None,
             json_mode: bool = False, model: str | None = None, tool_choice: str | None = None) -> ChatResult:
        self.calls.append({"messages": [dict(m) for m in messages], "step": step, "tools": tools,
                           "json_mode": json_mode, "model": model, "tool_choice": tool_choice})
        if not self.script:
            raise AssertionError(f"FakeLLM script exhausted at step {step}")
        item = self.script.pop(0)
        if isinstance(item, Exception):  # scripted failure, e.g. a ModelError from the endpoint
            raise item
        return item
