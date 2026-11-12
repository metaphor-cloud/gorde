# Configuration reference

Generated from the pydantic models by `scripts/gen_docs.py`. Every mapping is strict: an
unknown key is a config error naming the key, because a typo in a backup config silently
disables something.

Secret references: `env:VAR`, `file:/path`, `exec:command`, `keyring:service/user`. A bare
value is accepted as an inline secret and logged as a warning.

## Top level

`sources.<name>` entries are validated by the engine named in their `engine` key; see the per-engine sections.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `sources` | `dict[str, SourceConfig]` | `{}` |  |
| `repositories` | `dict[str, RepositoryConfig]` | `{}` |  |
| `jobs` | `dict[str, JobConfig]` | `{}` |  |
| `lock_dir` | `Path` | `$TMPDIR/gorde/locks` |  |
| `staging_path` | `Path` | `$TMPDIR/gorde/staging` |  |

## Repository (`repositories.<name>`)

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `url` | `str` | required |  |
| `password` | `SecretRef` | required |  |
| `env` | `dict[str, SecretRef]` | `{}` | Backend credentials for restic, e.g. AWS_ACCESS_KEY_ID. |
| `restic_binary` | `str` | `restic` |  |
| `cache_dir` | `Path | None` | none |  |
| `options` | `list[str]` | `[]` | Extra `-o key=value` restic options. |

## Job (`jobs.<name>`)

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `source` | `str` | required |  |
| `repository` | `str` | required |  |
| `staging` | `Literal['auto', 'always', 'never']` | `always` |  |
| `staging_path` | `Path | None` | none |  |
| `compression` | `Literal['repository', 'source']` | `repository` |  |
| `retention` | `RetentionConfig` | see below |  |
| `verify` | `VerifyConfig` | see below |  |
| `tags` | `list[str]` | `[]` |  |
| `parallel` | `int` | 1 | Parallel dump jobs where the engine supports it (`pg_dump -Fd -j N`). |
| `beacon` | `BeaconConfig | None` | none |  |
| `mode` | `Literal['online', 'cold']` | `online` | `cold`: pre_hook stops the service, the data directory is copied, post_hook starts it. |
| `pre_hook` | `str | None` | none | Shell command run before the backup. Failure aborts the run; post_hook still runs. |
| `post_hook` | `str | None` | none | Shell command run after the backup on every exit path. Failure is an error and a non-zero exit even when the backup succeeded. |
| `hook_timeout_seconds` | `float` | 600.0 |  |

## Retention (`jobs.<name>.retention`)

Maps to `restic forget --keep-*`. Empty retention makes `prune` refuse.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `keep_last` | `int | None` | none |  |
| `keep_hourly` | `int | None` | none |  |
| `keep_daily` | `int | None` | none |  |
| `keep_weekly` | `int | None` | none |  |
| `keep_monthly` | `int | None` | none |  |
| `keep_yearly` | `int | None` | none |  |
| `keep_within` | `str | None` | none |  |

## Verification (`jobs.<name>.verify`)

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `level` | `int` | 2 | Highest verification level attempted during `run`. 0 none, 1 sha256, 2 engine-level. |
| `require_level_for_prune` | `int` | 2 | `prune` refuses unless a snapshot newer than the prune candidates passed this level. |
| `restore` | `RestoreVerifyConfig` | see below | How `verify --restore` provisions its throwaway target. |

## Restore verification (`jobs.<name>.verify.restore`)

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `provisioner` | `Literal['container', 'instance']` | `container` |  |
| `runtime` | `Literal['auto', 'docker', 'container']` | `auto` |  |
| `image` | `str | None` | none | Container image; defaults to the engine's image used by the test suite. |
| `extra_args` | `list[str]` | `[]` | Extra arguments to the container run command. |
| `ready_timeout_seconds` | `float` | 240.0 |  |
| `instance` | `ScratchInstanceConfig | None` | none |  |
| `row_count_tolerance` | `int` | 0 | Absolute per-table difference tolerated; engines whose counts come from a separate session (MySQL) may need a small tolerance under concurrent writes. |

## Scratch instance (`jobs.<name>.verify.restore.instance`)

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `host` | `str` | required |  |
| `port` | `int | None` | none |  |
| `user` | `str | None` | none |  |
| `password` | `SecretRef | None` | none |  |
| `options` | `dict[str, Any]` | `{}` | Engine-specific target options, e.g. mssql `server_staging_path`. |

## Beacon (`jobs.<name>.beacon`)

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `api_url` | `str` | required |  |
| `uuid` | `str` | required |  |
| `secret` | `SecretRef` | required | hmac: the 64-char hex secret. ecdsa: the P-256 private key as PEM or JWK JSON. |
| `scheme` | `Literal['v1', 'legacy']` | `v1` |  |
| `key` | `Literal['hmac', 'ecdsa']` | `hmac` |  |
| `timeout_seconds` | `float` | 5.0 |  |
| `retries` | `int` | 2 |  |
| `enabled` | `bool` | True |  |

