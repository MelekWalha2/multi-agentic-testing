from __future__ import annotations

from ..llm.client import LLMClient
from ..models.schemas import ExecutionResult, JudgeVerdict
from ..utils import get_logger, load_prompt

logger = get_logger(__name__)

# The tool definition passed to the LLM API.
# `input_schema` is derived directly from the Pydantic model so there is a
# single source of truth — changing JudgeVerdict automatically updates the schema.
_SUBMIT_VERDICT_TOOL: dict = {
    "name": "submit_verdict",
    "description": "Submit your structured evaluation of the generated test suite.",
    "input_schema": JudgeVerdict.model_json_schema(),
}

# tool_choice forces the model to call exactly this tool — it cannot emit prose instead.
# Anthropic: {"type": "tool", "name": "..."}
# The LLMClient translates this to the OpenAI format when the provider is openai.
_TOOL_CHOICE: dict = {"type": "tool", "name": "submit_verdict"}


class Judge:
    def __init__(self, client: LLMClient) -> None:
        self._client = client
        self._system = load_prompt("judge_system.md")
        self._user_template = load_prompt("judge_user.md")

    def evaluate(
        self,
        source_code: str,
        generated_tests: str,
        exec_result: ExecutionResult,
    ) -> JudgeVerdict:
        stdout_tail = exec_result.stdout[-3000:] if exec_result.stdout else "(empty)"

        if exec_result.measured_coverage is not None:
            cov_str = f"{exec_result.measured_coverage * 100:.1f}%"
        else:
            cov_str = "N/A (coverage tool failed or tests could not be collected)"

        user_content = self._user_template.format(
            source_code=source_code,
            generated_tests=generated_tests,
            exit_code=exec_result.exit_code,
            timed_out="YES" if exec_result.timed_out else "NO",
            measured_coverage=cov_str,
            stdout=stdout_tail,
        )
        messages = [
            {"role": "system", "content": self._system},
            {"role": "user", "content": user_content},
        ]
        logger.debug("Judge: evaluating tests (exit_code=%d, coverage=%s)", exec_result.exit_code, cov_str)
        result = self._client.chat(
            messages,
            tools=[_SUBMIT_VERDICT_TOOL],
            tool_choice=_TOOL_CHOICE,
        )
        if not isinstance(result, dict):
            raise TypeError(f"Judge must return a tool-call dict, got: {type(result)}")
        verdict = JudgeVerdict.model_validate(result)
        logger.info(
            "Judge verdict: pass_fail=%s, coverage_score=%.0f%%, syntax_valid=%s",
            verdict.pass_fail,
            verdict.coverage_score * 100,
            verdict.syntax_valid,
        )
        return verdict
