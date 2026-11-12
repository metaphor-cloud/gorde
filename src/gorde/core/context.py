"""Shared wiring: build a driver and a restic client for a job."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from dataclasses import dataclass

from gorde.config.models import Config, JobConfig, RepositoryConfig, SourceConfig
from gorde.core.credentials import CredentialDir
from gorde.core.logging import Logger, log
from gorde.core.manifest import Manifest
from gorde.core.tools import ToolLocator
from gorde.restic.client import Restic
from gorde.sources.base import DriverContext, SourceDriver
from gorde.sources.registry import get_driver_class


@dataclass
class JobContext:
    config: Config
    job_name: str
    job: JobConfig
    source: SourceConfig
    repository: RepositoryConfig
    driver: SourceDriver
    restic: Restic
    credentials: CredentialDir
    log: Logger

    @property
    def chain(self) -> str:
        """The recovery-chain identity: the source's chain_group, else the source name."""
        return self.source.chain_group or self.job.source


def build_driver(
    config: Config,
    job_name: str,
    *,
    credentials: CredentialDir,
    logger: Logger,
    restic: Restic | None = None,
) -> SourceDriver:
    job = config.job(job_name)
    source = config.sources[job.source]
    cls = get_driver_class(source.engine)

    def history() -> list[Manifest]:
        if restic is None:
            return []
        from gorde.core.snapshots import list_snapshots

        infos = list_snapshots(restic, job=job_name, with_manifest=True)
        return [i.manifest for i in reversed(infos) if i.manifest is not None]

    ctx = DriverContext(
        log=logger,
        credentials=credentials,
        tools=ToolLocator(),
        job=job,
        job_name=job_name,
        staging_root=config.staging_root(job),
        history=history,
    )
    return cls(source, ctx)


@contextlib.contextmanager
def open_job(
    config: Config, job_name: str, *, run_id: str | None = None, logger: Logger | None = None
) -> Iterator[JobContext]:
    job = config.job(job_name)
    base = (logger or log).bind(job=job_name, source=job.source)
    if run_id:
        base = base.bind(run_id=run_id)
    with (
        CredentialDir() as creds,
        Restic.open(config.repositories[job.repository], logger=base) as restic,
    ):
        driver = build_driver(config, job_name, credentials=creds, logger=base, restic=restic)
        yield JobContext(
            config=config,
            job_name=job_name,
            job=job,
            source=config.sources[job.source],
            repository=config.repositories[job.repository],
            driver=driver,
            restic=restic,
            credentials=creds,
            log=base,
        )
