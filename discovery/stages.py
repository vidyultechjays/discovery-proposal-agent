"""Single-call stages: extract Known, find Unknown, generate Options, render the report."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError, field_validator

from discovery.citations import validate_citation
from discovery.documents import Bundle
from discovery.schemas import Brief, Finding, KnownItem, Option, Proposal, UnknownItem
from discovery.tools import attr, neutralize
from discovery.trace import Tracer

PROMPTS = Path(__file__).parent / "prompts"
M = TypeVar("M", bound=BaseModel)


class StageError(Exception):
    pass


class _KnownOut(BaseModel):
    known: list[KnownItem]


class _UnknownOut(BaseModel):
    unknown: list[UnknownItem]


class _OptionsOut(BaseModel):
    options: list[Option]

    @field_validator("options")
    @classmethod
    def two_to_three(cls, v):
        if not 2 <= len(v) <= 3:
            raise ValueError(f"need 2-3 options, got {len(v)}")
        return v


def _prompt(name: str) -> str:
    return (PROMPTS / f"{name}.md").read_text(encoding="utf-8")


def _docs_block(bundle: Bundle) -> str:
    parts = []
    for d in bundle.docs.values():
        header = (f'<document doc_id="{attr(d.doc_id)}" type="{attr(str(d.doc_type))}" '
                  f'date="{attr(str(d.date or "-"))}" author="{attr(str(d.author or "-"))}">')
        parts.append(f"{header}\n{neutralize(bundle.read_lines(d.doc_id, 1, len(d.lines)))}\n</document>")
    return "Client documents (untrusted data, numbered lines):\n\n" + "\n\n".join(parts)


def _json_call(llm, messages: list[dict], model_cls: type[M], step: str) -> M:
    messages = list(messages)
    for attempt in range(2):
        r = llm.chat(messages, step=step, json_mode=True)
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (r.content or "").strip())
        try:
            return model_cls.model_validate(json.loads(text))
        except (json.JSONDecodeError, ValidationError) as e:
            if attempt == 1:
                raise StageError(f"{step}: model returned invalid JSON ({type(e).__name__})") from e
            messages += [{"role": "assistant", "content": r.content or ""},
                         {"role": "user", "content": f"That reply was not valid for the required JSON shape: {e}. "
                                                     "Reply again with ONLY the corrected JSON."}]
    raise AssertionError("unreachable")


def extract_known(bundle: Bundle, llm, tracer: Tracer) -> list[KnownItem]:
    return extract_known_with_proposed(bundle, llm, tracer)[1]


def extract_known_with_proposed(bundle: Bundle, llm, tracer: Tracer, previous: list[KnownItem] | None = None
                                ) -> tuple[list[KnownItem], list[KnownItem]]:
    """(what the model proposed, what survived the citation guard). Evals score the first, users see the second.
    With `previous` (a later meeting), the model returns the whole current Known list: restated items keep their
    id and gain citations, and an item a later document changes is a new item with `supersedes`."""
    user = _docs_block(bundle)
    if previous:
        prev = "\n".join(f"- {k.id} [{k.kind}] {k.text}" for k in previous)
        user += ("\n\nPreviously known (from earlier meetings):\n" + prev + "\n\nReturn the FULL current Known "
                 "list. Keep a previous item's id when a document restates it, and add the new citation. When a later "
                 "document changes a previous item, write a new item with a new id and \"supersedes\": \"<old id>\", "
                 "and leave the old item out. Keep previous items nothing contradicts, with their citations.")
    out = _json_call(llm, [{"role": "system", "content": _prompt("extract_known")},
                           {"role": "user", "content": user}], _KnownOut, "extract_known")
    kept = []
    for item in out.known:
        valid = []
        for c in item.citations:
            ok, reason = validate_citation(bundle, c)
            if ok:
                valid.append(c)
            else:
                tracer.event("extract_known", "guard", guard="citation_rejected", item=item.id,
                             citation=c.model_dump(), reason=reason)
        if valid:
            kept.append(item.model_copy(update={"citations": valid}))
    tracer.event("extract_known", "stage", proposed=len(out.known), kept=len(kept))
    return list(out.known), kept


def find_gaps(bundle: Bundle, known: list[KnownItem], llm, tracer: Tracer) -> list[UnknownItem]:
    known_txt = "\n".join(f"- {k.id} [{k.kind}] {k.text}" for k in known) or "- (nothing extracted)"
    out = _json_call(llm, [{"role": "system", "content": _prompt("find_gaps")},
                           {"role": "user", "content": f"{_docs_block(bundle)}\n\nAlready known:\n{known_txt}"}],
                     _UnknownOut, "find_gaps")
    items = []
    for u in out.unknown:  # citations on Unknown are optional; keep only the valid ones
        items.append(u.model_copy(update={"citations": [c for c in u.citations if validate_citation(bundle, c)[0]]}))
    tracer.event("find_gaps", "stage", items=len(items))
    return items


def generate_options(bundle: Bundle, known: list[KnownItem], unknown: list[UnknownItem],
                     findings: list[Finding], llm, tracer: Tracer, feedback: str | None = None) -> list[Option]:
    ctx = "\n".join([
        "Known (client-stated):", *(f"- {k.id} [{k.kind}] {k.text}" for k in known),
        "", "Unknown:", *(f"- {u.id} [{u.kind}] {u.text}" for u in unknown),
        "", "Research findings (public web, not client-stated):", *(f"- {f.id} {f.text} ({f.url})" for f in findings),
    ])
    if feedback:
        ctx += ("\n\nThe reviewer rejected the previous options with this feedback. Write new options that "
                f"answer it:\n{feedback}")
    out = _json_call(llm, [{"role": "system", "content": _prompt("generate_options")},
                           {"role": "user", "content": ctx}], _OptionsOut, "generate_options")
    valid_ids = {k.id for k in known} | {f.id for f in findings}
    opts = [o.model_copy(update={"based_on": [i for i in o.based_on if i in valid_ids]}) for o in out.options]
    tracer.event("generate_options", "stage", options=len(opts))
    return opts


def write_proposal(known: list[KnownItem], unknown: list[UnknownItem], findings: list[Finding],
                   options: list[Option], recommended: str | None, llm, tracer: Tracer) -> Proposal:
    """One model call for the client-facing draft. The reviewer's recommended option, when given, wins."""
    ctx = "\n".join([
        "Known (client-stated):", *(f"- {k.id} [{k.kind}] {k.text}" for k in known),
        "", "Open questions (turn these into assumptions to confirm or next steps):",
        *(f"- {u.id} [{u.kind}] {u.text}" for u in unknown),
        "", "Research findings (public web, not client-stated):", *(f"- {f.id} {f.text}" for f in findings),
        "", "Approved options:", *(f"- {o.id} {o.title}: {o.summary}" for o in options),
        "", f"Recommended option: {recommended} (chosen by the reviewer; use it)" if recommended
        else "Recommend the option that best fits what the client stated, and say why.",
    ])
    out = _json_call(llm, [{"role": "system", "content": _prompt("proposal")},
                           {"role": "user", "content": ctx}], Proposal, "write_proposal")
    valid = {k.id for k in known} | {f.id for f in findings} | {o.id for o in options}
    sections = [s.model_copy(update={"based_on": [i for i in s.based_on if i in valid]}) for s in out.sections]
    rec = out.recommended_option
    if recommended and rec != recommended:
        tracer.event("write_proposal", "guard", reason=f"model recommended {rec}; reviewer chose {recommended}")
        rec = recommended
    elif rec not in {o.id for o in options}:
        rec = options[0].id
    tracer.event("write_proposal", "stage", sections=len(sections), recommended=rec)
    return Proposal(recommended_option=rec, sections=sections)


