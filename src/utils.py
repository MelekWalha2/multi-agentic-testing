from __future__ import annotations

import logging
from pathlib import Path

# One level up from src/ — resolves to the project root regardless of cwd.
_PROJECT_ROOT = Path(__file__).parent.parent


def load_prompt(name: str) -> str:
    """Read a prompt template from the prompts/ directory by filename."""
    return (_PROJECT_ROOT / "prompts" / name).read_text(encoding="utf-8")


def get_logger(name: str) -> logging.Logger:
    """Return a module-level logger. Configure the root logger in main.py."""
    return logging.getLogger(name)
