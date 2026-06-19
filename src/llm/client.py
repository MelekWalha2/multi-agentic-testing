from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Literal

from ..utils import get_logger

logger = get_logger(__name__)


@dataclass
class LLMConfig:
    provider: Literal["anthropic", "openai"]
    model: str
    temperature: float = 0.0
    max_tokens: int = 8192


def _require_env(var: str) -> str:
    """Return the environment variable or raise a helpful RuntimeError."""
    value = os.environ.get(var)
    if not value:
        raise RuntimeError(
            f"{var} is not set. "
            f"Add it to your .env file or export it in your shell.\n"
            f"Example: {var}=your-key-here"
        )
    return value


class LLMClient:
    """Thin provider-agnostic wrapper around the Anthropic and OpenAI SDKs."""

    def __init__(self, config: LLMConfig) -> None:
        self.config = config
        self._client = self._build_client()

    def _build_client(self) -> Any:
        if self.config.provider == "anthropic":
            import anthropic
            return anthropic.Anthropic(api_key=_require_env("ANTHROPIC_API_KEY"))
        if self.config.provider == "openai":
            import openai
            return openai.OpenAI(api_key=_require_env("OPENAI_API_KEY"))
        raise ValueError(f"Unsupported provider: {self.config.provider!r}. Use 'anthropic' or 'openai'.")

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        tool_choice: dict | None = None,
    ) -> str | dict:
        """
        Returns:
          - str  when the model produced a text response (Generator path)
          - dict when the model produced a tool call (Judge path)
        """
        logger.debug(
            "LLMClient.chat: provider=%s model=%s messages=%d tools=%s",
            self.config.provider,
            self.config.model,
            len(messages),
            [t["name"] for t in tools] if tools else None,
        )
        if self.config.provider == "anthropic":
            return self._chat_anthropic(messages, tools, tool_choice)
        return self._chat_openai(messages, tools, tool_choice)

    # ------------------------------------------------------------------
    # Anthropic
    # ------------------------------------------------------------------

    def _chat_anthropic(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        tool_choice: dict | None,
    ) -> str | dict:
        # Anthropic requires the system prompt as a top-level parameter,
        # not as a message with role="system".
        system: str | None = None
        user_messages: list[dict] = []
        for m in messages:
            if m["role"] == "system":
                system = m["content"]
            else:
                user_messages.append(m)

        kwargs: dict[str, Any] = dict(
            model=self.config.model,
            max_tokens=self.config.max_tokens,
            temperature=self.config.temperature,
            messages=user_messages,
        )
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = tools
        if tool_choice:
            kwargs["tool_choice"] = tool_choice

        response = self._client.messages.create(**kwargs)
        logger.debug("Anthropic response: stop_reason=%s", response.stop_reason)

        for block in response.content:
            if block.type == "tool_use":
                return block.input   # dict — validated by Pydantic in the caller

        return response.content[0].text

    # ------------------------------------------------------------------
    # OpenAI
    # ------------------------------------------------------------------

    def _chat_openai(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        tool_choice: dict | None,
    ) -> str | dict:
        kwargs: dict[str, Any] = dict(
            model=self.config.model,
            temperature=self.config.temperature,
            max_tokens=self.config.max_tokens,
            messages=messages,
        )
        if tools:
            # Convert Anthropic-style tool defs (input_schema) to OpenAI format (parameters).
            kwargs["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t["description"],
                        "parameters": t["input_schema"],
                    },
                }
                for t in tools
            ]
        if tool_choice:
            # Anthropic: {"type": "tool", "name": "submit_verdict"}
            # OpenAI:    {"type": "function", "function": {"name": "submit_verdict"}}
            if tool_choice.get("type") == "tool":
                kwargs["tool_choice"] = {
                    "type": "function",
                    "function": {"name": tool_choice["name"]},
                }

        response = self._client.chat.completions.create(**kwargs)
        choice = response.choices[0]
        logger.debug("OpenAI response: finish_reason=%s", choice.finish_reason)

        if choice.message.tool_calls:
            return json.loads(choice.message.tool_calls[0].function.arguments)

        content = choice.message.content
        if content is None:
            raise RuntimeError(
                f"OpenAI returned neither text nor tool calls "
                f"(finish_reason={choice.finish_reason!r}). "
                "This usually means the response was truncated — try increasing max_tokens in config.yaml."
            )
        return content
