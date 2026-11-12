"""Preflight for `run`: the doctor subset that must pass before a job touches anything."""

from __future__ import annotations

from gorde.core.checks import Check, failures
from gorde.core.context import JobContext
from gorde.core.doctor import check_dir_writable, check_repository, check_restic
from gorde.core.errors import PreflightError
from gorde.core.plan import ResolvedStaging


def preflight(ctx: JobContext, staging: ResolvedStaging) -> list[Check]:
    checks: list[Check] = [check_restic(ctx.restic)]
    if checks[0].status == "ok":
        checks.append(check_repository(ctx.job.repository, ctx.restic))
    checks.extend(ctx.driver.preflight())
    if staging == "always":
        checks.append(check_dir_writable("staging", ctx.config.staging_root(ctx.job)))
    bad = failures(checks)
    for c in checks:
        if c.status in ("warn", "fail"):
            ctx.log.warn(
                "preflight check",
                reason=c.reason or "preflight",
                check=c.name,
                status=c.status,
                detail=c.detail,
            )
    if bad:
        raise PreflightError(
            "preflight failed: " + "; ".join(f"{c.name}: {c.detail}" for c in bad),
            reason=bad[0].reason or "preflight_failed",
            checks=[{"name": c.name, "reason": c.reason, "detail": c.detail} for c in bad],
        )
    return checks
