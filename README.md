# gorde

Headless CLI and Python SDK that backs up PostgreSQL, MySQL/MariaDB, SQL Server and SQLite
into a restic repository using each engine's own client. No service, no state store: every
snapshot carries a manifest that describes how to restore it.

- `docs/getting-started.md`: install, a first job, the three schedules
- `docs/config.md`: configuration reference (generated from the models)
- `docs/capabilities.md`: per-engine capability matrix (generated from the drivers)
- `docs/operations.md`: schedules, repository hardening, key handling, staging, Windows, PITR, cold mode
- `docs/restore-runbooks.md`: per-engine restore procedures
- `docs/disaster-recovery.md`: restore from nothing but the bucket and the key (executed by the test suite)
- `docs/DESIGN.md`: the design and its reasoning
- `deploy/`: systemd units, cron lines, and the AWS one-instance-per-run script; `Dockerfile`: image with every client and restic

```
pipx install gorde                      # or: docker pull ghcr.io/metaphor-cloud/gorde
gorde doctor && gorde init nightly && gorde run nightly
```

Needs Python 3.12 or newer; CI tests 3.12 to 3.15 and the image runs 3.15.

## Verification

`gorde verify <job>` checks sha256 (level 1) and, where the engine has one, an engine-level
structural check (level 2). Neither proves the backup restores. `gorde verify <job> --restore`
(level 3) restores the snapshot into a throwaway target (a container matching the backup's
server version, or a configured scratch instance), compares object inventory and per-table row
counts against the manifest, tears the target down, and records the verdict in the repository.
`gorde prune` never removes a snapshot unless a newer one passed the configured level.

Run `verify --restore` on its own schedule, separately from `run`: it needs a target and time a
nightly backup window does not have. MySQL logical dumps have no level-2 check; level 3 is the
only verification that catches a truncated dump.
