"""The ``testguard`` command line interface.

Deliberately the first surface built. A CLI that runs a real project end to end
proves the sandbox and the regression engine work before any web tier exists, and
it stays the fastest way to iterate on them afterwards.
"""

from __future__ import annotations

import logging
import math
import subprocess
import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from ..core.junit import TestStatus
from ..core.regression import RegressionReport, baseline_durations, compare
from ..db import init_db, session_scope
from ..db.store import load_baseline, load_history, persist_run, recent_runs
from ..engine.events import EventKind, RunEvent
from ..engine.executor import RunOutcome, execute_run
from ..errors import TestGuardError
from ..sandbox.reaper import DEFAULT_MAX_AGE_S, reap
from ..sandbox.runner import get_docker_client, silence_docker_teardown_noise
from ..spec import find_spec_file, load_spec

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Automated unit and regression testing in a sandboxed environment.",
)
console = Console()

EXIT_OK = 0
EXIT_REGRESSION = 1
EXIT_ERROR = 2

STARTER_SPEC = """\
version: 1
name: {name}

suites:
  - name: unit
    image: python:3.12-slim
    # `setup` gets network access; the test command does not. Dependencies are
    # installed with egress attached, then TestGuard disconnects it before your
    # tests run.
    network: setup
    setup: pip install --user -r requirements.txt pytest
    command: pytest --junitxml=$TESTGUARD_RESULTS_DIR/unit.xml
    timeout: 600
"""


