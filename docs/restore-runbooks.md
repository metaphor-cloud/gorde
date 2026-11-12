# Restore runbooks

Every restore starts the same way: find the snapshot, dry-run, then restore. Nothing is
overwritten without `--force`, and `--force` logs what it destroys before it does.

```
gorde snapshots --job <job> --manifest
gorde restore <job> --snapshot <id|latest> --dry-run
```

## PostgreSQL

Logical snapshots (`pg_custom`, `pg_directory`):

```
gorde restore nightly                                  # same instance, all databases
gorde restore nightly --target-host db2 --target-port 5432 --target-user postgres
gorde restore nightly --database app --target-database app_copy
gorde restore nightly --database app --force           # drop and replace
```

The `globals` artifact (roles, tablespaces) is applied first with errors tolerated, because
roles usually already exist on the target. Each database is created from `template0` and loaded
with `pg_restore --exit-on-error`: a restore that reports errors is a failed restore.

Point in time (`basebackup` + `wal` jobs sharing a `chain_group`):

```
gorde restore pg-base --at 2026-09-04T02:30:00Z --target-path /var/lib/postgresql/17/restored \
    --target-option port=5433 --target-option start=true
```

Without `start=true` gorde lays out the data directory (`recovery.signal`, `restore_command`,
`recovery_target_time`, `archive_mode=off`) and prints the `pg_ctl` command. `--at latest`
replays every shipped segment.

## MySQL / MariaDB

```
gorde restore nightly --target-host db2 --target-user root
gorde restore nightly --database shop --target-database shop_copy
gorde restore nightly --at 2026-09-04T02:30:00Z --target-host db2 --target-user root
```

The database is created with its original charset and collation, then the dump is loaded with
the `mysql` client. Point-in-time replay uses `mysqlbinlog --database=<db> --start-position
--stop-datetime` per database from that database's own dump coordinates, with `--skip-gtids`; the
target must accept anonymous transactions (`gtid_mode` OFF or ON_PERMISSIVE). Binlog
timestamps have one-second resolution: every transaction committed within the target second is
included.

## SQL Server

```
gorde restore ms-full --target-host sql2,1433 --target-user sa
gorde restore ms-full --database shop --target-database shop_copy
gorde restore ms-full --at 2026-09-04T02:30:00Z --target-host sql2 --target-user sa
```

The `.bak`/`.trn` files are fetched into gorde's staging directory, which the target server must
be able to read; pass `--target-option server_staging_path=<the server's view>` when it differs.
Files are moved to the instance's default data and log paths (`--target-option data_path=...`,
`log_path=...` to override). Point in time restores the full backup `WITH NORECOVERY`, each log
`WITH NORECOVERY, STOPAT`, then `WITH RECOVERY`; `STOPAT` is passed in UTC and interpreted in the
server's time zone.

## SQLite

```
gorde restore app --target-path /srv/app/data/app.sqlite
```

The restored file is integrity-checked before it is moved into place; stale `-wal`/`-shm`
siblings next to the target are removed so an old write-ahead log cannot be replayed into the
restored database.

## Cold (data directory) snapshots

```
gorde restore pg-cold --target-path /var/lib/postgresql/17/main --force
```

The tree is placed at `--target-path`; start the service afterwards. The manifest records the
engine's server version: start it with the same major.
