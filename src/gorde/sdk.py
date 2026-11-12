"""The public API. The CLI is a thin shell over this."""

from __future__ import annotations

import json
from pathlib import Path

from gorde._version import __version__
from gorde.beacon import BeaconClient, BeaconNotifier, BeaconResponse
from gorde.config.loader import load_config, load_config_text
from gorde.config.models import Config
from gorde.core.context import open_job
from gorde.core.doctor import DoctorReport, run_doctor
from gorde.core.errors import ConfigError, RepositoryError
from gorde.core.job import RunResult, run_job
from gorde.core.logging import log
from gorde.core.notify import Notifier
from gorde.core.plan import JobPlan, build_plan
from gorde.core.restore import RestoreOutcome, restore_job
from gorde.core.retention import PruneOutcome, prune_job
from gorde.core.snapshots import SnapshotInfo, list_snapshots
from gorde.core.verify import VerifyOutcome, verify_job
from gorde.sources.base import RestoreTarget


class Gorde:
    def __init__(self, config: Config) -> None:
        self.config = config

    @classmethod
    def from_file(cls, path: Path | str) -> Gorde:
        return cls(load_config(path))

    @classmethod
    def from_text(cls, text: str) -> Gorde:
        return cls(load_config_text(text))

    def doctor(self, job: str | None = None) -> DoctorReport:
        return run_doctor(self.config, job=job)

    def plan(self, job: str) -> JobPlan:
        with open_job(self.config, job) as ctx:
            return build_plan(self.config, ctx, ctx.driver.plan())

    def init_repository(self, job: str) -> bool:
        """Initialize the job's repository. Returns False if it already was."""
        with open_job(self.config, job) as ctx:
            ctx.restic.check_version()
            if ctx.restic.is_initialized():
                return False
            ctx.restic.init()
            return True

    def run_job(self, job: str, *, notifier: Notifier | None = None) -> RunResult:
        return run_job(self.config, job, notifier=notifier or self._notifier(job))

    def _notifier(self, job: str) -> Notifier | None:
        cfg = self.config.job(job).beacon
        if cfg is None or not cfg.enabled:
            return None
        return BeaconNotifier(BeaconClient(cfg, logger=log.bind(job=job)))

    def beacon_test(self, job: str) -> BeaconResponse:
        """Send a status-0 ping and return the server's response verbatim."""
        cfg = self.config.job(job).beacon
        if cfg is None:
            raise ConfigError(
                f"job {job!r} has no beacon configured", reason="beacon_not_configured"
            )
        client = BeaconClient(cfg, logger=log.bind(job=job))
        return client.ping(
            0, json.dumps({"event": "test", "job": job, "gorde_version": __version__})
        )

    def snapshots(
        self, job: str | None = None, *, with_manifest: bool = False
    ) -> list[SnapshotInfo]:
        if job is not None:
            with open_job(self.config, job) as ctx:
                return list_snapshots(ctx.restic, job=job, with_manifest=with_manifest)
        out: list[SnapshotInfo] = []
        seen_repos: set[str] = set()
        for name, jcfg in self.config.jobs.items():
            if jcfg.repository in seen_repos:
                continue
            seen_repos.add(jcfg.repository)
            with open_job(self.config, name) as ctx:
                out.extend(list_snapshots(ctx.restic, with_manifest=with_manifest))
        if not self.config.jobs:
            raise RepositoryError("no jobs configured", reason="no_jobs")
        return out

    def restore(
        self,
        job: str,
        *,
        snapshot: str = "latest",
        at: str | None = None,
        target: RestoreTarget | None = None,
        databases: list[str] | None = None,
        force: bool = False,
        dry_run: bool = False,
    ) -> RestoreOutcome:
        return restore_job(
            self.config,
            job,
            snapshot=snapshot,
            at=at,
            target=target,
            databases=databases,
            force=force,
            dry_run=dry_run,
        )

    def verify(self, job: str, *, snapshot: str = "latest", restore: bool = False) -> VerifyOutcome:
        return verify_job(self.config, job, snapshot=snapshot, restore=restore)

    def check(self, job: str, *, read_data_subset: str | None = None) -> str:
        """`restic check` on the job's repository; `read_data_subset` e.g. `5%` reads pack data."""
        with open_job(self.config, job) as ctx:
            ctx.restic.check_version()
            out = ctx.restic.check(read_data_subset=read_data_subset)
            ctx.log.info("repository check passed", read_data_subset=read_data_subset)
            return out

    def prune(self, job: str, *, dry_run: bool = False) -> PruneOutcome:
        return prune_job(self.config, job, dry_run=dry_run)
