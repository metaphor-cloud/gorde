# Operations

## Schedules

| What | Command | Why it is separate |
| --- | --- | --- |
| Backup | `gorde run <job>` | one-shot, cron or systemd timer drives it |
| Retention | `gorde prune <job>` | `restic forget --prune` is exclusive; never a tail step of `run` |
| Proof | `gorde verify <job> --restore` | needs a throwaway target and time |
| Bit rot | `gorde check <job> --read-data-subset 5%` | reads a rotating sample of pack files |

`deploy/systemd/` and `deploy/cron.example` show one layout. Two `run`s of the same job never
overlap: the second exits `10` (lock held) without touching the repository.

## AWS: one throwaway EC2 instance per run

`deploy/aws/gorde-ephemeral.sh` (also at `/usr/local/share/gorde/gorde-ephemeral.sh` in the image)
runs one `gorde run|prune|check|init` on an instance that exists only for that run. Fargate is not
used: its task disk caps at 200 GiB and `staging: always` holds a whole job's dumps at once.

1. A schedule calls `ec2:RunInstances` on a launch template with
   `InstanceInitiatedShutdownBehavior: terminate`, instance-metadata tags enabled, and the tags
   `gorde:job` and `gorde:command` (`run` by default).
2. The script reads the config from an SSM parameter and the secrets named in `GORDE_SECRETS`
   from Secrets Manager into a 0600 env file, then runs `gorde --json plan <job>`.
3. It creates an encrypted gp3 volume of `estimated_bytes * 150% + 20 GiB`, or 50 GiB when there
   is nothing to size (prune, check, init, `staging: never`, no estimate), attaches it with
   delete-on-termination, and mounts it as the container's `TMPDIR` and restic cache.
4. It runs gorde with the `awslogs` driver into `<job>/<instance-id>/gorde`; its own JSON lines go
   to `<job>/<instance-id>/runner`.
5. Every exit path powers the instance off, which terminates it and deletes the volume. A hard
   stop fires after `GORDE_MAX_LIFETIME_MIN` (default 720).

The script's header lists every setting. Leave `staging_path` and `lock_dir` unset in the config
so they land on the volume. Locks are per instance, so two instances of one job do not exclude
each other; restic makes concurrent `run`s safe, and `prune` takes restic's exclusive lock.

A crash between creating and attaching the volume leaves it behind, tagged `gorde:ephemeral`.

User data only installs Docker, pulls the image and hands over:

```
#!/bin/bash
set -euo pipefail
trap 'shutdown -h now' ERR
export GORDE_IMAGE=... GORDE_CONFIG_PARAMETER=... GORDE_LOG_GROUP=... GORDE_SECRETS='...'
dnf install -y docker && systemctl start docker
docker run --rm --entrypoint cat "$GORDE_IMAGE" /usr/local/share/gorde/gorde-ephemeral.sh > /usr/local/sbin/gorde-ephemeral
exec bash /usr/local/sbin/gorde-ephemeral
```

An image in ECR needs `aws ecr get-login-password | docker login` before that `docker run`; the
script repeats the login itself.

## Repository hardening

restic encrypts everything and checks integrity, but it cannot protect against deletion by
someone holding a valid repository key and credentials with delete rights. That is the threat
model to design for: an attacker on the database host has both.

Production requirement, per storage target:

- **S3 and compatible**: give the backup host credentials without `s3:DeleteObject` and enable
  bucket versioning, or use a bucket with Object Lock in compliance mode. Run `gorde prune`
  from a separate, trusted host whose credentials may delete. restic's own lock files are
  written to `locks/`; an append-only policy must still allow `PutObject` there.
- **Backblaze B2**: an application key without `deleteFiles`. Prune from a key that has it.
- **rest-server**: `rest-server --append-only`. Prune through a second, non-append-only
  endpoint on a trusted network.
- **rclone**: `rclone serve restic --append-only`.
- **Local disk / SFTP**: an append-only filesystem is not available; treat the target as a
  staging tier and replicate to one of the above.

