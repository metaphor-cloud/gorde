"""typer layer over the SDK. No logic of its own: load config, call, print, map exit codes."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import typer

from gorde._version import __version__
from gorde.core import logging as glog
from gorde.core.errors import ExitCode, GordeError
from gorde.sdk import Gorde
from gorde.sources.base import RestoreTarget

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Multi-engine database backup and restore on restic.",
    context_settings={"help_option_names": ["-h", "--help"]},
)


class State:
    config_path: Path = Path(os.environ.get("GORDE_CONFIG", "gorde.yaml"))
    as_json: bool = False


state = State()


def _gorde() -> Gorde:
    return Gorde.from_file(state.config_path)


def _emit(obj: Any, human: Callable[[], str]) -> None:
    if state.as_json:
        typer.echo(json.dumps(obj, indent=2, default=str))
    else:
        typer.echo(human())


def _guard(fn: Callable[[], int]) -> None:
    try:
        code = fn()
    except GordeError as e:
        if not state.as_json:
            typer.echo(f"error: {e.message}", err=True)
        else:
            typer.echo(
                json.dumps({"error": e.message, "reason": e.reason, "exit_code": int(e.exit_code)})
            )
        raise typer.Exit(int(e.exit_code)) from None
    raise typer.Exit(code)


@app.callback()
def _root(
    config: Annotated[
        Path, typer.Option("--config", "-c", envvar="GORDE_CONFIG", help="Config file")
    ] = Path("gorde.yaml"),
    log_format: Annotated[str, typer.Option("--log-format", help="auto | json | human")] = "auto",
    log_level: Annotated[
        str, typer.Option("--log-level", help="debug | info | warn | error")
    ] = "info",
    as_json: Annotated[
        bool, typer.Option("--json", help="Machine-readable output on stdout")
    ] = False,
) -> None:
    if log_format not in ("auto", "json", "human"):
        typer.echo("error: --log-format must be auto, json or human", err=True)
        raise typer.Exit(int(ExitCode.CONFIG))
    if log_level.lower() not in ("debug", "info", "warn", "error"):
        typer.echo("error: --log-level must be debug, info, warn or error", err=True)
        raise typer.Exit(int(ExitCode.CONFIG))
    glog.configure(log_format=log_format, level=log_level)  # type: ignore[arg-type]
    state.config_path = config
    state.as_json = as_json


@app.command()
def version() -> None:
    """Print the gorde version."""
    typer.echo(__version__)


@app.command()
def doctor(job: Annotated[str | None, typer.Argument(help="Limit to one job")] = None) -> None:
    """Check client tools, restic, repositories, staging space and permissions."""

    def run() -> int:
        report = _gorde().doctor(job)
        _emit([c.__dict__ for c in report.checks], report.render)
        return int(ExitCode.OK if report.ok else ExitCode.PREFLIGHT)

    _guard(run)


@app.command()
def plan(job: str) -> None:
    """Print the resolved plan and declared capabilities. No side effects."""

    def run() -> int:
        p = _gorde().plan(job)
        _emit(p.as_dict(), p.render)
        return 0

    _guard(run)


@app.command()
def init(job: str) -> None:
    """Initialize the job's restic repository if it does not exist."""

    def run() -> int:
        created = _gorde().init_repository(job)
        _emit(
            {"initialized": created},
            lambda: "repository initialized" if created else "repository already initialized",
        )
        return 0

    _guard(run)


@app.command()
def run(job: str) -> None:
    """Back up a job into its repository."""

    def go() -> int:
        result = _gorde().run_job(job)
        _emit(
            result.as_dict(),
            lambda: (
                f"{result.status}: snapshot {result.snapshot_id or '-'} in {result.duration_seconds:.1f}s"
                + (f" ({result.error})" if result.error else "")
            ),
        )
        return int(result.exit_code)

    _guard(go)


@app.command()
def snapshots(
    job: Annotated[str | None, typer.Option("--job", help="Limit to one job")] = None,
    manifest: Annotated[bool, typer.Option("--manifest", help="Read each manifest")] = False,
) -> None:
    """List gorde snapshots."""

    def go() -> int:
        infos = _gorde().snapshots(job, with_manifest=manifest)

        def human() -> str:
            rows = []
            for i in infos:
                m = i.manifest
                extra = f"  {m.status:7} {m.dump_format} {len(m.artifacts)} artifacts" if m else ""
                rows.append(
                    f"{i.snapshot.short_id}  {i.snapshot.time:%Y-%m-%d %H:%M:%S}  {i.job or '-':20} {i.engine or '-':10}{extra}"
                )
            return "\n".join(rows) if rows else "no snapshots"

        _emit(
            [
                {
                    "id": i.snapshot.id,
                    "short_id": i.snapshot.short_id,
                    "time": i.snapshot.time.isoformat(),
                    "job": i.job,
                    "engine": i.engine,
                    "tags": i.snapshot.tags,
                    "manifest": i.manifest.model_dump(mode="json") if i.manifest else None,
                }
                for i in infos
            ],
            human,
        )
        return 0

    _guard(go)


