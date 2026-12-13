"""Verify migrations and run the full suite on a disposable PostgreSQL 16 server."""
from importlib.metadata import version
import os
from pathlib import Path
import platform
import subprocess
import sys
from tempfile import TemporaryDirectory

from sqlalchemy import create_engine, inspect
from proof_database import isolated_url


def main():
    pg = Path(os.environ["PG_BIN"]).resolve(strict=True)
    project = Path(__file__).resolve().parent
    for key in tuple(os.environ):
        if key.startswith(("PG", "PYTEST_", "PODCAST_", "ALEMBIC_")):
            del os.environ[key]
    os.environ.pop("PYTHONPATH", None)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"

    def command(program, *args, **opts):
        return subprocess.run([str(pg / program), *map(str, args)], check=True, timeout=45, **opts)

    pg_version = command("postgres", "--version", capture_output=True, text=True).stdout.strip()
    if "(PostgreSQL) 16." not in pg_version:
        raise ValueError("PG_BIN must point to PostgreSQL 16 binaries")
    print(pg_version, "Python", platform.python_version(), platform.system(), platform.machine(), flush=True)
    packages = ("fastapi", "SQLAlchemy", "alembic", "psycopg", "pydantic", "httpx", "pytest", "uvicorn")
    print(", ".join(f"{p} {version(p)}" for p in packages), flush=True)

    def run(*args):
        subprocess.run([sys.executable, "-m", *args], cwd=project, check=True, timeout=180)

    with TemporaryDirectory(prefix="pod2563-", dir="/tmp") as directory:
        data = Path(directory, "pg")
        command("initdb", "-D", data, "-U", "pod_proof", "--auth-local=trust", "--auth-host=reject",
                "-E", "UTF8", "--no-locale", "--no-sync", stdout=subprocess.DEVNULL)
        command("pg_ctl", "-D", data, "-l", Path(directory, "pg.log"), "-w", "-s", "-o",
                f"-p 5432 -c listen_addresses='' -c unix_socket_directories={directory} -c unix_socket_permissions=0700",
                "start")
        try:
            os.environ["PODCAST_PROOF_SOCKET"] = directory
            url = isolated_url()
            os.environ["PODCAST_FLOW_DATABASE_URL"] = url.render_as_string()
            command("psql", "-h", directory, "-p", "5432", "-U", "pod_proof", "-d", "postgres",
                    "-X", "-q", "-v", "ON_ERROR_STOP=1", "-f", project / "tests" / "host.sql")
            engine = create_engine(url, hide_parameters=True)
            try:
                def verify(applied):
                    schema = inspect(engine)
                    if not schema.has_table("podcast_episodes") or schema.has_table("episode_transitions") != applied:
                        raise RuntimeError("Unexpected table state after migration")
                    indexes = {i["name"] for i in schema.get_indexes("podcast_episodes")}
                    if ("ix_podcast_episode_schedule" in indexes) != applied:
                        raise RuntimeError("Unexpected schedule index state")
                    if applied:
                        log_indexes = {i["name"] for i in schema.get_indexes("episode_transitions")}
                        if "ix_episode_transition_history" not in log_indexes:
                            raise RuntimeError("Missing history index")
                for action, target in (("upgrade", "head"), ("downgrade", "base"), ("upgrade", "head")):
                    run("alembic", action, target)
                    verify(action == "upgrade")
                print("Migration upgrade, downgrade, and second upgrade passed.", flush=True)
            finally:
                engine.dispose()
            run("pytest", "-v", "-s", "-p", "no:cacheprovider", "tests", *sys.argv[1:])
        finally:
            command("pg_ctl", "-D", data, "-m", "fast", "-w", "-s", "stop")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
