"""Human review before the brief is final: approve, drop options, or reject with feedback."""
from __future__ import annotations

from typing import Callable, Literal

from pydantic import BaseModel

from discovery.schemas import Option

MAX_REJECT_ROUNDS = 2


class ReviewDecision(BaseModel):
    action: Literal["approve", "drop", "reject"]
    drop: list[str] = []
    recommended: str | None = None
    feedback: str = ""
    reviewer: Literal["cli", "auto", "web"] = "cli"


def apply_decision(options: list[Option], d: ReviewDecision) -> list[Option]:
    """The options that remain after the decision. Unknown ids, or dropping every option, are refused."""
    ids = {o.id for o in options}
    unknown = [i for i in [*d.drop, *([d.recommended] if d.recommended else [])] if i not in ids]
    if unknown:
        raise ValueError(f"no option with id {', '.join(unknown)} (options are {', '.join(sorted(ids))})")
    kept = [o for o in options if o.id not in set(d.drop)] if d.action == "drop" else list(options)
    if not kept:
        raise ValueError("at least one option must remain; to reject them all, use reject with feedback")
    if d.recommended and d.recommended not in {o.id for o in kept}:
        raise ValueError(f"the recommended option {d.recommended} is being dropped")
    return kept


def review_label(d: ReviewDecision) -> str:
    if d.reviewer == "auto":
        return "auto-approved (no reviewer)"
    if d.action == "drop" and d.drop:
        return f"approved (dropped {', '.join(d.drop)})"
    return "approved"


def prompt_review(options: list[Option], known_count: int, unknown_count: int, *,
                  input_fn: Callable[[str], str] | None = None, print_fn: Callable[..., None] = print
                  ) -> ReviewDecision | None:
    """Ask in the terminal. Returns None when nobody answers (end of input or Ctrl+C)."""
    input_fn = input_fn or (lambda prompt: input(prompt))
    try:
        print_fn(f"\nReview before the brief is final: {known_count} known items, {unknown_count} open questions.")
        for o in options:
            print_fn(f"  {o.id}. {o.title}: {o.summary}")
        while True:
            choice = input_fn("[a]pprove, [d]rop options, or [r]eject with feedback? ").strip().lower()
            if choice in ("a", "d", "r"):
                break
        if choice == "r":
            return ReviewDecision(action="reject", feedback=input_fn("What should change? ").strip())
        drop = input_fn("Which option ids to drop (e.g. O2 O3)? ").split() if choice == "d" else []
        rec = input_fn("Recommend one option for the proposal (id, or Enter to skip)? ").strip() or None
        return ReviewDecision(action="drop" if drop else "approve", drop=drop, recommended=rec)
    except (EOFError, KeyboardInterrupt):
        return None
