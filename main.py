from __future__ import annotations

import logging
from pathlib import Path

import typer
from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from src.pipeline import PipelineConfig, load_config, run
from src.sandbox.builder import build_runtime_image, find_requirements, remove_runtime_image

# Load .env before any code that reads os.environ (including LLMClient).
# load_dotenv() is a no-op when .env doesn't exist, and never overrides
# variables already set in the shell — so CI/CD env vars always take precedence.
load_dotenv()

app = typer.Typer(add_completion=False, help="Autonomous LLM-as-a-Judge test generation pipeline.")
console = Console()


@app.command()
def main(
    source: Path = typer.Argument(
        ...,
        help="Path to the Python source file for which to generate tests.",
        exists=True,
        readable=True,
    ),
    config: Path = typer.Option(
        Path("config.yaml"),
        "--config", "-c",
        help="Path to the YAML configuration file.",
    ),
    output: Path = typer.Option(
        None,
        "--output", "-o",
        help="Where to write the generated test file. Defaults to test_<source>.py alongside the source.",
    ),
    max_retries: int = typer.Option(
        None,
        "--max-retries", "-r",
        help="Override the max_retries value from config.yaml.",
        min=1,
    ),
    repo_root: Path = typer.Option(
        None,
        "--repo-root",
        help="Repository root for test-file discovery. Defaults to the source file's directory.",
        exists=True,
        file_okay=False,
    ),
    requirements: Path = typer.Option(
        None,
        "--requirements", "-R",
        help=(
            "Path to a requirements.txt containing the dependencies of the module under test. "
            "Auto-detected from the repo root if not provided. "
            "These are installed into a temporary Docker image built once before the pipeline runs."
        ),
    ),
) -> None:
    if not config.exists():
        console.print(f"[red]Config file not found: {config}[/red]")
        raise typer.Exit(1)

    try:
        pipeline_config: PipelineConfig = load_config(config, max_retries_override=max_retries)
    except Exception as exc:
        console.print(f"[red]Failed to load config: {exc}[/red]")
        raise typer.Exit(1)

    root = repo_root or source.parent
    if repo_root:
        pipeline_config.repo_root = repo_root

    req_file = requirements or find_requirements(root)

    if req_file:
        console.print(f"[dim]Dependencies: {req_file}[/dim]")
    else:
        console.print(
            "[yellow]No requirements.txt found. "
            "If your module imports third-party libraries, pass --requirements <path>.[/yellow]"
        )

    console.print(
        Panel(
            f"[bold]Source file :[/bold]  {source}\n"
            f"[bold]Generator   :[/bold]  {pipeline_config.generator_llm.provider} / {pipeline_config.generator_llm.model}\n"
            f"[bold]Judge       :[/bold]  {pipeline_config.judge_llm.provider} / {pipeline_config.judge_llm.model}\n"
            f"[bold]Max retries :[/bold]  {pipeline_config.max_retries}\n"
            f"[bold]Requirements:[/bold]  {req_file or '(none)'}",
            title="[bold cyan]testgen[/bold cyan]",
            expand=False,
        )
    )

    # Build once so pip runs exactly once per invocation, not once per iteration.
    temp_image: str | None = None

    if req_file:
        with console.status(
            "[bold green]Building runtime sandbox image with your dependencies "
            "(once per run)…[/bold green]",
            spinner="dots",
        ):
            try:
                temp_image = build_runtime_image(pipeline_config.sandbox_image, req_file)
            except RuntimeError as exc:
                console.print(f"[red bold]Image build failed:[/red bold] {exc}")
                raise typer.Exit(1)

        console.print(f"[green]✓[/green] Runtime image ready: [dim]{temp_image}[/dim]")
        pipeline_config.sandbox_image = temp_image

    try:
        result = run(source, pipeline_config)
    except RuntimeError as exc:
        console.print(f"\n[red bold]Pipeline error:[/red bold] {exc}")
        raise typer.Exit(1)
    finally:
        # Always clean up the temporary image, even if the pipeline crashes.
        if temp_image:
            remove_runtime_image(temp_image)

    status_text = "[green]PASSED[/green]" if result.success else "[red]FAILED[/red]"

    table = Table(show_header=True, header_style="bold")
    table.add_column("Field", style="dim")
    table.add_column("Value")
    table.add_row("Status", status_text)
    table.add_row("Iterations used", f"{result.iterations} / {pipeline_config.max_retries}")
    table.add_row("Coverage score", f"{result.final_verdict.coverage_score:.0%}")
    table.add_row("Syntax valid", str(result.final_verdict.syntax_valid))
    console.print(table)

    if result.final_verdict.reasoning:
        console.print(f"\n[dim]Judge reasoning:[/dim] {result.final_verdict.reasoning}")

    if result.final_verdict.critical_flaws:
        console.print("\n[yellow]Remaining flaws:[/yellow]")
        for flaw in result.final_verdict.critical_flaws:
            colour = {"blocking": "red", "major": "yellow", "minor": "dim"}.get(flaw.severity, "white")
            console.print(f"  [{colour}][{flaw.severity}][/{colour}] {flaw.location}: {flaw.description}")

    out_path = output or source.parent / f"test_{source.stem}.py"
    out_path.write_text(result.final_tests, encoding="utf-8")
    console.print(f"\n[bold]Tests written to:[/bold] {out_path}")

    if not result.success:
        console.print(
            "[yellow]Pipeline did not converge within the retry limit. "
            "The best attempt has been saved.[/yellow]"
        )
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
