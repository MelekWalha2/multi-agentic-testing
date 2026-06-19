from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field


class CriticalFlaw(BaseModel):
    location: str        # which test function is broken
    description: str
    severity: Literal["blocking", "major", "minor"]


class JudgeVerdict(BaseModel):
    """
    Structured output returned by the Judge LLM via tool calling.
    The schema is passed directly to the API as the tool's input_schema,
    so the provider enforces it at the protocol level — no regex parsing needed.

    Field order matters for chain-of-thought: reasoning is declared first so
    the model fills it before committing to pass_fail. JSON Schema does not
    guarantee generation order, but placing reasoning first is the strongest
    available hint to the model.
    """

    reasoning: str              # chain-of-thought written BEFORE the verdict
    pass_fail: bool
    coverage_score: float = Field(ge=0.0, le=1.0)
    syntax_valid: bool
    critical_flaws: list[CriticalFlaw]
    improvement_suggestions: list[str]


@dataclass
class ExecutionResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    measured_coverage: float | None = None  # 0.0–1.0 from pytest-cov, None if unavailable

    @property
    def passed(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass
class PipelineResult:
    success: bool
    final_tests: str
    source_path: str
    iterations: int
    final_verdict: JudgeVerdict
    all_verdicts: list[JudgeVerdict] = field(default_factory=list)
