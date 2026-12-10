# gorde - design

A headless, CLI-first database backup and restore tool with a Python SDK. It drives each
engine's own proven client to produce a restorable artifact, then stores that artifact in a
restic repository. No cloud service, no control plane, no phone-home. Backup and restore work
in a fully air-gapped client environment given the repository and its key.

## Scope

v1 engines: PostgreSQL, MySQL/MariaDB, Microsoft SQL Server, SQLite.
v1 repository: restic, and only restic.

### Non-goals

- **We do not write a repository format.** Content-addressed chunking, dedup, encryption and
  key wrapping, snapshot semantics, retention GC that is safe under concurrent writers,
  resumable multipart upload, repo integrity check and repair - restic has all of it, hardened.
  A bug in any of those destroys backups silently and you find out at restore time. There is no
  `plain` adapter and no repository abstraction layer; restic is the storage design.
- No scheduler daemon. `gorde run` is one-shot; cron and systemd timers schedule it.
- No filesystem, VM, or application backup. Databases only.
- No GUI, no web service, no agent.
- `BACKUP DATABASE ... TO URL` (MSSQL direct-to-S3) is deliberately unsupported: it writes
  outside the repository, so it gets no dedup, no restic integrity checking, and no unified
  retention.

### Why this is not restic-with-extra-steps

restic knows nothing about databases: no consistency semantics, no online-backup orchestration,
no per-engine restore, no PITR from WAL/binlog/log chains, no proof-by-restore. Per-engine tools
that do know (pgbackrest, barman, WAL-G, xtrabackup, mydumper, native MSSQL backup) each cover
one engine. gorde is the layer that gives four engines one config, one CLI, one capability
model, one retention policy, and a restore path in every format it can write.

## Execution modes

gorde runs either **remote** (connects to the database over the network) or **local** (runs on
the database host itself). Some capabilities require local execution and the driver declares it:

| Capability | Requires local |
| --- | --- |
| Logical dump (pg_dump, mysqldump, sqlite backup) | no |
| MSSQL native `BACKUP DATABASE` | yes, or a share the SQL Server service account can write |
| Physical backup (pg_basebackup, xtrabackup/mariabackup) | yes |
| Cold/offline datadir copy | yes |
| SQLite | yes (it is a local file) |

`BACKUP DATABASE` runs inside the SQL Server process and writes to a device that process can
reach; there is no stdout to pipe. Local execution is what makes MSSQL work, and it means the
CLI must run on Windows Server, not only Linux. That is a hard platform requirement, not a
nice-to-have.

## Concepts

- **Source** - a database instance: engine, connection, credential references, and which
  databases within it are in scope.
- **Repository** - a restic repository URL plus a key reference. restic supplies the storage
  matrix: local, SFTP, S3-compatible (R2, B2, Wasabi, MinIO, Ceph), Azure, GCS, Swift, REST,
  and anything rclone reaches.
- **Job** - source + repository + policy (staging, retention, verification, beacon, hooks).
  A job is the unit `gorde run` takes and the unit a cron line names.
- **Snapshot** - one restic snapshot, tagged `gorde`, `job:<name>`, `engine:<engine>`, and
  carrying a gorde manifest.
- **Artifact** - one dump file inside a snapshot.

## The manifest, and having no state store

Every snapshot contains `.gorde/manifest.json`. A snapshot is **self-describing**: everything
needed to restore it lives inside it. gorde keeps no local database of record, no index, and no
sidecar state. Discovery is `restic snapshots --tag gorde --json` plus reading manifests. Lose
the machine that took the backup and you lose nothing.

Manifest contents:

- `schema_version`, `gorde_version`
- engine, engine **server** version, client tool and its version
- dump argv, credentials redacted
- artifact list: path, byte size, sha256, logical object it holds
- dump format (`pg_custom`, `pg_directory`, `mysql_logical`, `mssql_native_full`,
  `mssql_native_diff`, `mssql_native_log`, `sqlite_file`, ...)
- consistency method actually used (`repeatable_read_snapshot`, `single_transaction`,
  `lock_tables`, `server_side_snapshot`, `cold`) - so a restore knows what it is holding
- PITR coordinates where the engine gives them: pg LSN and timeline, MySQL binlog file/position
  and GTID set, MSSQL backup set LSNs and log chain identity
- start/end time, duration, exit status
- restore hints: required client version floor, whether globals/roles are in a sibling artifact

