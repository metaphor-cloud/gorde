"""Throwaway restore targets for `gorde verify --restore`.

Two provisioners: a container per engine (Docker or Apple `container`), or a configured
scratch instance. Teardown is guaranteed by the context manager, including on signal.
"""

from __future__ import annotations

import contextlib
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

from gorde.config.models import JobConfig, RestoreVerifyConfig
from gorde.core.errors import VerificationError
from gorde.core.logging import Logger
from gorde.core.versions import Version
from gorde.sources.base import RestoreTarget

MSSQL_YEARS = {17: "2025", 16: "2022", 15: "2019", 14: "2017"}


def default_image(engine: str, variant: str | None, server_version: str | None) -> str | None:
    """The image whose server matches the backup's server version, so the restore is faithful.

    A dump from a newer server frequently does not load into an older one (new GUCs, syntax).
    """
    v = Version.parse(server_version) if server_version else None
    if engine == "postgres":
        return f"postgres:{v.major}" if v else "postgres:16"
    if engine == "mysql" and variant == "mariadb":
        return f"mariadb:{v.parts[0]}.{v.parts[1]}" if v and len(v.parts) > 1 else "mariadb:11"
    if engine == "mysql":
        return f"mysql:{v.parts[0]}.{v.parts[1]}" if v and len(v.parts) > 1 else "mysql:8"
    if engine == "mssql":
        year = MSSQL_YEARS.get(v.major, "2022") if v else "2022"
        return f"mcr.microsoft.com/mssql/server:{year}-latest"
    return None


SCRATCH_PASSWORD_PREFIX = "Gorde!Vfy"  # noqa: S105 - a prefix; the secret part is random per run
MSSQL_SERVER_STAGING = "/gorde-staging"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def container_cli(preferred: str) -> list[str] | None:
    candidates = [preferred] if preferred != "auto" else ["docker", "container"]
    for cli in candidates:
        path = shutil.which(cli)
        if not path:
            continue
        probe = ["info"] if cli == "docker" else ["system", "status"]
        if subprocess.run([path, *probe], capture_output=True, check=False).returncode == 0:
            return [path]
    return None


def _wait(check: Callable[[], bool], *, timeout: float, what: str) -> None:
    # `check` swallows connection errors itself; nothing else may be suppressed here, or a
    # SIGTERM (raised as Interrupted inside the probe) would be eaten and the loop would spin
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return
        time.sleep(1.5)
    raise VerificationError(
        f"{what} did not become ready within {timeout:.0f}s", reason="verify_target_not_ready"
    )


@contextlib.contextmanager
def scratch_instance(cfg: RestoreVerifyConfig, log: Logger) -> Iterator[RestoreTarget]:
    inst = cfg.instance
    assert inst is not None
    log.info("verify target: configured scratch instance", host=inst.host, port=inst.port)
    yield RestoreTarget(
        host=inst.host,
        port=inst.port,
        user=inst.user,
        password=inst.password.resolve() if inst.password else None,
        options=dict(inst.options),
    )


@contextlib.contextmanager
def container_target(
    engine: str,
    variant: str | None,
    server_version: str | None,
    cfg: RestoreVerifyConfig,
    job: JobConfig,
    staging_root: Path,
    log: Logger,
    ready: Callable[[RestoreTarget], bool],
) -> Iterator[RestoreTarget]:
    cli = container_cli(cfg.runtime)
    if cli is None:
        raise VerificationError(
            "no container runtime found (docker or container); configure verify.restore.instance instead",
            reason="verify_no_runtime",
        )
    image = cfg.image or default_image(engine, variant, server_version)
    if image is None:
        raise VerificationError(
            f"no default image for {engine}", reason="verify_no_image", engine=engine
        )
    name = f"gorde-verify-{uuid.uuid4().hex[:10]}"
    port = _free_port()
    password = f"{SCRATCH_PASSWORD_PREFIX}{uuid.uuid4().hex[:12]}"
    apple = cli[0].endswith("container")
    argv = [*cli, "run", "--detach", "--name", name]
    if engine == "postgres":
        argv += ["-p", f"{port}:5432", "-e", f"POSTGRES_PASSWORD={password}"]
        user = "postgres"
    elif engine == "mysql":
        argv += [
            "-p",
            f"{port}:3306",
            "-e",
            f"MYSQL_ROOT_PASSWORD={password}",
            "-e",
            f"MARIADB_ROOT_PASSWORD={password}",
        ]
        user = "root"
    elif engine == "mssql":
        argv += ["--arch", "amd64", "-m", "2048M"] if apple else ["--platform", "linux/amd64"]
        argv += [
            "-p",
            f"{port}:1433",
            "-v",
            f"{staging_root}:{MSSQL_SERVER_STAGING}",
            "-e",
            "ACCEPT_EULA=Y",
            "-e",
            f"MSSQL_SA_PASSWORD={password}",
            "-e",
            "MSSQL_PID=Developer",
        ]
        user = "sa"
    else:
        raise VerificationError(
            f"{engine} has no container provisioner", reason="verify_no_provisioner", engine=engine
        )
    argv += [*cfg.extra_args, image]
    log.info("verify target: starting container", engine=engine, image=image, name=name, port=port)
    target = RestoreTarget(host="127.0.0.1", port=port, user=user, password=password)
    if engine == "mssql":
        target.options["server_staging_path"] = MSSQL_SERVER_STAGING
        target.options["integrated_auth"] = False
    # the removal is registered before the container is started: a signal during `run` must
    # still tear down whatever was created under this name
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise VerificationError(
                f"container start failed: {proc.stderr.strip()[-500:]}",
                reason="verify_container_failed",
            )
        _wait(
            lambda: ready(target),
            timeout=cfg.ready_timeout_seconds,
            what=f"{engine} container {name}",
        )
        log.info("verify target ready", name=name)
        yield target
    finally:
        if apple:
            # Apple container: delete refuses a running container; stop it first
            subprocess.run([*cli, "stop", name], capture_output=True, check=False)
            rm = [*cli, "delete", name]
        else:
            rm = [*cli, "rm", "-f", name]
        res = subprocess.run(rm, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            log.error(
                "verify target not removed",
                reason="verify_teardown_failed",
                name=name,
                stderr=res.stderr[-300:],
            )
        else:
            log.info("verify target removed", name=name)
