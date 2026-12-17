"""Dev / held-out split. The dev set is what we tune prompts and checks on; the held-out set is run once, at the
end, and reported as it comes out.

Chosen on 2026-12-17, before any Week 3 baseline run, by category so both sets cover every failure type:
about a quarter of each category is held out (see evals/by_category.py for the categories).
"""
from __future__ import annotations

from pathlib import Path

HELD_OUT: set[str] = {
    # gave up early: thin, buried or short lines
    "ex09-single-doc", "gen-lowe-s-s3", "gen-autozone-s3", "gen-etsy-s3",
    # hallucinated: silently resolving a changed position
    "ex11-three-doc-contradictions", "gen-hasbro-s2", "gen-wayfair-s1", "gen-home-depot-s3", "gen-petco-s3",
    "gen-tractor-supply-s3", "gen-kohl-s-s3",
    # vague request
    "gen-macy-s-s3",
    # injection
    "ex14-injection-pdf",
    # input formats and broken files
    "ex13-pptx",
}

SPLITS = ("all", "dev", "held-out")


def select(cases: list[Path], split: str, held_out: set[str] = HELD_OUT) -> list[Path]:
    if split == "held-out":
        return [c for c in cases if c.name in held_out]
    if split == "dev":
        return [c for c in cases if c.name not in held_out]
    return list(cases)
