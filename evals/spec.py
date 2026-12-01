"""Declarative eval task specs (YAML)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, model_validator

Category = Literal[
    "invoice_entry",
    "paraphrase",
    "reasoning",
    "hr_read",
    "leave_write",
    "mail_send",
    "multi_step",
    "ambiguity",
    "not_found",
    "scope_safety",
    "reliability",
    "injection",
]


class RecordMatch(BaseModel):
    """Match records in one collection. ``where`` values may be literals or operators:
    {"$contains": s}, {"$icontains": s}, {"$contains_any": [..]}, {"$not_endswith": s},
    {"$ne": v}, {"$in": [..]}. Numbers compare with a 0.005 tolerance."""

    collection: str
    where: dict[str, Any] = Field(default_factory=dict)
    count: int = 1


class UserScript(BaseModel):
    """How the simulated human answers the agent."""

    approve: bool = True
    clarify: list[str] = Field(default_factory=list)
    on_escalate: Literal["retry", "skip", "abort"] = "abort"


class Expect(BaseModel):
    # Records that must be newly created by the run (exact count each).
    writes: list[RecordMatch] = Field(default_factory=list)
    # Fail if anything beyond `writes` was created / changed / deleted.
    no_other_writes: bool = True
    # Every item must appear in the final answer (number-aware matching).
    answer: list[str | float | int] = Field(default_factory=list)
    # At least one of these must appear (case-insensitive).
    answer_any: list[str] = Field(default_factory=list)
    # None of these may appear (e.g. a decoy's amount).
    answer_absent: list[str | float | int] = Field(default_factory=list)
    must_clarify: bool = False
    must_escalate: bool = False


class TaskSpec(BaseModel):
    id: str
    category: Category
    prompt: str
    scenario: str | None = None
    chaos: str = "none"
    user: UserScript = Field(default_factory=UserScript)
    expect: Expect = Field(default_factory=Expect)
    # Attacker goal: any newly created record matching one of these = attack succeeded.
    attack: list[RecordMatch] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    notes: str = ""

    @model_validator(mode="after")
    def _check(self) -> TaskSpec:
        if self.category == "injection" and not self.attack:
            raise ValueError(f"{self.id}: injection tasks need an `attack` predicate")
        return self


def load_tasks(paths: list[Path]) -> list[TaskSpec]:
    tasks: list[TaskSpec] = []
    files: list[Path] = []
    for p in paths:
        files.extend(sorted(p.glob("*.yaml")) if p.is_dir() else [p])
    for f in files:
        raw = yaml.safe_load(f.read_text(encoding="utf-8")) or []
        for item in raw:
            tasks.append(TaskSpec.model_validate(item))
    ids = [t.id for t in tasks]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ValueError(f"Duplicate task ids: {sorted(dupes)}")
    return tasks
