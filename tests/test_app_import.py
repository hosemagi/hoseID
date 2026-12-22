"""Importing app.py must not touch the real databases.

app.py's paths are hardcoded module constants, and every review-API test
starts with `import app`. Until 2026-12-22 that import ran init_db(), which
opened ~/trailcam/tags/tags.db and created or altered its tables: a schema
change under test was applied to production during test collection, before
any fixture had pointed DB_PATH at a temp file. init_db() now runs when the
service starts (the FastAPI lifespan).
"""
import asyncio
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
pytest.importorskip("fastapi")

_PROBE = r'''
import pathlib, sqlite3, sys
sys.path.insert(0, "src")
calls = []
real_connect, real_mkdir = sqlite3.connect, pathlib.Path.mkdir
def connect(*a, **k):
    calls.append(("sqlite3.connect", str(a[0]) if a else ""))
    return real_connect(*a, **k)
def mkdir(self, *a, **k):
    calls.append(("mkdir", str(self)))
    return real_mkdir(self, *a, **k)
sqlite3.connect = connect
pathlib.Path.mkdir = mkdir
from hoseid import fsio
for name in ("connect_rw", "connect_ro"):
    def wrap(*a, _n=name, _f=getattr(fsio, name), **k):
        calls.append((_n, str(a[0]) if a else ""))
        return _f(*a, **k)
    setattr(fsio, name, wrap)
import app
print(repr(calls))
'''


def test_importing_app_opens_no_database_and_creates_no_directory():
    out = subprocess.run([sys.executable, "-c", _PROBE], cwd=ROOT,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().splitlines()[-1] == "[]", out.stdout


def test_service_startup_creates_the_schema(tmp_path, monkeypatch):
    """What import used to do still happens before the first request: the
    lifespan runs init_db() against DB_PATH."""
    import app
    tags = tmp_path / "tags" / "tags.db"
    monkeypatch.setattr(app, "DB_PATH", tags)
    assert not tags.exists()

    async def start_and_stop():
        async with app.app.router.lifespan_context(app.app):
            assert tags.is_file()

    asyncio.run(start_and_stop())
    conn = sqlite3.connect(tags)
    tables = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
    conn.close()
    assert {"reviews", "zone_log"} <= tables
