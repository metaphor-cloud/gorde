# gorde with every supported client and restic. Published by .github/workflows/release.yml:
#   docker buildx build --platform linux/amd64,linux/arm64 -t ghcr.io/metaphor-cloud/gorde:latest .
# The official Python image, not Debian's python3: bookworm's is 3.11 and gorde needs 3.12+.
# Stays on bookworm so the bundled clients (MariaDB 10.11, pgdg) are unchanged.
FROM python:3.15-slim-bookworm AS base
ARG TARGETARCH
ARG RESTIC_VERSION=0.17.3
ARG SQLCMD_VERSION=1.8.2
ARG MYSQL_VERSION=8.4.13
ENV DEBIAN_FRONTEND=noninteractive PIP_NO_CACHE_DIR=1
# Every PostgreSQL major still supported upstream: a pg_dump archive restores only with a pg_restore
# at least as new, and a newer pg_restore sends settings an older server rejects. On PATH is 17;
# a source on an older server sets bin_dir: /usr/lib/postgresql/<major>/bin.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl gnupg bzip2 xz-utils lsb-release \
    && install -d /usr/share/postgresql-common/pgdg \
    && curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
    && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt bookworm-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update && apt-get install -y --no-install-recommends \
      postgresql-client-13 postgresql-client-14 postgresql-client-15 postgresql-client-16 postgresql-client-17 \
      mariadb-client \
    && rm -rf /var/lib/apt/lists/*
# restic: the release binary, not Debian's 0.14
RUN curl -fsSL "https://github.com/restic/restic/releases/download/v${RESTIC_VERSION}/restic_${RESTIC_VERSION}_linux_${TARGETARCH}.bz2" \
      | bunzip2 > /usr/local/bin/restic && chmod 0755 /usr/local/bin/restic
# Oracle MySQL client for MySQL 8 servers (Aurora MySQL 3 included): mariadb-dump against MySQL 8
# is a variant mismatch, and mysqldump 8.0.32 takes FLUSH TABLES WITH READ LOCK under
# --single-transaction (bug #109685). The APT repo has no arm64 build, so use the generic tarball;
# cdn.mysql.com only carries the newest patch release, older ones move to the archive.
RUN set -eu; arch="$(case "$TARGETARCH" in amd64) echo x86_64;; arm64) echo aarch64;; esac)"; \
    name="mysql-${MYSQL_VERSION}-linux-glibc2.28-${arch}"; \
    curl -fsSL "https://cdn.mysql.com/Downloads/MySQL-${MYSQL_VERSION%.*}/${name}.tar.xz" -o /tmp/mysql.tar.xz \
      || curl -fsSL "https://downloads.mysql.com/archives/get/p/23/file/${name}.tar.xz" -o /tmp/mysql.tar.xz; \
    install -d /opt/mysql; \
    tar -xJf /tmp/mysql.tar.xz -C /opt/mysql --strip-components=1 \
      "${name}/bin/mysql" "${name}/bin/mysqldump" "${name}/bin/mysqlbinlog" "${name}/lib/private"; \
    rm /tmp/mysql.tar.xz; \
    for b in mysql mysqldump mysqlbinlog; do ln -s "/opt/mysql/bin/$b" "/usr/local/bin/$b"; done; \
    mysqldump --version
# go-sqlcmd is multi-arch; mssql-tools18 is amd64 only
RUN curl -fsSL "https://github.com/microsoft/go-sqlcmd/releases/download/v${SQLCMD_VERSION}/sqlcmd-linux-${TARGETARCH}.tar.bz2" \
      | tar -xj -C /usr/local/bin sqlcmd && chmod 0755 /usr/local/bin/sqlcmd

FROM base
COPY . /src
RUN python -m venv /opt/gorde && /opt/gorde/bin/pip install --no-cache-dir /src && rm -rf /src
# The EC2 runner is shipped in the image so its version matches gorde's (docs/operations.md).
COPY --chmod=0755 deploy/aws/gorde-ephemeral.sh /usr/local/share/gorde/gorde-ephemeral.sh
ENV PATH=/opt/gorde/bin:$PATH
RUN useradd --system --create-home --uid 10500 gorde && install -d -o gorde -g gorde -m 0700 /var/lib/gorde
USER gorde
WORKDIR /var/lib/gorde
ENTRYPOINT ["gorde"]
CMD ["--help"]
