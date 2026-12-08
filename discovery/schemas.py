"""Data shapes shared by stages, orchestrators and evals."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel

Provenance = Literal["client_docs", "company_research", "landscape", "inferred"]


class Citation(BaseModel):
    doc_id: str
    line: int
    quote: str


class KnownItem(BaseModel):
    id: str
    kind: Literal["fact", "goal", "constraint"]
    text: str
    citations: list[Citation]


class UnknownItem(BaseModel):
    id: str
    kind: Literal["gap", "contradiction", "assumption", "question", "doc_request"]
    text: str
    citations: list[Citation] = []


class Finding(BaseModel):
    id: str
    text: str
    url: str
    provenance: Provenance = "landscape"


class Option(BaseModel):
    id: str
    title: str
    summary: str
    tradeoffs: list[str]
    based_on: list[str]


class Brief(BaseModel):
    bundle: str
    known: list[KnownItem] = []
    proposed_known: list[KnownItem] = []  # the model's Known list before the citation guard (for evals)
    unknown: list[UnknownItem] = []
    findings: list[Finding] = []
    options: list[Option] = []
    notes: list[str] = []
    review: str | None = None  # e.g. "approved (dropped O3)", "auto-approved (no reviewer)", "rejected"
    review_note: str = ""
    recommended: str | None = None


class RunResult(BaseModel):
    run_id: str
    brief: Brief
    trace_path: Path
    report_path: Path
    total_tokens: int
    cost_usd: float
    latency_ms: int
    steps: int
    stopped_reason: str | None = None
    review: str | None = None
    awaiting_review: bool = False
    already_finished: bool = False
