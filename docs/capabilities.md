# Engine capability matrix

Generated from each driver's declared capabilities by `scripts/gen_docs.py`; a test fails
when this file and the code disagree. Declared, not discovered: `gorde plan` reports these
before a job runs. Source options can narrow them (a `wal` or `binlog` job cannot stream).

| Capability | mssql | mysql | postgres | sqlite |
| --- | --- | --- | --- | --- |
| Dump formats | `mssql_native_full`, `mssql_native_log` | `mysql_logical`, `mysql_binlog`, `mysql_datadir` | `pg_custom`, `pg_directory`, `pg_globals_sql`, `pg_basebackup`, `pg_wal`, `postgres_datadir` | `sqlite_file` |
| Online backup | yes | yes | yes | yes |
| Cold / offline | no | yes | yes | no |
| Stream (no staging) | no | yes | yes | no |
| Incremental / log shipping | yes | yes | yes | no |
| Point-in-time restore | yes | yes | yes | no |
| Granularity | database | database | database | database |
| Requires local execution | yes | no | no | yes |
| Requires superuser | no | no | no | no |
| Verification without restore | engine-level | sha256 | engine-level | engine-level |
| Client tools | `sqlcmd` >=1 | `mysqldump` >=5.7, `mysql` >=5.7 | `pg_dump` >=12, `pg_dumpall` >=12, `pg_restore` >=12, `psql` >=12 | none |

Verification levels: 1 = sha256 recorded at dump time; 2 = an engine-level structural check
(`pg_restore --list`, `RESTORE VERIFYONLY WITH CHECKSUM`, `PRAGMA integrity_check`, tar
listing for base backups). MySQL logical dumps have no level 2: SQL text can only be verified
by executing it, which is `gorde verify --restore` (level 3) for every engine.