def _git(project_dir: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(
            ["git", *args],
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = out.stdout.strip()
    return value if out.returncode == 0 and value else None


def _status_text(status: TestStatus) -> Text:
    colors = {
        TestStatus.PASSED: "green",
        TestStatus.FAILED: "red",
        TestStatus.ERROR: "red",
        TestStatus.SKIPPED: "yellow",
    }
    return Text(status.value, style=colors.get(status, "white"))


def _make_printer(verbose: bool):
    """Render the executor's event stream to the terminal.

    This is the same stream the worker will publish to Redis for the dashboard --
    the CLI just happens to render it locally.
    """

    def printer(event: RunEvent) -> None:
        if event.kind is EventKind.LOG:
            if verbose:
                style = "red" if event.stream == "stderr" else "dim"
                console.print(Text(f"  {event.message}", style=style))
        elif event.kind is EventKind.SUITE_STARTED:
            console.print(Rule(f"[bold]{event.suite}[/bold]", style="cyan"))
            console.print(
                f"[dim]image {event.data.get('image')} · "
                f"network {event.data.get('network')}[/dim]"
            )
        elif event.kind is EventKind.PHASE_STARTED:
            console.print(f"[cyan]▸[/cyan] {event.message}")
        elif event.kind is EventKind.SUITE_FINISHED:
            failed = event.data.get("failed", 0)
            colour = "red" if failed else "green"
            console.print(
                f"[{colour}]{event.message}[/{colour}] "
                f"[dim]({event.data.get('duration_s')}s)[/dim]"
            )
        elif event.kind is EventKind.WARNING:
            console.print(f"[yellow]![/yellow] {event.message}")
        elif event.kind is EventKind.RUN_STARTED:
            console.print(f"[bold]{event.message}[/bold]")

    return printer


def _print_failures(outcome: RunOutcome) -> None:
    failures = [
        case
        for suite in outcome.suites
        for case in suite.results.cases
        if case.status.is_failure
    ]
    if not failures:
        return

    console.print()
    console.print(Rule("Failures", style="red"))
    for case in failures:
        console.print(f"[red]✗[/red] [bold]{case.test_id}[/bold]")
        if case.message:
            console.print(f"  {case.message}")
        if case.details:
            tail = case.details.strip().splitlines()[-6:]
            for line in tail:
                console.print(f"  [dim]{line}[/dim]")
        console.print()


def _print_summary(outcome: RunOutcome) -> None:
    table = Table(title="Suites", show_lines=False, title_justify="left")
    table.add_column("suite")
    table.add_column("passed", justify="right")
    table.add_column("failed", justify="right")
    table.add_column("skipped", justify="right")
    table.add_column("time", justify="right")
    table.add_column("notes")

    for suite in outcome.suites:
        notes = []
        if suite.setup_failed:
            notes.append("[red]setup failed[/red]")
        if suite.timed_out:
            notes.append("[yellow]timed out[/yellow]")
        if suite.error:
            notes.append(f"[red]{suite.error}[/red]")
        if suite.flaky:
            notes.append(f"[yellow]{len(suite.flaky)} flaky[/yellow]")
        table.add_row(
            suite.suite,
            str(suite.results.passed),
            f"[red]{suite.results.failed}[/red]" if suite.results.failed else "0",
            str(suite.results.skipped),
            f"{suite.duration_s:.1f}s",
            " ".join(notes),
        )

    console.print()
    console.print(table)


def _print_regressions(report: RegressionReport) -> None:
    console.print()
    console.print(Rule("Regression analysis", style="magenta"))

    if not report.had_baseline:
        console.print("[dim]No green baseline yet -- this run becomes the baseline.[/dim]")
        return

    if report.new_failures:
        console.print(f"[bold red]{len(report.new_failures)} new failure(s)[/bold red] "
                      "[dim](passed in baseline, failing now)[/dim]")
        for case in report.new_failures:
            marker = " [yellow](flaky)[/yellow]" if case.test_id in report.flaky else ""
            console.print(f"  [red]✗[/red] {case.test_id}{marker}")

    if report.fixed:
        console.print(f"[bold green]{len(report.fixed)} fixed[/bold green]")
        for case in report.fixed:
            console.print(f"  [green]✓[/green] {case.test_id}")

    if report.perf_regressions:
        console.print(
            f"[bold yellow]{len(report.perf_regressions)} slower than baseline[/bold yellow]"
        )
        for perf in report.perf_regressions:
            # A baseline that rounds to zero makes the ratio infinite, which reads
            # as a bug rather than a result. Report the added time instead.
            change = (
                f"{perf.factor:.1f}x"
                if math.isfinite(perf.factor)
                else f"+{perf.delta_ms:.0f}ms"
            )
            baseline = (
                f"{perf.baseline_ms:.1f}"
                if perf.baseline_ms < 10
                else f"{perf.baseline_ms:.0f}"
            )
            console.print(
                f"  [yellow]▲[/yellow] {perf.test_id} "
                f"[dim]{baseline}ms → {perf.current_ms:.0f}ms ({change})[/dim]"
            )

    if report.flaky:
        console.print(f"[bold yellow]{len(report.flaky)} flaky[/bold yellow] "
                      "[dim](inconsistent across reruns; not counted as regressions)[/dim]")
        for test_id in report.flaky:
            console.print(f"  [yellow]~[/yellow] {test_id}")

    if report.new_tests:
        console.print(f"[dim]{len(report.new_tests)} new test(s)[/dim]")
    if report.removed_tests:
        console.print(f"[dim]{len(report.removed_tests)} test(s) no longer reported[/dim]")

    if not any(
        (report.new_failures, report.fixed, report.perf_regressions, report.flaky)
    ):
        console.print("[green]No change from baseline.[/green]")


@app.command()
def init(
    path: Annotated[Path, typer.Argument(help="Project directory")] = Path("."),
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing spec")] = False,
) -> None:
    """Write a starter testguard.yml into a project."""
    path = path.resolve()
    target = path / "testguard.yml"
    if target.exists() and not force:
        console.print(f"[yellow]{target} already exists[/yellow] (use --force to overwrite)")
        raise typer.Exit(EXIT_ERROR)

    target.write_text(STARTER_SPEC.format(name=path.name), encoding="utf-8")
    console.print(f"[green]Wrote {target}[/green]")
    console.print("Edit the suite, then run: [bold]testguard run[/bold]")


@app.command()
def doctor() -> None:
    """Check that TestGuard can reach Docker and create a sandbox."""
    try:
        client = get_docker_client()
        version = client.version()
    except TestGuardError as exc:
        console.print(f"[red]✗ Docker unreachable[/red]\n{exc}")
        raise typer.Exit(EXIT_ERROR) from exc

    console.print(f"[green]✓[/green] Docker {version.get('Version')} "
                  f"(API {version.get('ApiVersion')})")

    runtimes = client.info().get("Runtimes", {})
    if "runsc" in runtimes:
        console.print("[green]✓[/green] gVisor (runsc) available -- set "
                      "TESTGUARD_SANDBOX_RUNTIME=runsc for kernel-level isolation")
    else:
        console.print("[yellow]![/yellow] gVisor not installed; sandboxes use standard "
                      "container isolation (see docs/SECURITY.md)")


@app.command()
def run(
    path: Annotated[Path, typer.Argument(help="Project directory to test")] = Path("."),
    suite: Annotated[
        list[str] | None, typer.Option("--suite", "-s", help="Run only these suites")
    ] = None,
    reruns: Annotated[
        int, typer.Option("--reruns", help="Re-run a failing suite N times to detect flakes")
    ] = 0,
    verbose: Annotated[
        bool, typer.Option("--verbose", "-v", help="Stream sandbox output")
    ] = False,
    no_store: Annotated[
        bool, typer.Option("--no-store", help="Do not record this run in history")
    ] = False,
    db: Annotated[str | None, typer.Option("--db", help="Database URL override")] = None,
) -> None:
    """Run a project's suites in the sandbox and report regressions."""
    path = path.resolve()
    try:
        spec = load_spec(path)
    except TestGuardError as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(EXIT_ERROR) from exc

    branch = _git(path, "rev-parse", "--abbrev-ref", "HEAD")
    commit = _git(path, "rev-parse", "HEAD")

    try:
        outcome = execute_run(
            path, spec, emit=_make_printer(verbose), only=list(suite) if suite else None,
            reruns=reruns,
        )
    except TestGuardError as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(EXIT_ERROR) from exc

    _print_summary(outcome)
    _print_failures(outcome)

    report = RegressionReport(had_baseline=False)
    if not no_store:
        init_db(db)
        with session_scope(db) as session:
            found = load_baseline(session, spec.name, branch=branch)
            history = load_history(session, spec.name, limit=20)
            baseline_cases = found[1] if found else None
            report = compare(
                baseline_cases,
                outcome.all_cases,
                expected_durations=baseline_durations(history) if history else None,
                flaky=outcome.flaky,
            )
            persist_run(
                session, outcome, branch=branch, commit_sha=commit, source_path=str(path)
            )
        _print_regressions(report)
        if report.had_baseline and found is not None:
            console.print(f"[dim]baseline: run {found[0].id} "
                          f"({found[0].started_at:%Y-%m-%d %H:%M})[/dim]")

    console.print()
    if outcome.status == "error":
        console.print("[bold red]RUN ERRORED[/bold red] -- a suite could not execute")
        raise typer.Exit(EXIT_ERROR)
    if outcome.failed or report.is_regression:
        console.print(f"[bold red]FAILED[/bold red] · {report.summary()}")
        raise typer.Exit(EXIT_REGRESSION)
    console.print(f"[bold green]PASSED[/bold green] · {outcome.passed} tests · "
                  f"{outcome.duration_s:.1f}s · {report.summary()}")


@app.command()
def history(
    path: Annotated[Path, typer.Argument(help="Project directory")] = Path("."),
    limit: Annotated[int, typer.Option("--limit", "-n")] = 15,
    db: Annotated[str | None, typer.Option("--db")] = None,
) -> None:
    """Show recent runs for a project."""
    path = path.resolve()
    try:
        spec = load_spec(path)
    except TestGuardError as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(EXIT_ERROR) from exc

    init_db(db)
    with session_scope(db) as session:
        runs = recent_runs(session, spec.name, limit=limit)

    if not runs:
        console.print(f"[dim]No recorded runs for {spec.name}.[/dim]")
        return

    table = Table(title=f"{spec.name} — recent runs", title_justify="left")
    table.add_column("run")
    table.add_column("when")
    table.add_column("status")
    table.add_column("passed", justify="right")
    table.add_column("failed", justify="right")
    table.add_column("time", justify="right")
    table.add_column("branch")

    for r in runs:
        status = r.status.value if hasattr(r.status, "value") else str(r.status)
        colour = {"passed": "green", "failed": "red", "error": "red"}.get(status, "yellow")
        table.add_row(
            r.id,
            f"{r.started_at:%Y-%m-%d %H:%M}",
            f"[{colour}]{status}[/{colour}]",
            str(r.passed),
            str(r.failed),
            f"{r.duration_s:.1f}s",
            r.branch or "-",
        )
    console.print(table)


@app.command()
def reap_orphans(
    max_age_hours: Annotated[float, typer.Option("--max-age-hours")] = DEFAULT_MAX_AGE_S / 3600,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="List without removing")] = False,
) -> None:
    """Remove sandbox containers and networks left behind by interrupted runs."""
    report = reap(max_age_s=max_age_hours * 3600, dry_run=dry_run)
    for name in report.containers:
        console.print(f"  container {name}")
    for name in report.networks:
        console.print(f"  network   {name}")
    prefix = "[dim]would reap[/dim]" if dry_run else "[green]reaped[/green]"
    console.print(f"{prefix} {report.containers.__len__()} container(s), "
                  f"{len(report.networks)} network(s)")


@app.command()
def validate(
    path: Annotated[Path, typer.Argument(help="Project directory")] = Path("."),
) -> None:
    """Check a testguard.yml without running anything."""
    path = path.resolve()
    try:
        spec = load_spec(path)
    except TestGuardError as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(EXIT_ERROR) from exc

    console.print(f"[green]✓[/green] {find_spec_file(path)} is valid")
    for s in spec.suites:
        console.print(
            f"  [bold]{s.name}[/bold] · {s.image} · network={s.network.value} "
            f"· timeout={s.timeout}s"
        )


def main() -> None:  # pragma: no cover - entry point
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    silence_docker_teardown_noise()
    try:
        app()
    except TestGuardError as exc:
        console.print(f"[red]✗ {exc}[/red]")
        sys.exit(EXIT_ERROR)


if __name__ == "__main__":  # pragma: no cover
    main()
