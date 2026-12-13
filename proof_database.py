"""Connection for the disposable verification cluster only. Never use a host DSN."""
from os import environ, getuid
from pathlib import Path
import re

from sqlalchemy import URL


def isolated_url():
    root = environ.get("PODCAST_PROOF_SOCKET", "")
    if not re.fullmatch(r"/tmp/pod2563-[a-z0-9_]+", root):
        raise RuntimeError("Run database tests via python run_proof.py")
    directory = Path(root)
    stat = directory.stat()
    if (directory.is_symlink() or stat.st_uid != getuid() or stat.st_mode & 0o077
            or not (directory / "pg" / "postmaster.pid").is_file()
            or not (directory / ".s.PGSQL.5432").is_socket()):
        raise RuntimeError("Missing private PostgreSQL verification cluster")
    return URL.create("postgresql+psycopg", username="pod_proof", database="postgres",
                      query={"host": root, "port": "5432"})
