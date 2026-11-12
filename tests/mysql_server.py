"""Start real MySQL or MariaDB servers in a temp dir for integration tests. No Docker needed."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

MYSQL_DIRS = [
    os.environ.get("GORDE_TEST_MYSQL_BIN", ""),
    "/opt/homebrew/opt/mysql/bin",
    "/usr/sbin",
    "/usr/bin",
]
MARIADB_DIRS = [
    os.environ.get("GORDE_TEST_MARIADB_BIN", ""),
    "/opt/homebrew/opt/mariadb@11.8/bin",
    "/opt/homebrew/opt/mariadb@11.4/bin",
    "/opt/homebrew/opt/mariadb/bin",
    "/usr/sbin",
]


def find_bin(variant: str) -> Path | None:
    """Directory holding the server binary (mysqld / mariadbd)."""
    dirs = MYSQL_DIRS if variant == "mysql" else MARIADB_DIRS
    server = "mysqld" if variant == "mysql" else "mariadbd"
    for d in dirs:
        if d and (Path(d) / server).exists():
            return Path(d)
    found = shutil.which(server)
    return Path(found).parent if found else None


def find_client_dir(variant: str, server_dir: Path) -> Path:
    """Directory holding the client tools; Debian keeps them in /usr/bin, the server in /usr/sbin."""
    dump = "mysqldump" if variant == "mysql" else "mariadb-dump"
    if (server_dir / dump).exists():
        return server_dir
    for d in (MYSQL_DIRS if variant == "mysql" else MARIADB_DIRS) + ["/usr/bin"]:
        if d and (Path(d) / dump).exists():
            return Path(d)
    found = shutil.which(dump)
    if found is None:
        raise RuntimeError(f"no {dump} client found")
    return Path(found).parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class MyServer:
    variant: str
    bin_dir: Path
    """Client tools directory (what gorde's `bin_dir` should point at)."""
    server_dir: Path
    root: Path
    port: int
    user: str
    password: str
    proc: subprocess.Popen[bytes]

    @property
    def host(self) -> str:
        return "127.0.0.1"

    def client(self, name: str) -> str:
        alt = {"mysql": "mariadb", "mysqldump": "mariadb-dump", "mysqladmin": "mariadb-admin"}
        if self.variant == "mariadb":
            return str(self.bin_dir / alt.get(name, name))
        return str(self.bin_dir / name)

    def cnf(self) -> Path:
        p = self.root / "test-client.cnf"
        if not p.exists():
            p.write_text(
                f"[client]\nhost=127.0.0.1\nport={self.port}\nuser={self.user}\npassword={self.password}\nprotocol=tcp\n",
                encoding="utf-8",
            )
        return p

    def sql(self, statements: str, database: str | None = None) -> str:
        argv = [self.client("mysql"), f"--defaults-extra-file={self.cnf()}", "-N", "-B"]
        if database:
            argv += ["-D", database]
        proc = subprocess.run(argv, input=statements, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"mysql failed: {proc.stderr}")
        return proc.stdout.strip()

    def stop(self) -> None:
        subprocess.run(
            [self.client("mysqladmin"), f"--defaults-extra-file={self.cnf()}", "shutdown"],
            capture_output=True,
            check=False,
        )
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


def start(
    variant: str, root: Path, *, user: str = "gorde", password: str = "gorde-pw", gtid: bool = True
) -> MyServer:
    server_dir = find_bin(variant)
    if server_dir is None:
        raise RuntimeError(f"no {variant} server binaries")
    bin_dir = find_client_dir(variant, server_dir)
    root.mkdir(parents=True, exist_ok=True)
    datadir = root / "data"
    init_sql = root / "init.sql"
    init_sql.write_text(
        f"CREATE USER '{user}'@'%' IDENTIFIED BY '{password}';\n"
        f"GRANT ALL PRIVILEGES ON *.* TO '{user}'@'%' WITH GRANT OPTION;\n"
        "FLUSH PRIVILEGES;\n",
        encoding="utf-8",
    )
    port = free_port()
    if variant == "mysql":
        subprocess.run(
            [
                str(server_dir / "mysqld"),
                "--no-defaults",
                "--initialize-insecure",
                f"--datadir={datadir}",
                f"--log-error={root / 'init.log'}",
            ],
            check=True,
            capture_output=True,
        )
        argv = [
            str(server_dir / "mysqld"),
            "--no-defaults",
            f"--datadir={datadir}",
            f"--port={port}",
            f"--socket={root / 'my.sock'}",
            "--bind-address=127.0.0.1",
            "--log-bin=binlog",
            "--server-id=1",
            *(["--gtid-mode=ON", "--enforce-gtid-consistency=ON"] if gtid else []),
            "--mysqlx=OFF",
            f"--log-error={root / 'err.log'}",
            f"--pid-file={root / 'pid'}",
            "--innodb-buffer-pool-size=64M",
            "--skip-name-resolve",
            f"--init-file={init_sql}",
            "--innodb-flush-log-at-trx-commit=0",
        ]
    else:
        basedir = server_dir.parent
        subprocess.run(
            [
                str(server_dir / "mariadb-install-db"),
                "--no-defaults",
                f"--datadir={datadir}",
                f"--basedir={basedir}",
                "--auth-root-authentication-method=normal",
                "--skip-test-db",
            ],
            check=True,
            capture_output=True,
        )
        argv = [
            str(server_dir / "mariadbd"),
            "--no-defaults",
            f"--basedir={basedir}",
            f"--datadir={datadir}",
            f"--port={port}",
            f"--socket={root / 'my.sock'}",
            "--bind-address=127.0.0.1",
            "--log-bin=binlog",
            "--server-id=1",
            f"--log-error={root / 'err.log'}",
            f"--pid-file={root / 'pid'}",
            "--skip-name-resolve",
            f"--init-file={init_sql}",
            "--innodb-flush-log-at-trx-commit=0",
        ]
    proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    server = MyServer(
        variant=variant,
        bin_dir=bin_dir,
        server_dir=server_dir,
        root=root,
        port=port,
        user=user,
        password=password,
        proc=proc,
    )
    deadline = time.time() + 90
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"{variant} exited early: {(root / 'err.log').read_text(encoding='utf-8')[-3000:]}"
            )
        try:
            server.sql("SELECT 1")
            return server
        except RuntimeError:
            time.sleep(0.3)
    server.stop()
    raise RuntimeError(
        f"{variant} did not become ready: {(root / 'err.log').read_text(encoding='utf-8')[-3000:]}"
    )