## Source, common keys

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `engine` | `str` | required |  |
| `databases` | `list[str] | Literal['all']` | `all` |  |
| `exclude_databases` | `list[str]` | `[]` |  |
| `extra_args` | `list[str]` | `[]` | Extra arguments for the dump client. Screened: a compression flag is a hard error. |
| `chain_group` | `str | None` | none | Sources that describe the same server (a base-backup source and a log-shipping source) share a chain group, so `restore --at`, `verify` and `prune` see one recovery chain. |

## Source: `mssql`

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `engine` | `str` | `mssql` |  |
| `host` | `str` | `localhost` |  |
| `port` | `int | None` | 1433 |  |
| `user` | `str | None` | none |  |
| `password` | `SecretRef | None` | none |  |
| `integrated_auth` | `bool` | False |  |
| `trust_server_certificate` | `bool` | False |  |
| `encrypt` | `str | None` | none |  |
| `login_timeout` | `int` | 30 |  |
| `backup_type` | `Literal['full', 'log']` | `full` | `differential` is deliberately absent: it cannot be COPY_ONLY, and its base would be a backup gorde does not hold. |
| `server_staging_path` | `str | None` | none | The staging root as SQL Server sees it. Defaults to gorde's own path (local execution). |
| `staging_mode` | `str` | `0770` | Mode of the per-job staging directory, so the service account can write into it. |
| `staging_acl_grant` | `str | None` | none | Windows: account granted full control on the per-job staging directory via icacls, e.g. `NT SERVICE\MSSQLSERVER`. The POSIX equivalent is `staging_mode`. |
| `bin_dir` | `Path | None` | none |  |

## Source: `mysql`

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `engine` | `str` | `mysql` |  |
| `host` | `str` | `localhost` |  |
| `port` | `int` | 3306 |  |
| `user` | `str | None` | none |  |
| `password` | `SecretRef | None` | none |  |
| `connect_timeout` | `int` | 10 |  |
| `ssl_mode` | `str | None` | none |  |
| `non_transactional` | `Literal['refuse', 'lock_tables']` | `refuse` | What to do when a table in scope uses MyISAM/Aria/MEMORY/...: `--single-transaction` cannot make those consistent. `lock_tables` blocks writes for the duration of the dump. |
| `binlog_coordinates` | `Literal['auto', 'off']` | `auto` | Record binlog file/position via --source-data=2 when the binary log is enabled. |
| `row_counts` | `Literal['exact', 'none']` | `exact` |  |
| `backup_type` | `Literal['logical', 'binlog']` | `logical` | `binlog`: ship the rotated binary logs not yet in the repository (point-in-time chain). |
| `flush_logs` | `bool` | True | `FLUSH BINARY LOGS` before a binlog run so the current log rotates and can be shipped. |
| `datadir` | `Path | None` | none | The server's data directory on this host, for `mode: cold`. |
| `bin_dir` | `Path | None` | none |  |

## Source: `postgres`

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `engine` | `str` | `postgres` |  |
| `host` | `str` | `localhost` |  |
| `port` | `int` | 5432 |  |
| `user` | `str | None` | none |  |
| `password` | `SecretRef | None` | none |  |
| `maintenance_database` | `str` | `postgres` |  |
| `sslmode` | `str | None` | none |  |
| `connect_timeout` | `int` | 10 |  |
| `format` | `Literal['custom', 'directory']` | `custom` | `directory` enables `-j N` parallel dumps (job.parallel) but cannot stream. |
| `backup_type` | `Literal['logical', 'basebackup', 'wal']` | `logical` | `logical`: pg_dump per database. `basebackup`: pg_basebackup of the whole cluster, the base for point-in-time recovery. `wal`: ship the WAL segments archive_command left in `wal_spool` since the last run. |
| `wal_spool` | `Path | None` | none | Directory archive_command copies segments into, e.g. `cp %p /var/lib/gorde/wal/%f`. |
| `wal_spool_delete` | `bool` | True | Remove segments from the spool once their snapshot exists. |
| `datadir` | `Path | None` | none | The cluster's data directory on this host, for `mode: cold`. |
| `globals` | `bool` | True | Dump roles and tablespaces with `pg_dumpall --globals-only` as a sibling artifact. |
| `row_counts` | `Literal['exact', 'none']` | `exact` | Record exact per-table row counts, consistent with the dump snapshot. |
| `bin_dir` | `Path | None` | none | Directory holding pg_dump/pg_restore/psql/pg_dumpall; defaults to PATH. |

## Source: `sqlite`

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `engine` | `str` | `sqlite` |  |
| `path` | `Path` | required | The database file. `-wal` / `-shm` siblings are never copied; the backup API folds them in. |
| `name` | `str | None` | none | Logical name used for the artifact; defaults to the file stem. |