@app.command()
def restore(
    job: str,
    snapshot: Annotated[str, typer.Option("--snapshot", help="latest or a snapshot id")] = "latest",
    at: Annotated[
        str | None,
        typer.Option(
            "--at", help="Point in time: ISO-8601, unix seconds or `latest` (base + log replay)"
        ),
    ] = None,
    database: Annotated[
        list[str] | None, typer.Option("--database", help="Restore only these databases")
    ] = None,
    target_database: Annotated[
        str | None, typer.Option("--target-database", help="Restore under this name")
    ] = None,
    target_host: Annotated[str | None, typer.Option("--target-host")] = None,
    target_port: Annotated[int | None, typer.Option("--target-port")] = None,
    target_user: Annotated[str | None, typer.Option("--target-user")] = None,
    target_path: Annotated[
        Path | None, typer.Option("--target-path", help="File engines: destination file")
    ] = None,
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing target")] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print the plan without restoring")
    ] = False,
) -> None:
    """Restore a snapshot. Refuses to overwrite an existing target without --force."""

    def go() -> int:
        target = RestoreTarget(
            database=target_database,
            host=target_host,
            port=target_port,
            user=target_user,
            path=target_path,
        )
        out = _gorde().restore(
            job,
            snapshot=snapshot,
            at=at,
            target=target,
            databases=database,
            force=force,
            dry_run=dry_run,
        )

        def human() -> str:
            lines = [
                f"snapshot {out.snapshot_id[:8]}" + (" (dry run)" if out.result.dry_run else "")
            ]
            lines += [f"  {' '.join(c)}" for c in out.result.commands]
            lines += [f"  note: {n}" for n in out.result.notes]
            lines.append("restored: " + (", ".join(out.result.restored) or "nothing"))
            return "\n".join(lines)

        _emit(out.as_dict(), human)
        return 0

    _guard(go)


@app.command()
def verify(
    job: str,
    snapshot: Annotated[str, typer.Option("--snapshot")] = "latest",
    restore: Annotated[
        bool, typer.Option("--restore", help="Level 3: restore into a throwaway target")
    ] = False,
) -> None:
    """Verify a snapshot: sha256 (1), engine-level (2), or by actual restore (3)."""

    def go() -> int:
        out = _gorde().verify(job, snapshot=snapshot, restore=restore)

        def human() -> str:
            lines = [
                f"{'ok' if c.passed else 'FAIL'}  level {c.level}  {c.method:14} {c.object or ''}  {c.detail or ''}".rstrip()
                for c in out.checks
            ]
            lines.append(f"result: {'passed' if out.passed else 'FAILED'} (level {out.level})")
            return "\n".join(lines)

        _emit(out.as_dict(), human)
        return int(ExitCode.OK if out.passed else ExitCode.VERIFICATION)

    _guard(go)


@app.command()
def prune(
    job: str,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show the plan only")] = False,
) -> None:
    """Apply retention: restic forget by policy, then prune. Never runs inside `run`."""

    def go() -> int:
        out = _gorde().prune(job, dry_run=dry_run)

        def human() -> str:
            lines = [
                f"keep:    {', '.join(out.keep) or '-'}",
                f"remove:  {', '.join(out.remove) or '-'}",
            ]
            if out.skipped_unverified:
                lines.append(
                    f"skipped (no newer verified snapshot): {', '.join(out.skipped_unverified)}"
                )
            lines.append(
                "dry run, nothing removed"
                if out.dry_run
                else ("pruned" if out.pruned else "nothing removed")
            )
            return "\n".join(lines)

        _emit(out.as_dict(), human)
        return 0

    _guard(go)


@app.command()
def check(
    job: str,
    read_data_subset: Annotated[
        str | None, typer.Option("--read-data-subset", help="Read a sample of pack data, e.g. 5%")
    ] = None,
) -> None:
    """Run `restic check` on the job's repository (bit-rot detection)."""

    def go() -> int:
        out = _gorde().check(job, read_data_subset=read_data_subset)
        _emit({"ok": True, "output": out}, lambda: out.strip() or "repository ok")
        return 0

    _guard(go)


beacon_app = typer.Typer(help="Beacon (oceanridge) integration.", no_args_is_help=True)
app.add_typer(beacon_app, name="beacon")


@beacon_app.command("test")
def beacon_test(job: str) -> None:
    """Send a status-0 ping and print the server's response verbatim."""

    def go() -> int:
        resp = _gorde().beacon_test(job)
        _emit(
            resp.__dict__,
            lambda: (
                (
                    f"HTTP {resp.status_code}"
                    if resp.status_code is not None
                    else f"no response ({resp.error})"
                )
                + f" after {resp.attempts} attempt(s)\n{resp.text}".rstrip()
            ),
        )
        return 0 if resp.ok else int(ExitCode.SOURCE)

    _guard(go)


def main() -> None:
    try:
        app()
    except KeyboardInterrupt:
        sys.exit(int(ExitCode.INTERRUPTED))


if __name__ == "__main__":
    main()
