"""One disposable, authenticated, loopback-only Postgres per invocation."""

from contextlib import contextmanager
from functools import partial
from importlib.metadata import distribution
import os
from pathlib import Path
import secrets
import socket
import subprocess
from tempfile import TemporaryDirectory

import psycopg


@contextmanager
def database():
    if any(key.startswith("PG") for key in os.environ):
        raise RuntimeError("Run in a shell without PG* connection settings")
    binary = Path(distribution("pgserver").locate_file("pgserver/pginstall/bin"))
    with TemporaryDirectory(prefix="claims-") as tmp:
        work = Path(tmp).resolve()
        data = work / "data"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        password = secrets.token_hex(32)
        initial = work / "initial"
        with os.fdopen(
            os.open(initial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as f:
            f.write(password + "\n")

        def run(program, *args):
            subprocess.run(
                [binary / program, "-D", data, *args],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

        try:
            run(
                "initdb",
                "--no-locale",
                "-E",
                "UTF8",
                "-U",
                "demo",
                "--auth=scram-sha-256",
                f"--pwfile={initial}",
            )
        finally:
            initial.unlink()
        connect = partial(
            psycopg.connect,
            dbname="postgres",
            user="demo",
            password=password,
            host="127.0.0.1",
            hostaddr="127.0.0.1",
            port=port,
            connect_timeout=5,
            options="-c statement_timeout=15000 -c lock_timeout=10000",
        )
        try:
            options = f"-h 127.0.0.1 -p {port} -c jit=off -c shared_buffers=16MB"
            if os.name != "nt":
                options += " -c unix_socket_directories=''"
            run(
                "pg_ctl",
                "-w",
                "-t",
                "25",
                "-l",
                work / "postgres.log",
                "-o",
                options,
                "start",
            )
            with connect() as db:
                path, address = db.execute(
                    "SELECT current_setting('data_directory'), host(inet_server_addr())"
                ).fetchone()
                if Path(path).resolve() != data or address != "127.0.0.1":
                    raise RuntimeError("Unexpected database instance")
            yield connect
        finally:
            if (data / "postmaster.pid").exists():
                run("pg_ctl", "-w", "-t", "25", "-m", "fast", "stop")