`schema_version` is checked on read and a newer manifest than the running gorde understands is a
hard refusal, not a best-effort parse.

## Engine drivers

One `SourceDriver` per engine, registered through a `gorde.sources` entry-point group so an
engine can be added out of tree. Each driver declares capabilities up front:

```
dump_formats, restore_formats
supports_online, supports_offline
supports_stream            # can it write to stdout
supports_incremental, supports_pitr
granularity                # instance | database | schema | table
requires_local_execution, requires_superuser
client_tools               # name -> version constraint
```

Capabilities are declared, not discovered at failure time, so `gorde plan` can say "this engine
cannot do PITR" before a job runs rather than after.

### PostgreSQL

`pg_dump -Fc` per database (`-Fd -j N` for parallel), plus `pg_dumpall --globals-only` for roles
and tablespaces - a dump without globals restores into a cluster with no matching roles and
fails on ownership. Restore via `pg_restore`.

- `pg_dump` takes one repeatable-read snapshot per database, so a per-database loop across a
  cluster is **not** cluster-consistent. Record that in the manifest rather than implying an
  atomic cluster image.
- Client version must be >= the server major version; an older `pg_dump` against a newer server
  produces output that may not restore. `gorde doctor` refuses the job.
- Physical `pg_basebackup` + WAL archiving for PITR is a later phase.

### MySQL / MariaDB

`mysqldump --single-transaction --source-data=2` (`--master-data=2` on older clients - the flag
renamed in 8.0.26, so the driver picks by detected client version). Restore via the `mysql`
client. `mydumper`/`myloader` for parallel dump where present.

- `--single-transaction` is InnoDB-only. A MyISAM table in scope silently breaks consistency, so
  the driver inspects storage engines and either escalates to `--lock-tables` or refuses.
- DDL concurrent with `--single-transaction` corrupts the dump; there is no client-side
  protection, so this is documented and surfaced in the manifest's consistency field.
- `xtrabackup`/`mariabackup` physical backup is local-only, later phase.

### Microsoft SQL Server

Native `BACKUP DATABASE ... TO DISK` issued as T-SQL over the connection, writing to a staging
path, which gorde then ingests into restic.

- **Always `WITH COPY_ONLY`.** A non-copy-only full backup resets the customer's differential
  base, and a non-copy-only log backup truncates their log chain. Taking a backup must not break
  somebody else's backup.
- `WITH CHECKSUM` so torn pages are caught at write time; `RESTORE VERIFYONLY ... WITH CHECKSUM`
  before the artifact is accepted.
- `WITH NO_COMPRESSION` - see the compression rule below.
- Restore via `RESTORE DATABASE ... WITH MOVE, NORECOVERY | RECOVERY, STOPAT` for log chains.

### SQLite

The Python stdlib `sqlite3.Connection.backup()` online backup API, or `VACUUM INTO`. This is the
only engine with **no external client dependency**. Restore places the file; `-wal` and `-shm`
siblings are handled explicitly rather than copied blindly.

## The compression rule

**Nothing is compressed before it reaches restic.** Piping gzip or zstd output into restic
destroys content-defined chunking, which costs nearly all dedup - the entire reason to use
restic. So:

- `pg_dump -Fc` compresses at zlib level 6 by default: gorde passes `-Z0`.
- MSSQL: `WITH NO_COMPRESSION`.
- mysqldump does not compress output; `--compress` is wire compression and is fine.
- User-supplied `extra_args` are screened and a compression flag is a hard error.

This is exposed as one knob, `compression: repository | source`, defaulting to `repository`.
`source` exists for the case where the engine's own format is a hard requirement, and it is
documented as costing dedup.

## Staging and streaming

`staging: auto | always | never`, default `always`.

- `always` - dump to a gorde-owned staging directory, hash it, run the engine-level structural
  check, then `restic backup <dir>`. Uniform, resumable, checksum known before upload, and the
  only path MSSQL can take. Costs free disk about the size of the largest database.
- `never` - `pg_dump`/`mysqldump` pipe straight into `restic backup --stdin`. Requires the
  driver's `supports_stream`; refused otherwise. No scratch disk, but no pre-ingest verification.
  The dump client's exit code and end-of-stream checks (mysqldump's `-- Dump completed` line)
  run before restic's stdin is closed; on failure restic is killed before EOF, so no snapshot
  is written and no delete permission is needed to clean up. Orphaned packs go at the next prune.
