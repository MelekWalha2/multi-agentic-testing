# Agentic Test Generation Pipeline

A multi-agent pipeline that automatically writes, executes, and quality-judges pytest test suites for Python source files. One LLM generates the tests, a Docker sandbox physically runs them, and a second LLM judges the results against a strict rubric — looping until the tests pass or a retry limit is reached.

---

## What it does

Point it at any Python file:

```bash
python main.py src/calculator.py
```

It will:

1. Find existing test files in your repo and use them as style examples
2. Generate a complete pytest test suite with a Generator LLM
3. Execute the tests inside an isolated Docker container (no network, memory-capped)
4. Measure real line coverage with `pytest-cov` and pass the results to the Judge
5. Have a Judge LLM evaluate the results against a quality rubric, returning a structured verdict
6. If the verdict fails, feed the critique back to the Generator and retry
7. Write the best test file to disk and report the result

---

## Architecture

```
CLI (main.py)
    │
    ▼
Orchestrator (src/pipeline.py)
    │
    ├─ 1 ──▶  Context Retriever      glob repo for test_*.py → score by proximity → inject as few-shot examples
    │
    ├─ 2 ──▶  Generator LLM           ingests source file + examples → drafts pytest test suite
    │              │
    │              ▼ raw Python code
    ├─ 3 ──▶  Docker Sandbox          ephemeral container, no network, 256 MB RAM cap → runs pytest + pytest-cov
    │              │
    │              ▼ exit code + stdout + measured coverage
    ├─ 4 ──▶  Judge LLM               forced tool calling → JudgeVerdict (pass_fail, coverage_score, flaws)
    │              │
    │         ┌────┴──────────────────────────────────┐
    │         │ pass_fail: true                        │ pass_fail: false
    │         ▼                                        ▼
    │     write file, exit                    append critique to Generator's
    │                                         conversation history → retry
    │                                         (up to max_retries)
    ▼
PipelineResult  (tests file + per-iteration verdicts)
```

### Components

| Component | File | Responsibility |
|---|---|---|
| CLI | `main.py` | Typer entry point, argument parsing, Rich output |
| Orchestrator | `src/pipeline.py` | Coordinates all components, manages the agentic loop |
| Generator | `src/agents/generator.py` | Builds conversation history across retries; uses multi-pass generation for large files |
| Judge | `src/agents/judge.py` | Calls the Judge LLM with forced tool calling, returns a validated `JudgeVerdict` |
| LLM Client | `src/llm/client.py` | Provider-agnostic wrapper for Anthropic and OpenAI SDKs |
| Context Retriever | `src/context/retriever.py` | Globs the repo for test files, scores by path proximity, truncates to token budget |
| Docker Sandbox | `src/sandbox/runner.py` | Runs pytest inside an ephemeral, network-isolated container |
| Image Builder | `src/sandbox/builder.py` | Builds a runtime Docker image with project dependencies installed once per run |
| Schemas | `src/models/schemas.py` | Pydantic models (`JudgeVerdict`, `ExecutionResult`, `PipelineResult`) |
| Shared Utilities | `src/utils.py` | `load_prompt()` helper shared by all agents |
| Prompts | `prompts/` | All four prompt templates as editable Markdown files |

---

## The Agentic Loop in detail

The core insight: the Generator preserves **full conversation history** across retries. The model sees its own prior attempt alongside the Judge's critique — the same way a developer reads a code review.

```
Iteration 1:
  API receives → [system_prompt, user: "source + examples + write tests"]
  API returns  → generated_tests_v1

Iteration 2 (after Judge says FAIL):
  API receives → [system_prompt, user: "source + examples + write tests",
                  assistant: generated_tests_v1,
                  user: "FAILED — coverage 45%, flaw: missing null check, ..."]
  API returns  → generated_tests_v2   ← model can see exactly what was wrong

Iteration 3 (after Judge says FAIL again):
  API receives → [..., assistant: v2, user: new critique]
  API returns  → generated_tests_v3
```

Starting fresh each retry (without history) would give the model no feedback signal and it would likely regenerate the same flawed output.

---

## Large file handling (multi-pass generation)

For small source files the Generator makes one API call and returns the full test suite. For files larger than ~8 000 characters this would overflow the output token limit and produce a truncated, unparseable file.

Instead, the Generator uses `ast` to collect every public method and function name, then splits them into groups of 15. Each group is sent as a **separate API call** — but the complete source file is always included in every call so the model has full context about imports, class structure, and inter-method dependencies. The per-call instruction scopes the output:

```
The source file is large. Write tests ONLY for these methods (ignore all others):
  - Simulation.__init__
  - Simulation.step
  - Simulation.add_pedestrian
  ...
```

Each response stays within the token limit. After all passes complete, the results are merged into one file: import lines are deduplicated and all test classes/functions are concatenated. pytest runs the merged file as a single test suite.

On a retry the Judge's critique is forwarded to every pass so each one can address the same feedback.

---

