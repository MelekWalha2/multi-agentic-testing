from __future__ import annotations

import ast
import re
from pathlib import Path

from ..llm.client import LLMClient
from ..utils import get_logger, load_prompt

logger = get_logger(__name__)

# Source files larger than this trigger multi-pass generation.
_CHUNK_THRESHOLD = 8_000
# Number of methods targeted per pass.
_METHODS_PER_PASS = 15


def _strip_fences(code: str) -> str:
    """
    Strip outer markdown code fences, re-validating with ast.parse after each pass
    so inner fences (e.g. in docstrings) are left untouched.
    """
    code = code.strip()

    for _ in range(5):
        try:
            ast.parse(code)
            return code
        except SyntaxError:
            pass

        stripped = re.sub(r"^```(?:python|py)?\n?", "", code)
        stripped = re.sub(r"\n?```$", "", stripped).strip()

        if stripped == code:
            break
        code = stripped

    logger.debug("_strip_fences: code may still contain fences after stripping")
    return code


def _get_method_groups(source_code: str) -> list[list[str]] | None:
    """
    Parse the source and return batches of public method names for multi-pass generation.
    Returns None for small files (single-shot path is used instead).
    """
    if len(source_code) <= _CHUNK_THRESHOLD:
        return None

    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return None

    names: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("__"):
                names.append(node.name)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not item.name.startswith("__"):
                        names.append(f"{node.name}.{item.name}")

    if not names or len(names) <= _METHODS_PER_PASS:
        return None

    return [names[i : i + _METHODS_PER_PASS] for i in range(0, len(names), _METHODS_PER_PASS)]


def _merge(fragments: list[str]) -> str:
    """Merge per-pass test fragments, deduplicating imports and preserving all test bodies."""
    seen_imports: set[str] = set()
    import_lines: list[str] = []
    body_parts: list[str] = []

    for fragment in fragments:
        body_lines: list[str] = []
        in_header = True

        for line in fragment.strip().splitlines():
            stripped = line.strip()
            if in_header:
                if stripped.startswith("import ") or stripped.startswith("from "):
                    if stripped not in seen_imports:
                        import_lines.append(line)
                        seen_imports.add(stripped)
                elif stripped:
                    in_header = False
                    body_lines.append(line)
            else:
                body_lines.append(line)

        if body_lines:
            body_parts.append("\n".join(body_lines))

    return "\n".join(import_lines) + "\n\n\n" + "\n\n\n".join(body_parts)


class Generator:
    def __init__(self, client: LLMClient) -> None:
        self._client = client
        self._system = load_prompt("generator_system.md")
        self._user_template = load_prompt("generator_user.md")
        # Set by initial_messages(); reused for multi-pass sub-messages.
        self._source_code: str = ""
        self._source_filename: str = ""
        self._source_stem: str = ""
        self._context_examples: str = ""
        self._has_examples_instruction: str = ""

    def initial_messages(
        self,
        source_code: str,
        source_filename: str,
        context_examples: str,
    ) -> list[dict]:
        """Build the initial message list for the first generation attempt."""
        self._source_code = source_code
        self._source_filename = source_filename
        self._source_stem = Path(source_filename).stem

        examples_block = (
            context_examples
            if context_examples
            else "(none — no existing test files found in this repo)"
        )
        self._context_examples = examples_block
        self._has_examples_instruction = (
            "Copy their style exactly." if context_examples else "Use standard pytest conventions."
        )

        user_content = self._user_template.format(
            source_code=source_code,
            source_filename=source_filename,
            source_stem=self._source_stem,
            context_examples=examples_block,
            has_examples=self._has_examples_instruction,
        )
        return [
            {"role": "system", "content": self._system},
            {"role": "user", "content": user_content},
        ]

    def generate(self, messages: list[dict]) -> str:
        groups = _get_method_groups(self._source_code)

        if groups is None:
            logger.debug("Generator: single-shot generation")
            result = self._client.chat(messages)
            if not isinstance(result, str):
                raise TypeError(
                    f"Generator received a tool-call response instead of text: {result!r}"
                )
            return _strip_fences(result)

        logger.debug("Generator: multi-pass generation (%d passes)", len(groups))
        critique = self._extract_critique(messages)
        fragments: list[str] = []

        for i, group in enumerate(groups, 1):
            preview = ", ".join(group[:3]) + ("..." if len(group) > 3 else "")
            print(f"    pass {i}/{len(groups)}: {preview}")
            pass_msgs = self._build_pass_messages(group, critique)
            result = self._client.chat(pass_msgs)
            if isinstance(result, str):
                fragments.append(_strip_fences(result))
            else:
                logger.warning("Pass %d returned a non-text response; skipping.", i)

        return _merge(fragments)

    # ------------------------------------------------------------------
    # Multi-pass helpers
    # ------------------------------------------------------------------

    def _extract_critique(self, messages: list[dict]) -> str | None:
        """Return the most recent judge critique from the conversation, if any."""
        for msg in reversed(messages):
            if msg["role"] == "user" and msg["content"].startswith("Iteration"):
                return msg["content"]
        return None

    def _build_pass_messages(
        self,
        method_names: list[str],
        critique: str | None,
    ) -> list[dict]:
        """Build messages for one generation pass targeting only the given methods."""
        method_list = "\n".join(f"  - {m}" for m in method_names)
        user_content = self._user_template.format(
            source_code=self._source_code,
            source_filename=self._source_filename,
            source_stem=self._source_stem,
            context_examples=self._context_examples,
            has_examples=self._has_examples_instruction,
        ) + (
            f"\n\nThe source file is large. Write tests ONLY for these methods "
            f"(ignore all others):\n{method_list}"
        )
        msgs: list[dict] = [
            {"role": "system", "content": self._system},
            {"role": "user", "content": user_content},
        ]
        if critique:
            msgs.append({
                "role": "user",
                "content": (
                    f"Previous attempt FAILED. Critique from the Judge:\n\n{critique}\n\n"
                    f"Address these issues in your new tests for the methods listed above."
                ),
            })
        return msgs
