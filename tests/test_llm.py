import json
from types import SimpleNamespace

import httpx
import openai
import pytest

from discovery.config import Settings
from discovery.llm import ChatResult, FakeLLM, LLMClient, ModelUnavailable
from discovery.trace import Tracer


def _completion(content="hi", tool_calls=None, pin=100, pout=20):
    msg = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)],
                           usage=SimpleNamespace(prompt_tokens=pin, completion_tokens=pout))


class StubCompletions:
    def __init__(self, result=None, exc=None):
        self.result, self.exc, self.kwargs = result, exc, None

    def create(self, **kwargs):
        self.kwargs = kwargs
        if self.exc:
            raise self.exc
        return self.result


def _client(tmp_path, stub):
    t = Tracer(tmp_path / "r", {"claude/sonnet": {"in": 2.0, "out": 10.0}})
    c = LLMClient(Settings(retry_base_delay=0), t)
    c._client = SimpleNamespace(chat=SimpleNamespace(completions=stub))
    return c, t


def test_llm_client_traces_call(tmp_path):
    c, t = _client(tmp_path, StubCompletions(_completion()))
    r = c.chat([{"role": "user", "content": "x"}], step="s1")
    assert isinstance(r, ChatResult) and r.content == "hi" and r.tokens_in == 100
    ev = t.events[0]
    assert ev["kind"] == "llm" and ev["tokens_in"] == 100 and ev["model"] == "claude/sonnet" and "latency_ms" in ev


def test_never_sends_sampling_params(tmp_path):
    stub = StubCompletions(_completion())
    c, _ = _client(tmp_path, stub)
    c.chat([{"role": "user", "content": "x"}], step="s")
    assert not {"temperature", "max_tokens", "top_p"} & set(stub.kwargs)


def test_tool_calls_parsed(tmp_path):
    tc = SimpleNamespace(id="c1", function=SimpleNamespace(name="web_search", arguments='{"query":"q"}'))
    c, _ = _client(tmp_path, StubCompletions(_completion(content=None, tool_calls=[tc])))
    r = c.chat([{"role": "user", "content": "x"}], step="s", tools=[{"type": "function", "function": {"name": "web_search"}}])
    assert r.tool_calls == [{"id": "c1", "name": "web_search", "arguments": '{"query":"q"}'}]


def test_connection_error_raises_model_unavailable(tmp_path):
    exc = openai.APIConnectionError(request=httpx.Request("POST", "http://127.0.0.1:8787/v1"))
    c, _ = _client(tmp_path, StubCompletions(exc=exc))
    with pytest.raises(ModelUnavailable, match="is subAPI running") as e:
        c.chat([{"role": "user", "content": "x"}], step="s")
    assert "http://127.0.0.1:8787/v1" in str(e.value)


def test_json_mode_sets_response_format(tmp_path):
    stub = StubCompletions(_completion(content="{}"))
    c, _ = _client(tmp_path, stub)
    c.chat([{"role": "user", "content": "x"}], step="s", json_mode=True)
    assert stub.kwargs["response_format"] == {"type": "json_object"}
    with pytest.raises(ValueError):
        c.chat([{"role": "user", "content": "x"}], step="s", json_mode=True, tools=[{}])


def test_fake_llm_pops_in_order_and_records():
    f = FakeLLM([ChatResult(content="a"), ChatResult(content="b")])
    assert f.chat([], step="1").content == "a"
    assert f.chat([], step="2").content == "b"
    assert [c["step"] for c in f.calls] == ["1", "2"]


def test_tool_choice_sent_only_when_given(tmp_path):
    stub = StubCompletions(_completion())
    c, _ = _client(tmp_path, stub)
    tools = [{"type": "function", "function": {"name": "web_search"}}]
    c.chat([{"role": "user", "content": "x"}], step="s", tools=tools, tool_choice="required")
    assert stub.kwargs["tool_choice"] == "required"
    c.chat([{"role": "user", "content": "x"}], step="s", tools=tools)
    assert "tool_choice" not in stub.kwargs


class FlakyCompletions:
    """Raises the given errors in order, then returns the result."""

    def __init__(self, errors, result):
        self.errors, self.result, self.calls = list(errors), result, 0

    def create(self, **kwargs):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return self.result


def _status(code):
    req = httpx.Request("POST", "http://127.0.0.1:8787/v1/chat/completions")
    return openai.APIStatusError("bad", response=httpx.Response(code, request=req), body=None)


def test_502_bad_provider_output_is_retried_once(tmp_path):
    stub = FlakyCompletions([_status(502)], _completion("ok"))
    c, _ = _client(tmp_path, stub)
    assert c.chat([{"role": "user", "content": "x"}], step="s").content == "ok" and stub.calls == 2


def test_502_twice_is_retried_again(tmp_path):
    # live runs on 2026-12-11 hit two 502s in a row three times; a third try is allowed
    stub = FlakyCompletions([_status(502), _status(502)], _completion("ok"))
    c, t = _client(tmp_path, stub)
    assert c.chat([{"role": "user", "content": "x"}], step="s").content == "ok" and stub.calls == 3
    assert len([e for e in t.events if e["kind"] == "retry"]) == 2


def test_502_three_times_is_a_model_error_not_unavailable(tmp_path):
    from discovery.llm import ModelError

    stub = FlakyCompletions([_status(502), _status(502), _status(502)], _completion("ok"))
    c, _ = _client(tmp_path, stub)
    with pytest.raises(ModelError) as e:
        c.chat([{"role": "user", "content": "x"}], step="s")
    assert not isinstance(e.value, ModelUnavailable) and "subAPI running" not in str(e.value)
    assert "3 times" in str(e.value)


def test_connection_error_retried_then_succeeds(tmp_path):
    conn = lambda: openai.APIConnectionError(request=httpx.Request("POST", "http://127.0.0.1:8787/v1"))
    stub = FlakyCompletions([conn(), conn()], _completion("ok"))
    c, t = _client(tmp_path, stub)
    assert c.chat([{"role": "user", "content": "x"}], step="s").content == "ok" and stub.calls == 3
    assert len([e for e in t.events if e["kind"] == "retry"]) == 2


def test_429_three_times_raises_unavailable(tmp_path):
    stub = FlakyCompletions([_status(429), _status(429), _status(429)], _completion("ok"))
    c, _ = _client(tmp_path, stub)
    with pytest.raises(ModelUnavailable):
        c.chat([{"role": "user", "content": "x"}], step="s")
    assert stub.calls == 3


def test_400_not_retried(tmp_path):
    stub = FlakyCompletions([_status(400)], _completion("ok"))
    c, _ = _client(tmp_path, stub)
    with pytest.raises(openai.APIStatusError):
        c.chat([{"role": "user", "content": "x"}], step="s")
    assert stub.calls == 1


def test_transcript_line_per_model_call(tmp_path):
    c, t = _client(tmp_path, StubCompletions(_completion("reply text")))
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "x"}]
    c.chat(msgs, step="s1")
    lines = [json.loads(l) for l in (tmp_path / "r" / "transcript.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1 and lines[0]["messages"] == msgs and lines[0]["reply"]["content"] == "reply text"
    assert lines[0]["step"] == "s1" and lines[0]["kind"] == "llm"
