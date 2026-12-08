"""Data shapes shared by stages, orchestrators and evals."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, field_validator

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
    supersedes: str | None = None  # the id of an earlier item this one replaces (a later meeting changed it)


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


PROPOSAL_SECTIONS = ("Context", "Our understanding", "Options considered", "Recommended approach", "Phases",
                     "Assumptions and risks", "Next steps")


class ProposalSection(BaseModel):
    title: str
    body: str
    based_on: list[str] = []


class Proposal(BaseModel):
    """The client-facing draft, written only after the options are approved."""
    recommended_option: str
    sections: list[ProposalSection]

    @field_validator("sections")
    @classmethod
    def fixed_sections(cls, v):
        titles = tuple(s.title for s in v)
        if titles != PROPOSAL_SECTIONS:
            raise ValueError(f"sections must be exactly {list(PROPOSAL_SECTIONS)} in that order, got {list(titles)}")
        return v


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
    proposal: Proposal | None = None
    known_history: list[KnownItem] = []  # items a later document superseded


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
