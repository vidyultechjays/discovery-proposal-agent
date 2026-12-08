"""Context management: keep each request under a budget, and refuse bundles too big to read whole."""
from __future__ import annotations

from discovery.documents import Bundle, BundleError

TRIM_STUB = ("[trimmed: {n} characters of tool output, to stay under the context budget. "
             "Call the same tool again if you need this text.]")
CHARS_PER_TOKEN = 4  # rough rule for English text; the reported prompt_tokens are the real number


def estimate_tokens(messages: list[dict]) -> int:
    """About how many tokens a request holds: all message text and tool-call arguments, divided by 4."""
    chars = 0
    for m in messages:
        if isinstance(m.get("content"), str):
            chars += len(m["content"])
        for c in m.get("tool_calls") or []:
            chars += len(c.get("function", {}).get("arguments", "")) + len(c.get("function", {}).get("name", ""))
    return chars // CHARS_PER_TOKEN


def trim_tool_results(messages: list[dict], budget_tokens: int) -> tuple[list[dict], int]:
    """Replace the oldest tool results with a short stub until the request fits the budget.
    The system prompt and the task (messages 0 and 1) are never touched, so the goal stays in every
    request. Returns a new list and how many results were trimmed; the input list is not changed."""
    out = [dict(m) for m in messages]
    trimmed = 0
    for m in out[2:]:
        if estimate_tokens(out) <= budget_tokens:
            break
        if m.get("role") == "tool" and not str(m.get("content", "")).startswith("[trimmed:"):
            m["content"] = TRIM_STUB.format(n=len(m.get("content") or ""))
            trimmed += 1
    return out, trimmed


def check_bundle_size(bundle: Bundle, max_tokens: int) -> None:
    """Every line must stay citable, so a bundle is read whole or not at all."""
    chars = sum(len(line) + 1 for d in bundle.docs.values() for line in d.lines)
    n = chars // CHARS_PER_TOKEN
    if n > max_tokens:
        raise BundleError(f"bundle is about {n} tokens, over the limit of {max_tokens}; "
                          "split it into smaller bundles")