## Structured Judge output via Tool Calling

The Judge cannot return prose. It is forced at the API protocol level to call the `submit_verdict` tool, which must conform to the `JudgeVerdict` JSON Schema:

```
JudgeVerdict
├── reasoning            str    (chain-of-thought written BEFORE the verdict)
├── pass_fail            bool
├── coverage_score       float  [0.0 – 1.0]
├── syntax_valid         bool
├── critical_flaws       list of:
│     ├── location       str    (which test function)
│     ├── description    str
│     └── severity       "blocking" | "major" | "minor"
└── improvement_suggestions  list[str]
```

The schema is generated automatically from the Pydantic class (`JudgeVerdict.model_json_schema()`), so there is one source of truth: changing the Python class updates both the API constraint and the runtime validator simultaneously.

Pass rule: `pass_fail: true` only when `coverage_score >= 0.8` AND `syntax_valid == true` AND `exit_code == 0`.

---

## Code Coverage Measurement

Coverage is measured by `pytest-cov` (backed by `coverage.py`) running inside the Docker sandbox on every iteration — not estimated by the Judge.

The sandbox runs:
```
pytest test_generated.py --tb=short -q \
  --cov=<module>                    \   # instrument the source module
  --cov-report=json:coverage.json   \   # machine-readable output parsed by the runner
  --cov-report=term-missing             # human-readable table visible in stdout for the Judge
```

After the container exits, `runner.py` reads `coverage.json` and extracts the `percent_covered` field from `totals`. This value is placed into `ExecutionResult.measured_coverage` (a `float` from 0.0–1.0, or `None` if collection failed) and forwarded to the Judge.

The Judge receives the measured number as a hard data point in its prompt:

```
| Measured line coverage | 73.4% |
```

It also sees the `term-missing` table in stdout, which lists exactly which source lines were not executed:

```
Name            Stmts   Miss  Cover   Missing
----------------------------------------------
calculator.py      25      6    76%   12-14, 23, 31, 44
```

This tells the Generator precisely where to write new tests on the next retry.

**Why the Judge still assigns `coverage_score` rather than using the raw number directly:**

Line coverage can be gamed — a test that calls every function with `assert result is not None` achieves 100% line coverage while testing nothing. The Judge uses the measured number as its baseline, then adjusts downward for weak assertions, poor isolation, or missing error paths. The final `coverage_score` reflects actual test quality, not just which lines were touched.

---

## Docker Sandbox

### Base image vs runtime image

`Dockerfile.sandbox` defines the **base image** — it contains only pytest, pytest-mock, and pytest-cov. It never needs to be changed for different projects.

Before the agentic loop starts, the pipeline builds a **runtime image** derived from the base:

```
testgen-sandbox:latest  (base — pytest + pytest-cov only)
        │
        ▼  docker build (once per pipeline run)
testgen-run-<uuid>:latest  (runtime — base + your project's dependencies)
        │
        ├──▶ iteration 1 container  (created, runs pytest, destroyed)
        ├──▶ iteration 2 container  (created, runs pytest, destroyed)
        └──▶ iteration 3 container  (created, runs pytest, destroyed)
                                              │
                                    runtime image removed
```

The runtime image is built once, reused across every retry iteration, and deleted automatically when the pipeline finishes — regardless of whether it succeeded or crashed.

**Why not install dependencies per container?** Pure performance. `pip install` can take tens of seconds, and the dependencies are identical on every iteration — there is no reason to download and install them again. Building the image once amortises that cost across the entire pipeline run.

### How the runtime image is built

The pipeline auto-detects your project's requirements file (checked in this order):

1. `requirements.txt`
2. `requirements-dev.txt`
3. `requirements/base.txt`
4. `requirements/main.txt`

You can also specify it explicitly with `--requirements`.

If no requirements file is found, the base image is used as-is (fine for stdlib-only modules).

### Security constraints per container

- `network_mode=none` — generated code cannot make outbound calls
- `mem_limit=256m` — caps memory consumption
- `cpu_quota=50000` (50% of one core) — prevents CPU exhaustion
- `user=65534:65534` (nobody:nogroup) — LLM-generated code does not run as root
- `remove=False` + manual `container.remove(force=True)` in `finally` — guarantees cleanup even on exceptions

---

## Progress output

The pipeline prints its current step to the terminal as it runs.

Small file (single API call per iteration):

```
Scanning repo for test examples…
[1/3] Generating tests…
[1/3] Running sandbox…
[1/3] Judging results…
[1/3] Verdict: FAILED (coverage 42%)
[2/3] Generating tests…
[2/3] Running sandbox…
[2/3] Judging results…
[2/3] Verdict: PASSED
```

Large file (multi-pass generation — one API call per method group):

```
Scanning repo for test examples…
[1/3] Generating tests…
    pass 1/3: Simulation.__init__, Simulation.step, Simulation.add_pedestrian…
    pass 2/3: Simulation.compute_distances, Simulation._make_move…
    pass 3/3: Simulation.get_statistics…
[1/3] Running sandbox…
[1/3] Judging results…
[1/3] Verdict: FAILED (coverage 61%)
...
```