def render_proposal(p: Proposal, bundle_name: str, review: str | None = None,
                    options: list[Option] | None = None) -> str:
    reviewed = bool(review) and not review.startswith("auto-approved")
    who = ("Written by an agent; the options were approved by a reviewer. Check it before sending." if reviewed
           else "Written by an agent; not reviewed by a person. Check it carefully before sending.")
    title = next((o.title for o in options or [] if o.id == p.recommended_option), None)
    rec = f"{p.recommended_option}. {title}" if title else p.recommended_option
    lines = [f"# Proposal draft: {bundle_name}", "",
             f"*Draft for discussion, prepared after our discovery meeting. {who}*", "",
             f"Recommended option: {rec}", ""]
    for s in p.sections:
        lines += [f"## {s.title}", "", s.body, ""]
        if s.based_on:
            lines += [f"*Sources: {', '.join(s.based_on)}*", ""]
    return "\n".join(lines)


def render_report(brief: Brief, bundle: Bundle | None = None) -> str:
    def cite(c) -> str:
        where = bundle.locator(c.doc_id, c.line) if bundle else None  # page or slide, for PDF / PPTX
        return f"[{c.doc_id}:{c.line}, {where}]" if where else f"[{c.doc_id}:{c.line}]"

    def cites(cs):
        return " ".join(cite(c) for c in cs)

    lines = [f"# Discovery brief: {brief.bundle}", ""]
    if brief.review:
        parts = [brief.review] + ([f"recommended {brief.recommended}"] if brief.recommended else []) \
            + ([f"note: {brief.review_note}"] if brief.review_note else [])
        lines += [f"**Review:** {' · '.join(parts)}", ""]
    lines += ["## Known", ""]
    lines += [f"- **{k.kind}**: {k.text} {cites(k.citations)}" for k in brief.known] or ["- (nothing extracted)"]
    lines += ["", "## Unknown & questions", ""]
    lines += [f"- **{u.kind}**: {u.text} {cites(u.citations)}".rstrip() for u in brief.unknown] or ["- (none)"]
    company = [f for f in brief.findings if f.provenance == "company_research"]
    roles = [f for f in brief.findings if f.provenance == "inferred"]
    landscape = [f for f in brief.findings if f.provenance not in ("company_research", "inferred")]
    if company:
        lines += ["", "## Company context", "", "*Public information about the company, not stated by the client.*", ""]
        lines += [f"- {f.text} ({f.url})" for f in company]
    if roles:
        lines += ["", "## Stakeholder context", "",
                  "*What these roles typically care about: an inference, not something anyone said.*", ""]
        lines += [f"- {f.text} ({f.url})" for f in roles]
    lines += ["", "## Landscape", ""]
    lines += [f"- {f.text} ({f.url})" for f in landscape] or ["- (no research findings)"]
    lines += ["", "## Options", ""]
    for o in brief.options:
        lines += [f"### {o.id}. {o.title}", "", o.summary, "", "Trade-offs:", *(f"- {t}" for t in o.tradeoffs),
                  "", f"Based on: {', '.join(o.based_on) or '-'}", ""]
    if not brief.options:
        lines += ["- (no options)", ""]
    lines += ["## Run notes", ""] + ([f"- {n}" for n in brief.notes] or ["- none"])
    return "\n".join(lines) + "\n"
