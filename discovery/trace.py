"""Step-by-step run trace (JSONL) with token and cost accounting."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Literal

import yaml

PRICING_FILE = Path(__file__).resolve().parent.parent / "pricing.yaml"
EventKind = Literal["llm", "tool", "stage", "guard", "retry", "trim", "loop", "budget", "review", "run"]


def load_pricing(path: Path = PRICING_FILE) -> dict[str, dict[str, float]]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return {k: {"in": float(v["in"]), "out": float(v["out"])} for k, v in raw.items()}


class Tracer:
    def __init__(self, run_dir: Path, pricing: dict):
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = self.run_dir.name
        self.path = self.run_dir / "trace.jsonl"
        self.transcript_path = self.run_dir / "transcript.jsonl"
        self.pricing = pricing
        self.events: list[dict] = []
        if self.path.exists():  # a resumed run: totals cover the whole run, not just this session
            self.events = []
            for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    self.events.append(json.loads(line))
                except json.JSONDecodeError:  # a line cut short by a crash: the run can still be resumed
                    continue

    def event(self, step: str, kind: EventKind, **fields) -> None:
        ev = {"ts": time.time(), "run_id": self.run_id, "step": step, "kind": kind, **fields}
        if kind == "llm":
            price = self.pricing.get(fields.get("model", ""))
            ev["price_known"] = price is not None
            ev["cost_usd"] = (
                (fields.get("tokens_in", 0) * price["in"] + fields.get("tokens_out", 0) * price["out"]) / 1_000_000
                if price else 0.0
            )
        self.events.append(ev)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(ev, default=str) + "\n")

    def totals(self) -> dict:
        llm = [e for e in self.events if e["kind"] == "llm"]
        return {
            "tokens_in": sum(e.get("tokens_in", 0) for e in llm),
            "tokens_out": sum(e.get("tokens_out", 0) for e in llm),
            "cost_usd": round(sum(e["cost_usd"] for e in llm), 6),
            "llm_calls": len(llm),
            "tool_calls": sum(1 for e in self.events if e["kind"] == "tool"),
        }

    def transcript(self, entry: dict) -> None:
        """The full text of one step (messages sent and reply, or a tool's whole result), one JSON line."""
        with self.transcript_path.open("a", encoding="utf-8", errors="replace") as f:  # web text may be broken
            f.write(json.dumps({"ts": time.time(), **entry}, ensure_ascii=False, default=str) + "\n")

    def totals_by_step(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for e in self.events:
            if e["kind"] not in ("llm", "tool"):
                continue
            s = out.setdefault(e["step"], {"llm_calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0,
                                           "latency_ms": 0, "tool_calls": 0})
            if e["kind"] == "llm":
                s["llm_calls"] += 1
                s["tokens_in"] += e.get("tokens_in", 0)
                s["tokens_out"] += e.get("tokens_out", 0)
                s["cost_usd"] = round(s["cost_usd"] + e["cost_usd"], 6)
            else:
                s["tool_calls"] += 1
            s["latency_ms"] += e.get("latency_ms", 0)
        return out

    def run_summary(self, *, stopped_reason: str | None, review: str | None) -> dict:
        """One closing 'run' event: totals, totals per step, why the run stopped and the review decision."""
        summary = {"totals": self.totals(), "by_step": self.totals_by_step(), "stopped_reason": stopped_reason,
                   "review": review}
        self.event("run", "run", **summary)
        return summary
