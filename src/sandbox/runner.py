from __future__ import annotations

import json
import tempfile
from pathlib import Path

import requests.exceptions

from ..models.schemas import ExecutionResult
from ..utils import get_logger

logger = get_logger(__name__)

_TIMEOUT_SECONDS = 60


def _parse_coverage(coverage_json_path: Path) -> float | None:
    """
    Read the coverage.json written by pytest-cov and return a 0.0–1.0 float.
    Returns None if the file is missing or malformed (e.g. import errors
    prevented coverage from being collected at all).
    """
    try:
        data = json.loads(coverage_json_path.read_text(encoding="utf-8"))
        pct = data["totals"]["percent_covered"]   # 0.0–100.0
        return round(pct / 100.0, 4)
    except Exception:
        return None


def _stop_and_remove(container: object) -> None:
    """Gracefully stop then force-remove a container. Best-effort — never raises."""
    try:
        container.stop(timeout=5)   # type: ignore[union-attr]
    except Exception:
        pass
    try:
        container.remove(force=True)   # type: ignore[union-attr]
    except Exception:
        pass


def run_tests(
    source_code: str,
    test_code: str,
    source_filename: str = "module_under_test.py",
    image: str = "testgen-sandbox:latest",
) -> ExecutionResult:
    """
    Write source_code and test_code into a temporary directory, mount it into
    an ephemeral Docker container, run pytest, and return the captured output.

    Security properties enforced by Docker flags:
      network_mode="none"       — generated code cannot make outbound calls
      mem_limit="256m"          — caps memory consumption
      cpu_quota=50000           — 50 % of one CPU core
      user="65534:65534"        — runs as nobody:nogroup, not root
      remove=False + _stop_and_remove() — ensures cleanup even on timeout/exception

    """
    try:
        import docker
        import docker.errors
    except ImportError as exc:
        raise RuntimeError("docker package not installed. Run: pip install docker") from exc

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        source_stem = Path(source_filename).stem  # e.g. "calculator" from "calculator.py"

        # Use the original source filename so the generated tests can do
        # `from calculator import ...` rather than `from module_under_test import ...`.
        (tmp / source_filename).write_text(source_code, encoding="utf-8")
        (tmp / "test_generated.py").write_text(test_code, encoding="utf-8")

        coverage_json_path = tmp / "coverage.json"

        try:
            client = docker.from_env()
        except Exception as exc:
            raise RuntimeError(
                "Could not connect to Docker. Is Docker Desktop running?"
            ) from exc

        container = None
        try:
            logger.info("Starting sandbox container: image=%s source=%s", image, source_filename)
            container = client.containers.run(
                image=image,
                command=[
                    "pytest", "test_generated.py",
                    "--tb=short", "-q",
                    f"--cov={source_stem}",
                    "--cov-report=json:coverage.json",  # machine-readable: parsed below
                    "--cov-report=term-missing",         # human-readable: visible in stdout for Judge
                ],
                volumes={str(tmp): {"bind": "/workspace", "mode": "rw"}},
                working_dir="/workspace",
                network_mode="none",
                mem_limit="256m",
                cpu_period=100_000,
                cpu_quota=50_000,
                user="65534:65534",   # nobody:nogroup — do not run LLM-generated code as root
                remove=False,         # manual removal after we collect logs
                detach=True,
                stdout=True,
                stderr=True,
            )

            try:
                wait_result = container.wait(timeout=_TIMEOUT_SECONDS)
                logs = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
                exit_code: int = wait_result.get("StatusCode", -1)
                measured = _parse_coverage(coverage_json_path)
                logger.info("Container finished: exit_code=%d coverage=%s", exit_code, measured)
                return ExecutionResult(
                    exit_code=exit_code,
                    stdout=logs,
                    stderr="",
                    timed_out=False,
                    measured_coverage=measured,
                )

            except requests.exceptions.ReadTimeout:
                logger.warning("Container timed out after %ds", _TIMEOUT_SECONDS)
                try:
                    logs = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
                except Exception:
                    logs = ""
                return ExecutionResult(
                    exit_code=-1,
                    stdout=logs,
                    stderr=f"Timed out after {_TIMEOUT_SECONDS}s.",
                    timed_out=True,
                    measured_coverage=_parse_coverage(coverage_json_path),
                )

            except Exception as exc:
                logger.warning("Container wait failed: %s", exc)
                try:
                    logs = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
                except Exception:
                    logs = ""
                return ExecutionResult(
                    exit_code=-1,
                    stdout=logs,
                    stderr=str(exc),
                    timed_out=False,
                    measured_coverage=_parse_coverage(coverage_json_path),
                )

        except docker.errors.ImageNotFound:
            raise RuntimeError(
                f"Sandbox image '{image}' not found.\n"
                f"Build it once with:\n"
                f"  docker build -f Dockerfile.sandbox -t {image} ."
            )
        except docker.errors.DockerException as exc:
            raise RuntimeError(f"Docker error: {exc}") from exc
        finally:
            if container is not None:
                _stop_and_remove(container)
