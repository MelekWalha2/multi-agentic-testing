from __future__ import annotations

import shutil
import tempfile
import uuid
from pathlib import Path

# Dockerfile that extends the base sandbox image and installs
# the project's own dependencies on top.
_DOCKERFILE = """\
FROM {base_image}
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
"""

# Ordered list of requirements file names to probe, most common first.
_REQUIREMENTS_CANDIDATES = [
    "requirements.txt",
    "requirements-dev.txt",
    "requirements/base.txt",
    "requirements/main.txt",
]


def find_requirements(repo_root: Path) -> Path | None:
    """Return the first requirements file found under repo_root, or None."""
    return next(
        (repo_root / name for name in _REQUIREMENTS_CANDIDATES
         if (repo_root / name).exists()),
        None,
    )


def build_runtime_image(base_image: str, requirements_file: Path) -> str:
    """
    Derive a new Docker image from base_image with the project's dependencies
    pre-installed and return its tag.

    This is called ONCE before the agentic loop so that all iterations share
    the same image. The reason is performance: pip install can take tens of
    seconds, and running it inside every container would multiply that cost by
    the number of retries for no benefit — the dependencies are identical each
    time.

    The base image already has pytest, pytest-mock, and pytest-cov. This step
    only adds the packages listed in the project's requirements file.
    """
    try:
        import docker
        import docker.errors
    except ImportError as exc:
        raise RuntimeError("docker package not installed. Run: pip install docker") from exc

    try:
        client = docker.from_env()
    except Exception as exc:
        raise RuntimeError("Could not connect to Docker. Is Docker Desktop running?") from exc

    tag = f"testgen-run-{uuid.uuid4().hex[:8]}:latest"

    with tempfile.TemporaryDirectory() as ctx_dir:
        ctx = Path(ctx_dir)
        shutil.copy(requirements_file, ctx / "requirements.txt")
        (ctx / "Dockerfile").write_text(
            _DOCKERFILE.format(base_image=base_image),
            encoding="utf-8",
        )

        try:
            client.images.build(
                path=str(ctx),
                tag=tag,
                rm=True,       # remove intermediate containers on success
                forcerm=True,  # remove intermediate containers even on failure
            )
        except docker.errors.BuildError as exc:
            raise RuntimeError(
                f"Runtime image build failed — check that every package in "
                f"{requirements_file} is installable:\n{exc}"
            ) from exc

    return tag


def remove_runtime_image(tag: str) -> None:
    """Best-effort removal of the temporary runtime image after the pipeline finishes."""
    try:
        import docker
        docker.from_env().images.remove(tag, force=True)
    except Exception:
        pass
