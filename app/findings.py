"""The Finding contract shared by all specialists (FR-10, NFR-5).

``ModelFinding`` is what a model fills; ``Findings`` wraps a list of them and
is the schema the model is given. Neither has ``agent_type`` or
``agreed_agents``: the code sets ``agent_type`` from the specialist that ran
and the aggregator sets ``agreed_agents`` (FR-12), giving a ``Finding``.

``category`` is a closed list: a value outside it fails validation, and the
runner counts invalid output as a specialist failure (AC-27). The lists match
the CHECK constraints of the ``findings`` table in ``schema.sql``.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

AgentType = Literal["security", "quality", "tests", "docs"]
Severity = Literal["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"]
Category = Literal[
    "injection", "secrets", "auth", "crypto", "unsafe-deserialization",
    "input-validation", "data-exposure", "vulnerable-dependency",
    "logic-error", "error-handling", "concurrency", "resource-leak",
    "performance", "complexity", "missing-test", "weak-test",
    "missing-doc", "outdated-doc", "other",
]


class ModelFinding(BaseModel):
    """One issue in the diff, as the model reports it."""

    severity: Severity = Field(description="CRITICAL, HIGH, MEDIUM, LOW or INFO")
    category: Category = Field(description="exactly one value from the allowed list")
    summary: str = Field(min_length=1, description="one sentence: what is wrong")
    file_path: str = Field(min_length=1, description="path of the changed file, as in the diff")
    line_start: int = Field(ge=1, description="first line of the issue on the new side")
    line_end: int = Field(ge=1, description="last line of the issue on the new side")
    suggestion: str = Field(description="how to fix it; empty if there is no concrete fix")
    confidence: float = Field(ge=0, le=1, description="0-1: how sure you are this is a real issue")
    rationale: str = Field(min_length=1, description="the evidence in the diff or context")

    @model_validator(mode="after")
    def _lines_in_order(self) -> ModelFinding:
        if self.line_end < self.line_start:
            raise ValueError("line_end is before line_start")
        return self


class Findings(BaseModel):
    """Report the review findings; an empty list when nothing is worth raising."""

    findings: list[ModelFinding]


class Finding(ModelFinding):
    """A finding with its owner: ``agent_type`` from the specialist, ``agreed_agents`` from the aggregator."""

    agent_type: AgentType
    agreed_agents: list[AgentType] = Field(default_factory=list)
