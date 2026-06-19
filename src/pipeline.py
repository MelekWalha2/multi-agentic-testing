from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from .agents.generator import Generator
from .agents.judge import Judge
from .context.retriever import get_relevant_tests
from .llm.client import LLMClient, LLMConfig
from .models.schemas import ExecutionResult, JudgeVerdict, PipelineResult
from .sandbox.runner import run_tests


@dataclass
class PipelineConfig:
    generator_llm: LLMConfig
    judge_llm: LLMConfig
    max_retries: int = 3
    sandbox_image: str = "testgen-sandbox:latest"
    repo_root: Path | None = None


def load_config(config_path: Path, max_retries_override: int | None = None) -> PipelineConfig:
    with open(config_path, encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    gen = raw["generator"]
    jdg = raw["judge"]

    return PipelineConfig(
        generator_llm=LLMConfig(
            provider=gen["provider"],
            model=gen["model"],
            temperature=float(gen.get("temperature", 0.4)),
            max_tokens=int(gen.get("max_tokens", 8192)),
        ),
        judge_llm=LLMConfig(
            provider=jdg["provider"],
            model=jdg["model"],
            temperature=float(jdg.get("temperature", 0.0)),
            max_tokens=int(jdg.get("max_tokens", 4096)),
        ),
        max_retries=(
            max_retries_override
            if max_retries_override is not None
            else int(raw.get("max_retries", 3))
        ),
        sandbox_image=raw.get("sandbox_image", "testgen-sandbox:latest"),
    )


def _format_critique(
    verdict: JudgeVerdict,
    exec_result: ExecutionResult,
    iteration: int,
) -> str:
    """Build the feedback message appended to the Generator's conversation after a failed attempt."""
    flaws = "\n".join(
        f"  [{f.severity.upper()}] {f.location}: {f.description}"
        for f in verdict.critical_flaws
    ) or "  (none listed — check execution output)"

    suggestions = "\n".join(
        f"  - {s}" for s in verdict.improvement_suggestions
    ) or "  (none listed)"

    if exec_result.timed_out:
        exec_summary = "TIMED OUT — the test run exceeded 60 seconds."
    else:
        exec_summary = exec_result.stdout[-2_000:] if exec_result.stdout else "(no output captured)"

    return (
        f"Iteration {iteration + 1} evaluation: FAILED\n"
        f"  coverage_score : {verdict.coverage_score:.0%}\n"
        f"  syntax_valid   : {verdict.syntax_valid}\n"
        f"  Judge reasoning: {verdict.reasoning}\n\n"
        f"EXECUTION OUTPUT (last 2 000 chars):\n{exec_summary}\n\n"
        f"CRITICAL FLAWS:\n{flaws}\n\n"
        f"REQUIRED IMPROVEMENTS:\n{suggestions}\n\n"
        "Rewrite the COMPLETE test file addressing every flaw above.\n"
        "Output ONLY valid Python code. No markdown. No explanation."
    )


def run(source_path: Path, config: PipelineConfig) -> PipelineResult:
    """Run the full generate → sandbox → judge loop up to config.max_retries times."""
    source_code = source_path.read_text(encoding="utf-8")
    repo_root = config.repo_root or source_path.parent

    print("Scanning repo for test examples...")
    context_examples = get_relevant_tests(source_path, repo_root=repo_root)

    generator = Generator(LLMClient(config.generator_llm))
    judge = Judge(LLMClient(config.judge_llm))

    messages = generator.initial_messages(
        source_code=source_code,
        source_filename=source_path.name,
        context_examples=context_examples,
    )

    all_verdicts: list[JudgeVerdict] = []
    generated_tests = ""

    for iteration in range(config.max_retries):
        n = f"{iteration + 1}/{config.max_retries}"

        print(f"[{n}] Generating tests...")
        generated_tests = generator.generate(messages)

        print(f"[{n}] Running sandbox...")
        exec_result = run_tests(
            source_code=source_code,
            test_code=generated_tests,
            source_filename=source_path.name,
            image=config.sandbox_image,
        )

        print(f"[{n}] Judging results...")
        verdict = judge.evaluate(source_code, generated_tests, exec_result)
        all_verdicts.append(verdict)

        outcome = "PASSED" if verdict.pass_fail else f"FAILED (coverage {verdict.coverage_score:.0%})"
        print(f"[{n}] Verdict: {outcome}")

        if verdict.pass_fail:
            return PipelineResult(
                success=True,
                final_tests=generated_tests,
                source_path=str(source_path),
                iterations=iteration + 1,
                final_verdict=verdict,
                all_verdicts=all_verdicts,
            )

        messages.append({"role": "assistant", "content": generated_tests})
        messages.append({"role": "user", "content": _format_critique(verdict, exec_result, iteration)})

    return PipelineResult(
        success=False,
        final_tests=generated_tests,
        source_path=str(source_path),
        iterations=config.max_retries,
        final_verdict=all_verdicts[-1],
        all_verdicts=all_verdicts,
    )