- `auto` - stream where the driver supports it and the job has no staging path configured.

Both paths are hardened and tested, because both are reachable in production.

`--stdin-filename` must be **stable across runs** for a given job and artifact, or restic's
parent-snapshot selection misses and dedup degrades. The driver derives it deterministically
from job and database name, never from a timestamp.

## Credentials

Secrets are referenced, never inlined: `env:VAR`, `file:/path`, `exec:command`, `keyring:service/user`.
An inline password in config is accepted with a loud warning, not silently.

**No credential ever reaches argv** - `ps` is world-readable. Per engine: `PGPASSFILE` or
`.pgpass` for Postgres, a generated 0600 `--defaults-extra-file` for MySQL (`MYSQL_PWD` is
deprecated and readable via `/proc`), `SQLCMDPASSWORD` for sqlcmd. Temporary credential files
live in a 0700 directory and are removed in a `finally`, including on signal.

## Verification

Three levels, and only the third is proof.

1. **Structural** - sha256 recorded at dump time; `restic check --read-data-subset` on a
   schedule to catch bit rot in the repository.
2. **Engine-level** - `pg_restore --list` parses the archive TOC, `RESTORE VERIFYONLY WITH
   CHECKSUM` for MSSQL, `PRAGMA integrity_check` for SQLite. **There is no equivalent for a
   MySQL logical dump** - a text dump can only be validated by executing it. That gap is real
   and is why level 3 exists.
3. **Restore test** - `gorde verify --restore` provisions a throwaway target (a container, or a
   configured scratch instance), performs a real restore, then compares object inventory and
   per-table row counts against the manifest. A backup nobody has restored is a hypothesis.

Retention never prunes a snapshot unless a more recent snapshot has passed at least level 2.

## Restore

`gorde restore <job> [--snapshot latest|<id>] [--at <timestamp>] [--database X] [--target ...]`

- Selection by snapshot id, by tag, `latest`, or `--at` for PITR once log shipping lands.
- Target may be the original instance, a different host, or a different database name; the
  driver reports which of those it can do.
- **Refusing to overwrite is the default.** Restoring onto an existing database requires
  `--force`, and `--force` logs what it is about to destroy before it does it.
- `--dry-run` prints the resolved plan: snapshot, artifacts, client commands, target.

## Beacon integration (oceanridge)

Verified against `packages/api/src/routes/beacon-ingest.ts`:

```
POST {api}/api/v1/beacon-ingest/{uuid}?status=N
X-Beacon-Timestamp: <unix seconds>
Signature: v1=<base64>
<body>                       # plain text, <= 64 KiB
```

The v1 signature covers, newline-separated:

```
v1
<unix seconds>
/api/v1/beacon-ingest/<uuid>
<status>
<body>
```

HMAC-SHA256 with the hex-decoded 32-byte secret, or ECDSA P-256 / SHA-256 for BYOK, base64 in
either case. The server rejects a timestamp more than 300s from its clock. Legacy beacons
(Metaphor-managed ECDSA, or anything pre-v1) instead send `Signature: <sig>` over the bare UUID
with no timestamp; gorde supports both, selected by config, defaulting to v1.

Status mapping - oceanridge treats 0 as incomplete, 1 as complete, >= 2 as failed, and the
integer is ours to use for severity:

| Status | Meaning |
| --- | --- |
| 0 | job started |
| 1 | job completed, verification passed |
| 2 | job failed |
| 3 | partial - some databases in the job succeeded, others did not |
| 4 | backup written but verification failed |

Payload carries duration, bytes, snapshot id, per-database outcome, and on failure an error
class and reason code. Truncated to fit 64 KiB.

**The beacon can never fail a backup.** 5s timeout, two retries, and a failed ping logs
`beacon ping failed` with a reason and is otherwise swallowed. A monitoring system that can take
down the thing it monitors is worse than no monitoring.

## Offline and cold backups

`mode: online | cold`. Cold requires local execution and a datadir path: stop the service, copy
the datadir into staging, start the service, verify it came back. `pre_hook` and `post_hook` are
fail-closed - if the post hook that restarts the database fails, that is an `error`-level event
and a non-zero exit, never a warning. Leaving a customer's database down is the worst outcome in
this document.

## Concurrency, locking, retention