If the pipeline crashes mid-run, the last printed line tells you which step it was on.

---

## Prerequisites

- Python 3.11 or later
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) installed and running
- An Anthropic or OpenAI API key (or both, depending on your `config.yaml`)

---

## Installation

**1. Clone and set up a virtual environment**

```bash
git clone <repo-url>
cd multiagentictesting
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS / Linux:
source .venv/bin/activate
```

**2. Install Python dependencies**

```bash
pip install -e .
```

**3. Add your API key**

```bash
cp .env.example .env    # macOS / Linux
copy .env.example .env  # Windows
```

Open `.env` and fill in your key:

```
ANTHROPIC_API_KEY=sk-ant-...
```

The pipeline loads `.env` automatically on startup. If the variable is already set in your shell (e.g. in CI), the shell value takes precedence over the file.

**4. Build the base sandbox Docker image (one-time setup)**

```bash
docker build -f Dockerfile.sandbox -t testgen-sandbox:latest .
```

This only needs to be done once. You never need to edit `Dockerfile.sandbox` — project-specific dependencies are handled automatically at runtime from your `requirements.txt`.

---

## Configuration

Edit `config.yaml` to choose providers and models:

```yaml
generator:
  provider: anthropic          # or: openai
  model: claude-sonnet-4-6
  temperature: 0.4             # some variance helps explore edge cases

judge:
  provider: anthropic          # can be different from generator
  model: claude-sonnet-4-6
  temperature: 0.0             # deterministic — same input must give same verdict

max_retries: 3
sandbox_image: testgen-sandbox:latest
```

Supported providers: `anthropic`, `openai`. The Generator and Judge can use different providers.

---

## Usage

**Basic**

```bash
python main.py path/to/your_module.py
```

Generates `test_your_module.py` in the same directory as the source file.

**All options**

```bash
python main.py path/to/your_module.py \
  --config config.yaml \               # default
  --output tests/test_custom.py \      # custom output path
  --max-retries 5 \                    # override config value
  --repo-root . \                      # root for test-file discovery (few-shot context)
  --requirements requirements.txt      # auto-detected if omitted
```

The `--requirements` flag is usually not needed — the pipeline finds `requirements.txt` in the repo root automatically. Pass it explicitly only when your requirements file is in a non-standard location.

**Exit codes**

| Code | Meaning |
|---|---|
| `0` | Tests passed the Judge's rubric |
| `1` | Pipeline error, or max retries reached without passing |

This makes the tool CI-friendly — a non-zero exit code fails the pipeline step.

---

## Customising the prompts

All prompts are plain Markdown files in `prompts/`. Edit them without touching Python code:

| File | Controls |
|---|---|
| `generator_system.md` | Generator's persona, hard rules, mocking conventions |
| `generator_user.md` | Template for the source file + few-shot context injection |
| `judge_system.md` | Evaluation rubric, scoring guidelines, pass/fail threshold |
| `judge_user.md` | Template for source + tests + execution results sent to Judge |

---

## Project structure

```
multiagentictesting/
├── main.py                    CLI entry point
├── config.yaml                Provider / model / retry configuration
├── pyproject.toml             Python package and dependencies
├── Dockerfile.sandbox         Base image for the execution sandbox
├── .env                       Your API keys (never commit this)
├── .env.example               API key template
│
├── prompts/
│   ├── generator_system.md
│   ├── generator_user.md
│   ├── judge_system.md
│   └── judge_user.md
│
└── src/
    ├── pipeline.py            Orchestrator and agentic loop
    ├── utils.py               Shared load_prompt() helper
    ├── models/
    │   └── schemas.py         Pydantic models (JudgeVerdict, ExecutionResult, PipelineResult)
    ├── llm/
    │   └── client.py          Anthropic + OpenAI wrapper (unified interface)
    ├── context/
    │   └── retriever.py       Glob-based few-shot test retrieval
    ├── agents/
    │   ├── generator.py       Generator LLM agent
    │   └── judge.py           Judge LLM agent (tool-call forced structured output)
    └── sandbox/
        ├── runner.py          Docker container execution
        └── builder.py         Runtime image build and cleanup
```

---

## Extending the project

**Add a new LLM provider**
Implement `_build_client()` and `_chat_<provider>()` in `src/llm/client.py`. Add the provider name to the `Literal` type in `LLMConfig` and to `config.yaml`.

**Change the pass threshold**
Edit the decision rule in `prompts/judge_system.md` — no Python changes required.

**Add project-specific dependencies to the sandbox**
Add them to your `requirements.txt`. The pipeline installs them automatically into the runtime image before the loop starts.

**Change the verdict schema**
Edit `JudgeVerdict` in `src/models/schemas.py`. The Pydantic class automatically updates both the API tool schema and the runtime validator.