`gorde prune` is the only command that deletes. Everything else only adds.

## Repository key

The repository password (`repositories.<name>.password`) is the one secret that makes the
backups usable. Without it the bucket is noise.

- Store it in a secret manager and reference it (`exec:`, `keyring:`, `file:` with mode 0600).
- Keep a second copy outside the environment that is being backed up, e.g. a printed copy in a
  safe, or a password manager vault that does not live on the same cloud account.
- Rotate with `restic key add` / `restic key remove` (a repository has several keys; gorde only
  needs one of them). Update the reference, run `gorde doctor`, then remove the old key.
- Rehearse `docs/disaster-recovery.md` after every rotation. The runbook is the test.

## Bit rot

`gorde check <job>` runs `restic check`; `--read-data-subset 5%` reads a rotating 5% sample of
the data so the whole repository is read over ~20 runs. Weekly is a reasonable schedule. A
failed check is a repository error (exit 3); treat it as an incident.

## Staging

`staging: always` (the default) dumps to `staging_path/<job>`, hashes and checks the file, then
ingests it; it needs free disk near the size of the largest database. `staging: never` streams
`pg_dump`/`mysqldump` straight into restic where the engine supports it, with no pre-ingest
engine check. `gorde doctor` reports free space.

SQL Server is special: `BACKUP DATABASE` runs inside the server and writes to a path the server
can reach, so the staging directory must be visible to both gorde and the SQL Server service
account. `server_staging_path` names the server's view of it, `staging_mode` (default `0770`)
opens the per-job directory to the service account, and `gorde doctor` proves the mapping by
creating a directory server-side and checking it appears on gorde's side.

### Windows (SQL Server local execution)

- Run gorde as a service account that can read the staging directory, or as the SQL Server
  service account itself. The SQL Server service account must be able to create files there.
- Put the staging directory on a local volume (`D:\gorde\staging`), never a network drive
  letter (drive letters are per session; use a UNC path if it must be remote).
- Register the schedule as a Scheduled Task running whether the user is logged on or not, with
  `--log-format json`; redirect stderr to a file the log shipper reads.
- Use `integrated_auth: true` or `SQLCMDPASSWORD` through a `file:` or `keyring:` reference.

## Point-in-time recovery

- PostgreSQL: a `backup_type: basebackup` job (the base) and a `backup_type: wal` job that
  ships what `archive_command = 'cp %p /var/lib/gorde/wal/%f'` spooled since the last run. Both
  sources set the same `chain_group`. `gorde restore <base-job> --at <time>` lays out a data
  directory with `recovery.signal` and a `recovery_target_time`.
- MySQL / MariaDB: the logical job is the base; a `backup_type: binlog` job ships rotated binary
  logs. Restore replays `mysqlbinlog --stop-datetime` per database from each dump's own
  coordinates. The target must accept anonymous transactions (`gtid_mode` OFF or ON_PERMISSIVE).
- SQL Server: a `backup_type: full` job and a `backup_type: log` job, both COPY_ONLY. Restore is
  full `WITH NORECOVERY`, each log `WITH NORECOVERY, STOPAT`, then `WITH RECOVERY`. A copy-only log
  chain is only gap-free if nobody else takes log backups of that database.

`gorde verify <log-job>` reports chain gaps by segment name; `restore --at` refuses an incomplete
chain or a target beyond the last shipped segment rather than restoring to the nearest point.
`gorde prune` never removes a base while retained segments depend on it, and never removes
segments newer than the oldest retained base.

## Cold backups and hooks

`mode: cold` stops the service, copies the data directory into staging, starts the service, and
checks it came back. `pre_hook` and `post_hook` are shell commands; the post hook runs on every
exit path including failure and SIGTERM. A failed post hook is an `error` and a non-zero exit
even when the backup itself succeeded: a database left down is the worst outcome gorde can
produce. Cold mode refuses to copy while the service still answers.