- Per-job local lock file, so an overrunning job cannot be double-started by the next cron tick.
  Lock held returns a distinct exit code so cron mail is not noise.
- Concurrent snapshots into one restic repo are safe. `restic forget --prune` is exclusive, so
  retention is a **separate command** (`gorde prune`), never a tail step inside `run`.
- GFS retention maps to `restic forget --tag gorde,job:<name> --keep-daily/-weekly/-monthly/-yearly`.
  The plan is logged before it executes.
- Object-lock / immutability on the bucket is documented as the defence against an attacker with
  the repository key, since restic itself cannot protect against deletion by a valid key holder.

## Observability

Structured JSON logs on stderr: `level`, `message`, and payload under `data`, with job, source,
and run id bound once per run. A human renderer is used on a TTY; `--log-format json` for
machines. Every path that rejects, retries, falls back, or fails closed logs a `reason` code that
can be grouped on.

Exit codes: `0` ok, `1` config/usage, `2` source error, `3` repository error, `4` verification
failed, `5` partial success, `10` lock held, `11` preflight failed.

## CLI and SDK

The SDK is the product; the CLI is a thin typer layer with **no logic of its own**.

```
gorde doctor                 # client tools, versions, restic, connectivity, disk, permissions
gorde plan <job>             # resolved plan and declared capabilities, no side effects
gorde run <job>
gorde snapshots [--job X]
gorde restore <job> ...
gorde verify <job> [--restore]
gorde prune <job>
gorde beacon test <job>
```

```python
from gorde import Gorde
g = Gorde.from_file("gorde.yaml")
result = g.run_job("prod-pg")           # -> RunResult with manifest, snapshot id, timings
g.restore("prod-pg", snapshot="latest", target=...)
```

## Stack

Python 3.12+ (CI covers 3.12 to 3.15; the image ships 3.15), uv, typer, pydantic v2 (strict, `extra="forbid"`), pytest with testcontainers for
real Postgres/MySQL/MSSQL, ruff, mypy strict. Shipped as a pipx/uv-installable package and as a
container image with every database client and restic bundled for turnkey use.

`gorde doctor` locates each client on PATH, parses its version, and refuses a job whose client is
too old for its server. Clients are never vendored - mssql-tools licensing and per-arch builds
are not worth owning - but the container image exists for people who do not want to install them.
restic must be >= 0.14 for repository v2 compression.

## Phasing

| Phase | Content |
| --- | --- |
| P0 | Scaffolding, config model, secret references, structured logging, exit codes, locks, restic wrapper (init/backup/snapshots/restore/check/forget), manifest schema, `SourceDriver` ABC + registry, SDK surface, CLI skeleton, `gorde doctor` |
| P1 | SQLite and Postgres end to end: backup, restore, verify levels 1-2, staging and stream paths, compression rule, `gorde prune`. Integration tests against real engines |
| P2 | Beacon client: v1 HMAC and ECDSA, legacy scheme, status mapping, lifecycle pings, `gorde beacon test` |
| P3 | MySQL / MariaDB |
| P4 | MSSQL, including local-execution mode and Windows support |
| P5 | `gorde verify --restore`: throwaway-target provisioning and row-count comparison |
| P6 | PITR: Postgres WAL archiving and `--at`, MySQL binlog shipping, MSSQL log chain |
| P7 | Cold/offline mode and hooks, object-lock guidance, container image, docs, 1.0 |

Beacon lands at P2 rather than last because an unobservable backup system is not usable, and it
is a small piece of work.

## Known risks

- **Windows.** MSSQL local execution puts the CLI on Windows Server. Path handling, service
  control, and the test matrix all grow. Deferring it to P4 does not make it smaller.
- **Staging disk.** `staging: always` needs free space near the size of the largest database.
  `gorde doctor` checks it; a large estate may be forced onto the stream path or onto physical
  backups.
- **Logical dumps do not scale.** A multi-terabyte database wants `pg_basebackup` or
  `xtrabackup`, both local-only and both P6-or-later. v1 is honest about its ceiling.
- **restic parent selection.** Unstable `--stdin-filename` or a changed staging path silently
  costs dedup. Covered by a test that asserts a second run of unchanged data adds few blobs.
- **MySQL logical dumps cannot be verified without executing them.** Level 3 restore testing is
  the mitigation, and it arrives at P5.
- **`--single-transaction` versus concurrent DDL.** No client-side fix exists; recorded in the
  manifest and documented.