def seed(server: MyServer) -> None:
    server.sql(
        """
        CREATE DATABASE shop CHARACTER SET utf8mb4;
        CREATE DATABASE analytics;
        CREATE DATABASE legacy;
        """
    )
    server.sql(
        """
        CREATE TABLE products (id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(100) NOT NULL, price DECIMAL(10,2), blob_col VARBINARY(64)) ENGINE=InnoDB;
        CREATE TABLE orders (id INT AUTO_INCREMENT PRIMARY KEY, product_id INT NOT NULL, qty INT NOT NULL, note TEXT, INDEX (product_id)) ENGINE=InnoDB;
        INSERT INTO products (name, price, blob_col) SELECT CONCAT('product-', n), n * 1.5, UNHEX('DEADBEEF') FROM (SELECT 1 n UNION SELECT 2 UNION SELECT 3 UNION SELECT 4 UNION SELECT 5 UNION SELECT 6 UNION SELECT 7 UNION SELECT 8 UNION SELECT 9 UNION SELECT 10) t;
        INSERT INTO orders (product_id, qty, note) SELECT p.id, p.id * 2, REPEAT('x', 50) FROM products p, products q;
        CREATE VIEW big_orders AS SELECT * FROM orders WHERE qty > 5;
        CREATE PROCEDURE order_count() SELECT COUNT(*) FROM orders;
        CREATE FUNCTION double_it(x INT) RETURNS INT DETERMINISTIC RETURN x * 2;
        CREATE TRIGGER orders_note BEFORE INSERT ON orders FOR EACH ROW SET NEW.note = COALESCE(NEW.note, 'none');
        CREATE EVENT nightly_noop ON SCHEDULE EVERY 1 DAY DO DELETE FROM orders WHERE 1 = 0;
        """,
        database="shop",
    )
    server.sql(
        """
        CREATE TABLE events (id BIGINT AUTO_INCREMENT PRIMARY KEY, kind VARCHAR(20), payload JSON) ENGINE=InnoDB;
        INSERT INTO events (kind, payload) SELECT 'click', JSON_OBJECT('n', n) FROM (SELECT 1 n UNION SELECT 2 UNION SELECT 3) t;
        """,
        database="analytics",
    )
    server.sql(
        """
        CREATE TABLE old_stuff (id INT PRIMARY KEY, v TEXT) ENGINE=MyISAM;
        INSERT INTO old_stuff VALUES (1, 'a'), (2, 'b');
        CREATE TABLE new_stuff (id INT PRIMARY KEY) ENGINE=InnoDB;
        """,
        database="legacy",
    )
