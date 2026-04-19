from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class Transition:
    current_step: str
    result: str
    next_step: str
    step_type: str


@dataclass(slots=True)
class WorkItem:
    document_code: str
    title: str
    system_name: str
    cas_messages: list[str] = field(default_factory=list)
    # Secondary symptom columns — parallel to cas_messages (index-aligned)
    sei_signals: list[str] = field(default_factory=list)
    local_signals: list[str] = field(default_factory=list)
    observed_faults: list[str] = field(default_factory=list)
    causes: list[str] = field(default_factory=list)
    preparatory_steps: list[str] = field(default_factory=list)
    confirmation_steps: list[str] = field(default_factory=list)
    search_steps: list["StepNode"] = field(default_factory=list)
    resolution_confirmation_steps: list[str] = field(default_factory=list)
    closing_steps: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class StepNode:
    kind: str
    text: str
    level: int
    children: list["StepNode"] = field(default_factory=list)
