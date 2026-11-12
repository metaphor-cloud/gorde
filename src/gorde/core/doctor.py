"""`gorde doctor`: client tools, restic, repository reachability, staging space, permissions."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from gorde.config.models import Config
from gorde.core.checks import Check, CheckStatus, failures
from gorde.core.context import build_driver
from gorde.core.credentials import CredentialDir
from gorde.core.errors import GordeError, PreflightError
from gorde.core.logging import Logger, log
from gorde.core.plan import resolve_staging
from gorde.core.staging import free_bytes
from gorde.restic.client import Restic
from gorde.sources.base import SourceDriver
from gorde.sources.registry import get_driver_class

MIN_STAGING_FREE = 256 << 20


@dataclass
class DoctorReport:
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not failures(self.checks)

    def render(self) -> str:
        width = max((len(c.name) for c in self.checks), default=10)
        lines = []
        for c in self.checks:
            mark = {"ok": "ok  ", "warn": "warn", "fail": "FAIL", "skip": "skip"}[c.status]
            lines.append(f"{mark}  {c.name.ljust(width)}  {c.detail}")
        lines.append("")
        lines.append("result: " + ("ok" if self.ok else f"{len(failures(self.checks))} failing"))
        return "\n".join(lines)


def check_dir_writable(name: str, path: Path) -> Check:
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        probe = path / f".gorde-probe-{os.getpid()}"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as e:
        return Check(
            name,
            "fail",
            f"{path}: {e.strerror}",
            reason="dir_not_writable",
            data={"path": str(path)},
        )
    mode = path.stat().st_mode & 0o777
    if mode & 0o077 and os.name != "nt":
        return Check(
            name,
            "warn",
            f"{path} is mode {oct(mode)}; group/other can read staging data",
            reason="dir_permissive",
            data={"path": str(path), "mode": oct(mode)},
        )
    return Check(name, "ok", f"{path} writable", data={"path": str(path)})


def check_restic(restic: Restic) -> Check:
    try:
        v = restic.check_version()
    except PreflightError as e:
        return Check("restic", "fail", e.message, reason=e.reason, data=e.data)
    return Check("restic", "ok", f"restic {v}", data={"version": str(v)})


def check_repository(name: str, restic: Restic) -> Check:
    try:
        initialized = restic.is_initialized()
    except GordeError as e:
        return Check(f"repository:{name}", "fail", e.message, reason=e.reason, data=e.data)
    if not initialized:
        return Check(
            f"repository:{name}",
            "fail",
            f"{restic.url}: not initialized (run `gorde init <job>`)",
            reason="repo_not_initialized",
        )
    return Check(f"repository:{name}", "ok", f"{restic.url} reachable and initialized")


def _driver_checks(name: str, driver: SourceDriver) -> list[Check]:
    try:
        checks = driver.preflight()
    except GordeError as e:
        return [Check(f"source:{name}", "fail", e.message, reason=e.reason, data=e.data)]
    return [Check(f"source:{name}:{c.name}", c.status, c.detail, c.reason, c.data) for c in checks]


def run_doctor(
    config: Config, *, job: str | None = None, logger: Logger | None = None
) -> DoctorReport:
    lg = logger or log
    report = DoctorReport()
    jobs = {job: config.job(job)} if job else dict(config.jobs)
    repo_names = {j.repository for j in jobs.values()} if job else set(config.repositories)
    source_names = {j.source for j in jobs.values()} if job else set(config.sources)

    report.checks.append(check_dir_writable("lock_dir", config.lock_dir))

    restic_ok = False
    with CredentialDir() as creds:
        # restic itself, checked once through the first repository or a bare client
        first_repo = next(iter(config.repositories.values()), None)
        if first_repo is None:
            bare = Restic("", password_file=creds.write("none", ""), binary="restic", logger=lg)
            c = check_restic(bare)
            report.checks.append(c)
            restic_ok = c.status == "ok"
        for name in sorted(repo_names):
            repo_cfg = config.repositories[name]
            try:
                with Restic.open(repo_cfg, logger=lg) as restic:
                    if first_repo is not None and name == sorted(repo_names)[0]:
                        c = check_restic(restic)
                        report.checks.append(c)
                        restic_ok = c.status == "ok"
                    if restic_ok:
                        report.checks.append(check_repository(name, restic))
                    else:
                        report.checks.append(
                            Check(
                                f"repository:{name}",
                                "skip",
                                "restic unavailable",
                                reason="restic_missing",
                            )
                        )
            except GordeError as e:
                report.checks.append(
                    Check(f"repository:{name}", "fail", e.message, reason=e.reason, data=e.data)
                )

        for name in sorted(source_names):
            src = config.sources[name]
            try:
                cls = get_driver_class(src.engine)
            except GordeError as e:
                report.checks.append(Check(f"source:{name}", "fail", e.message, reason=e.reason))
                continue
            job_name = next((jn for jn, j in jobs.items() if j.source == name), None)
            if job_name is None:
                job_name = next((jn for jn, j in config.jobs.items() if j.source == name), None)
            if job_name is None:
                report.checks.append(
                    Check(f"source:{name}", "skip", f"{cls.engine}: no job references this source")
                )
                continue
            driver = build_driver(config, job_name, credentials=creds, logger=lg)
            report.checks.extend(_driver_checks(name, driver))

        for name, jcfg in sorted(jobs.items()):
            src = config.sources[jcfg.source]
            try:
                caps = get_driver_class(src.engine).capabilities
            except GordeError:
                continue
            try:
                staging = resolve_staging(jcfg, caps)
            except GordeError as e:
                report.checks.append(
                    Check(f"job:{name}:staging", "fail", e.message, reason=e.reason)
                )
                continue
            if staging == "always":
                root = config.staging_root(jcfg)
                report.checks.append(check_dir_writable(f"job:{name}:staging", root))
                try:
                    free = free_bytes(root)
                except OSError as e:
                    report.checks.append(
                        Check(
                            f"job:{name}:staging_space",
                            "fail",
                            str(e),
                            reason="staging_stat_failed",
                        )
                    )
                    continue
                status: CheckStatus = "ok" if free >= MIN_STAGING_FREE else "warn"
                report.checks.append(
                    Check(
                        f"job:{name}:staging_space",
                        status,
                        f"{free / (1 << 30):.1f} GiB free at {root}",
                        reason=None if status == "ok" else "staging_low_space",
                        data={"free_bytes": free},
                    )
                )
            else:
                report.checks.append(
                    Check(f"job:{name}:staging", "ok", "stream mode, no staging disk")
                )
            if jcfg.retention.is_empty():
                report.checks.append(
                    Check(
                        f"job:{name}:retention",
                        "warn",
                        "no retention configured; prune will refuse",
                        reason="retention_empty",
                    )
                )
    for c in report.checks:
        if c.status == "fail":
            lg.warn(
                "doctor check failed",
                reason=c.reason or "check_failed",
                check=c.name,
                detail=c.detail,
            )
    return report
