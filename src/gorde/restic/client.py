"""Subprocess wrapper over restic. Parses JSON output, surfaces exit codes, refuses < 0.14."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import threading
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, Any

from pydantic import BaseModel, ConfigDict, Field

from gorde.config.models import RepositoryConfig
from gorde.core.credentials import CredentialDir
from gorde.core.errors import PreflightError, RepositoryError
from gorde.core.logging import Logger, log
from gorde.core.versions import Version

MIN_RESTIC = Version((0, 14))
CHUNK = 1 << 20

# restic exit codes (0.17+; older versions use 1 for most of these)
RC_OK = 0
RC_FATAL = 1
RC_GO_RUNTIME = 2
RC_BACKUP_INCOMPLETE = 3
RC_NO_REPOSITORY = 10
RC_REPO_LOCKED = 11
RC_WRONG_PASSWORD = 12
RC_INTERRUPTED = 130


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    short_id: str
    time: datetime
    hostname: str = ""
    username: str = ""
    tags: list[str] = Field(default_factory=list)
    paths: list[str] = Field(default_factory=list)
    parent: str | None = None

    def tag_value(self, key: str) -> str | None:
        prefix = key + ":"
        for t in self.tags:
            if t.startswith(prefix):
                return t[len(prefix) :]
        return None


@dataclass
class BackupSummary:
    snapshot_id: str
    files_new: int = 0
    files_changed: int = 0
    files_unmodified: int = 0
    data_added: int = 0
    data_added_packed: int = 0
    total_files_processed: int = 0
    total_bytes_processed: int = 0
    total_duration: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> BackupSummary:
        return cls(
            snapshot_id=str(d.get("snapshot_id", "")),
            files_new=int(d.get("files_new", 0)),
            files_changed=int(d.get("files_changed", 0)),
            files_unmodified=int(d.get("files_unmodified", 0)),
            data_added=int(d.get("data_added", 0)),
            data_added_packed=int(d.get("data_added_packed", 0)),
            total_files_processed=int(d.get("total_files_processed", 0)),
            total_bytes_processed=int(d.get("total_bytes_processed", 0)),
            total_duration=float(d.get("total_duration", 0.0)),
            raw=d,
        )


@dataclass
class StdinBackupResult:
    summary: BackupSummary
    sha256: str
    size_bytes: int


@dataclass
class ForgetResult:
    keep: list[Snapshot]
    remove: list[Snapshot]
    raw: list[dict[str, Any]]


def _classify(rc: int, stderr: str) -> str:
    text = stderr.lower()
    if rc == RC_NO_REPOSITORY or "is there a repository at the following location" in text:
        return "repo_not_initialized"
    if (
        rc == RC_REPO_LOCKED
        or "unable to create lock" in text
        or "repository is already locked" in text
    ):
        return "repo_locked"
    if rc == RC_WRONG_PASSWORD or "wrong password" in text:
        return "repo_wrong_password"
    if rc == RC_BACKUP_INCOMPLETE:
        return "backup_incomplete"
    if rc == RC_INTERRUPTED:
        return "interrupted"
    return "restic_failed"


class _Drain:
    """Read a child's stdout/stderr on threads so a full pipe never blocks the child."""

    def __init__(self, proc: subprocess.Popen[bytes], *, stdout: bool = True) -> None:
        self._out: list[bytes] = []
        self._err: list[bytes] = []
        self._threads: list[threading.Thread] = []
        if stdout and proc.stdout is not None:
            self._threads.append(self._start(proc.stdout, self._out))
        if proc.stderr is not None:
            self._threads.append(self._start(proc.stderr, self._err))

    @staticmethod
    def _start(stream: IO[bytes], sink: list[bytes]) -> threading.Thread:
        def run() -> None:
            with contextlib.suppress(OSError, ValueError):
                sink.append(stream.read())

        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    def finish(self) -> tuple[bytes, bytes]:
        for t in self._threads:
            t.join()
        return b"".join(self._out), b"".join(self._err)


