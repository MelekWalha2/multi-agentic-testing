from __future__ import annotations

from pathlib import Path

_CHARS_PER_TOKEN = 4   # rough approximation for truncation budget


def get_relevant_tests(
    source_path: Path,
    repo_root: Path | None = None,
    max_examples: int = 2,
    token_budget: int = 4000,
) -> str:
    """
    Glob the repo for test files, rank them by relevance to `source_path`,
    and return the top-K concatenated as a single string for injection into
    the Generator's few-shot context.

    Ranking heuristics (additive score):
      +10  exact name match:   test_foo.py  <->  foo.py
      +3   partial name match: foo appears in candidate stem
      +0.5 per shared directory level (proximity)
      +1   file is a "useful" size (1 KB - 20 KB)
    """
    root = repo_root or source_path.parent

    candidates = list(root.rglob("test_*.py")) + list(root.rglob("*_test.py"))
    candidates = [p for p in candidates if p.resolve() != source_path.resolve()]

    if not candidates:
        return ""

    scored = sorted(
        ((_score(source_path, p), p) for p in candidates),
        key=lambda x: x[0],
        reverse=True,
    )

    char_budget = token_budget * _CHARS_PER_TOKEN
    sections: list[str] = []

    for _, path in scored[:max_examples]:
        if char_budget <= 0:
            break
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if len(content) > char_budget:
            content = content[:char_budget] + "\n# ... (truncated for token budget)"
        sections.append(f"# --- Example: {path.name} ---\n{content}")
        char_budget -= len(content)

    return "\n\n".join(sections)


def _score(source: Path, candidate: Path) -> float:
    s = 0.0
    stem = source.stem
    cand_stem = candidate.stem

    if cand_stem in (f"test_{stem}", f"{stem}_test"):
        s += 10.0
    elif stem in cand_stem:
        s += 3.0

    try:
        src_parts = source.resolve().parent.parts
        cand_parts = candidate.resolve().parent.parts
        s += sum(a == b for a, b in zip(src_parts, cand_parts)) * 0.5
    except Exception:
        pass

    try:
        size = candidate.stat().st_size
        if 1_000 < size < 20_000:
            s += 1.0
    except Exception:
        pass

    return s