class Restic:
    """One restic repository. Use `Restic.open(config)` as a context manager.

    The repository password is written to a 0600 file in a private directory and passed
    through `RESTIC_PASSWORD_FILE`; it never appears in argv.
    """

    def __init__(
        self,
        url: str,
        *,
        password_file: Path,
        env: dict[str, str] | None = None,
        binary: str = "restic",
        cache_dir: Path | None = None,
        options: Sequence[str] = (),
        logger: Logger | None = None,
    ) -> None:
        self.url = url
        self.binary = binary
        self.options = list(options)
        self.log = logger or log
        self._env: dict[str, str] = {
            **os.environ,
            **(env or {}),
            "RESTIC_REPOSITORY": url,
            "RESTIC_PASSWORD_FILE": str(password_file),
        }
        self._env.pop("RESTIC_PASSWORD", None)
        self._env.pop("RESTIC_PASSWORD_COMMAND", None)
        if cache_dir is not None:
            self._env["RESTIC_CACHE_DIR"] = str(cache_dir)
        self._version: Version | None = None
        self._children: set[subprocess.Popen[bytes]] = set()

    @classmethod
    @contextlib.contextmanager
    def open(cls, config: RepositoryConfig, *, logger: Logger | None = None) -> Iterator[Restic]:
        with CredentialDir() as creds:
            password_file = creds.write("restic-password", config.password.resolve())
            env = {k: v.resolve() for k, v in config.env.items()}
            yield cls(
                config.url,
                password_file=password_file,
                env=env,
                binary=config.restic_binary,
                cache_dir=config.cache_dir,
                options=config.options,
                logger=logger,
            )

    # -- process plumbing -------------------------------------------------------------

    def _argv(self, args: Sequence[str]) -> list[str]:
        argv = [self.binary, *args]
        for opt in self.options:
            argv += ["-o", opt]
        return argv

    def terminate_children(self, _signum: int | None = None) -> None:
        for p in list(self._children):
            with contextlib.suppress(OSError):
                p.terminate()

    def _run(
        self,
        args: Sequence[str],
        *,
        check: bool = True,
        input_bytes: bytes | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        argv = self._argv(args)
        self.log.debug("restic exec", argv=argv)
        try:
            proc = subprocess.run(
                argv,
                input=input_bytes,
                capture_output=True,
                env=self._env,
                check=False,
                timeout=timeout,
            )
        except FileNotFoundError as e:
            raise PreflightError(
                f"restic binary {self.binary!r} not found on PATH",
                reason="restic_missing",
                binary=self.binary,
            ) from e
        except subprocess.TimeoutExpired as e:
            raise RepositoryError(
                f"restic {args[0]} timed out after {timeout}s",
                reason="restic_timeout",
                command=args[0],
            ) from e
        if check and proc.returncode != 0:
            raise self._error(args, proc.returncode, proc.stderr)
        return proc

    def _error(self, args: Sequence[str], rc: int, stderr: bytes) -> RepositoryError:
        text = stderr.decode(errors="replace").strip()
        reason = _classify(rc, text)
        self.log.error(
            "restic command failed",
            reason=reason,
            command=args[0] if args else "",
            exit_code=rc,
            stderr=text[-2000:],
        )
        first = next((ln for ln in text.splitlines() if ln.strip()), "")
        return RepositoryError(
            f"restic {args[0] if args else ''} failed (exit {rc}): {first}",
            reason=reason,
            exit_code=rc,
            stderr=text[-2000:],
        )

    @staticmethod
    def _json_lines(data: bytes) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for raw_line in data.splitlines():
            line = raw_line.strip()
            if not line.startswith(b"{"):
                continue
            with contextlib.suppress(json.JSONDecodeError):
                obj = json.loads(line)
                if isinstance(obj, dict):
                    out.append(obj)
        return out

    # -- version ------------------------------------------------------------------

    def version(self) -> Version:
        if self._version is None:
            if shutil.which(self.binary) is None:
                raise PreflightError(
                    f"restic binary {self.binary!r} not found on PATH",
                    reason="restic_missing",
                    binary=self.binary,
                )
            proc = self._run(["version"])
            self._version = Version.parse(proc.stdout.decode(errors="replace"))
        return self._version

    def check_version(self) -> Version:
        v = self.version()
        if v < MIN_RESTIC:
            raise PreflightError(
                f"restic {v} is too old; need >= {MIN_RESTIC} for repository v2 compression",
                reason="restic_too_old",
                version=str(v),
                minimum=str(MIN_RESTIC),
            )
        return v

    # -- repository lifecycle -----------------------------------------------------

    def is_initialized(self) -> bool:
        proc = self._run(["cat", "config"], check=False)
        if proc.returncode == 0:
            return True
        reason = _classify(proc.returncode, proc.stderr.decode(errors="replace"))
        if reason == "repo_not_initialized":
            return False
        raise self._error(["cat", "config"], proc.returncode, proc.stderr)

    def init(self) -> None:
        self._run(["init", "--repository-version", "2"])
        self.log.info("repository initialized", url=self.url)

    def config(self) -> dict[str, Any]:
        proc = self._run(["cat", "config"])
        result: dict[str, Any] = json.loads(proc.stdout)
        return result

    # -- backup -------------------------------------------------------------------

    def backup(
        self,
        paths: Sequence[Path],
        *,
        tags: Sequence[str],
        host: str | None = None,
        exclude: Sequence[str] = (),
        cwd: Path | None = None,
    ) -> BackupSummary:
        args = ["backup", "--json", "--no-scan"]
        for t in tags:
            args += ["--tag", t]
        if host:
            args += ["--host", host]
        for ex in exclude:
            args += ["--exclude", ex]
        args += [str(p) for p in paths]
        argv = self._argv(args)
        self.log.debug("restic exec", argv=argv)
        proc = subprocess.run(argv, capture_output=True, env=self._env, check=False, cwd=cwd)
        if proc.returncode != 0:
            raise self._error(args, proc.returncode, proc.stderr)
        return self._summary(args, proc.stdout, proc.stderr)

    def _summary(self, args: Sequence[str], stdout: bytes, stderr: bytes) -> BackupSummary:
        for obj in self._json_lines(stdout):
            if obj.get("message_type") == "summary":
                s = BackupSummary.from_json(obj)
                self.log.info(
                    "snapshot created",
                    snapshot=s.snapshot_id[:8],
                    files_new=s.files_new,
                    files_changed=s.files_changed,
                    data_added=s.data_added,
                    bytes_processed=s.total_bytes_processed,
                )
                return s
        raise RepositoryError(
            "restic backup produced no summary",
            reason="restic_no_summary",
            stderr=stderr.decode(errors="replace")[-2000:],
        )

    def backup_stdin(
        self,
        reader: IO[bytes],
        *,
        filename: str,
        tags: Sequence[str],
        host: str | None = None,
        on_chunk: Callable[[bytes], None] | None = None,
        before_eof: Callable[[], None] | None = None,
    ) -> StdinBackupResult:
        """Pipe `reader` into `restic backup --stdin`, hashing it on the way.

        `filename` must be stable across runs for the same job and object, or restic's
        parent-snapshot selection misses and dedup degrades.

        restic saves the snapshot when its stdin reaches EOF. `before_eof` runs after
        `reader` is exhausted and before stdin is closed: if it raises, restic is killed
        first, so a failed producer never leaves a snapshot behind. Forgetting one later
        would need delete rights the backup role may not have.
        """
        args = ["backup", "--json", "--stdin", "--stdin-filename", filename]
        for t in tags:
            args += ["--tag", t]
        if host:
            args += ["--host", host]
        argv = self._argv(args)
        self.log.debug("restic exec", argv=argv)
        digest = hashlib.sha256()
        size = 0
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self._env,
        )
        self._children.add(proc)
        assert proc.stdin is not None
        drain = _Drain(proc)
        try:
            try:
                while True:
                    chunk = reader.read(CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
                    size += len(chunk)
                    proc.stdin.write(chunk)
                    if on_chunk:
                        on_chunk(chunk)
                if before_eof:
                    before_eof()
            except BrokenPipeError:
                pass
            except BaseException:
                # kill before stdin closes: EOF is what makes restic save the snapshot
                with contextlib.suppress(OSError):
                    proc.kill()
                raise
            finally:
                with contextlib.suppress(OSError, ValueError):
                    proc.stdin.close()
            stdout, stderr = drain.finish()
            proc.wait()
        except BaseException:
            with contextlib.suppress(OSError):
                proc.kill()
            drain.finish()
            proc.wait()
            self.log.warn(
                "restic stdin backup aborted before eof",
                reason="stdin_backup_aborted",
                filename=filename,
            )
            raise
        finally:
            self._children.discard(proc)
        if proc.returncode != 0:
            raise self._error(args, proc.returncode, stderr)
        summary = self._summary(args, stdout, stderr)
        return StdinBackupResult(summary=summary, sha256=digest.hexdigest(), size_bytes=size)

    # -- read side ----------------------------------------------------------------

    def snapshots(
        self, *, tags: Sequence[str] = (), host: str | None = None, latest: int | None = None
    ) -> list[Snapshot]:
        args = ["snapshots", "--json"]
        if tags:
            args += ["--tag", ",".join(tags)]
        if host:
            args += ["--host", host]
        if latest:
            args += ["--latest", str(latest)]
        proc = self._run(args)
        raw = json.loads(proc.stdout or b"[]")
        if raw is None:
            return []
        return [Snapshot.model_validate(s) for s in raw]

    def snapshot(self, snapshot_id: str) -> Snapshot:
        proc = self._run(["snapshots", "--json", snapshot_id])
        raw = json.loads(proc.stdout or b"[]")
        if not raw:
            raise RepositoryError(
                f"snapshot {snapshot_id} not found", reason="snapshot_missing", snapshot=snapshot_id
            )
        return Snapshot.model_validate(raw[0])

    def ls(self, snapshot_id: str) -> list[dict[str, Any]]:
        proc = self._run(["ls", "--json", snapshot_id])
        return [o for o in self._json_lines(proc.stdout) if o.get("struct_type") == "node"]

    def dump(self, snapshot_id: str, path: str) -> bytes:
        proc = self._run(["dump", snapshot_id, path])
        return proc.stdout

    def dump_to(self, snapshot_id: str, path: str, dest: Path) -> int:
        """Stream one file out of a snapshot into `dest`; returns bytes written."""
        args = ["dump", snapshot_id, path]
        argv = self._argv(args)
        self.log.debug("restic exec", argv=argv)
        written = 0
        with dest.open("wb") as fh:
            proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self._env
            )
            self._children.add(proc)
            assert proc.stdout is not None
            err_drain = _Drain(proc, stdout=False)
            try:
                while True:
                    chunk = proc.stdout.read(CHUNK)
                    if not chunk:
                        break
                    fh.write(chunk)
                    written += len(chunk)
                _, stderr = err_drain.finish()
                proc.wait()
            except BaseException:
                err_drain.finish()
                with contextlib.suppress(OSError):
                    proc.kill()
                proc.wait()
                raise
            finally:
                self._children.discard(proc)
        if proc.returncode != 0:
            raise self._error(args, proc.returncode, stderr)
        return written

    def restore(
        self,
        snapshot_id: str,
        target: Path,
        *,
        include: Sequence[str] = (),
        verify: bool = True,
    ) -> None:
        args = ["restore", snapshot_id, "--target", str(target)]
        for inc in include:
            args += ["--include", inc]
        if verify:
            args.append("--verify")
        self._run(args)

    def check(self, *, read_data_subset: str | None = None) -> str:
        args = ["check"]
        if read_data_subset:
            args += ["--read-data-subset", read_data_subset]
        proc = self._run(args)
        return proc.stdout.decode(errors="replace") + proc.stderr.decode(errors="replace")

    def forget(
        self,
        *,
        tags: Sequence[str],
        keep: dict[str, int | str],
        dry_run: bool = False,
        prune: bool = False,
        group_by: str = "host,paths,tags",
    ) -> ForgetResult:
        args = ["forget", "--json", "--tag", ",".join(tags), "--group-by", group_by]
        for key, val in keep.items():
            args += [f"--keep-{key.replace('_', '-')}", str(val)]
        if dry_run:
            args.append("--dry-run")
        if prune:
            args.append("--prune")
        proc = self._run(args)
        raw = json.loads(proc.stdout or b"[]") if proc.stdout.strip().startswith(b"[") else []
        keep_snaps: list[Snapshot] = []
        remove_snaps: list[Snapshot] = []
        for group in raw:
            for s in group.get("keep") or []:
                keep_snaps.append(Snapshot.model_validate(s))
            for s in group.get("remove") or []:
                remove_snaps.append(Snapshot.model_validate(s))
        return ForgetResult(keep=keep_snaps, remove=remove_snaps, raw=raw)

    def forget_snapshots(self, snapshot_ids: Sequence[str], *, prune: bool = False) -> None:
        if not snapshot_ids:
            return
        args = ["forget", *snapshot_ids]
        if prune:
            args.append("--prune")
        self._run(args)

    def prune(self) -> str:
        proc = self._run(["prune"])
        return proc.stdout.decode(errors="replace")

    def stats(self, snapshot_ids: Sequence[str] = (), *, mode: str = "raw-data") -> dict[str, Any]:
        proc = self._run(["stats", "--json", "--mode", mode, *snapshot_ids])
        result: dict[str, Any] = json.loads(proc.stdout)
        return result
