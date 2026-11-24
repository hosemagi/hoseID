"""scripts/weather_backfill.py: skip the network when nothing needs weather,
and turn an open-meteo failure into one ERROR line.

The script's DB path and fetch() are module-level, so the test builds a tmp
wildlife.db, points DB at it, and monkeypatches fetch(). importlib loads the
script (scripts/ is not a package).
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
from hoseid.schema import (
    SIGHTINGS_COLUMNS,
    ensure_columns,
)


def _load(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SITE_TZ", "America/Los_Angeles")
    tz = ZoneInfo("America/Los_Angeles")
    wb = _load("weather_backfill")
    wb.SITE_TZ = tz                       # so main() uses the fixed zone
    wl_db = tmp_path / "wildlife.db"
    con = sqlite3.connect(wl_db)
    con.executescript((ROOT / "migrations/wildlife/001_wildlife.sql").read_text())
    ensure_columns(con, "sightings", {"weather": SIGHTINGS_COLUMNS["weather"]})
    con.commit()
    con.close()
    monkeypatch.setattr(wb, "DB", wl_db)
    monkeypatch.setattr(sys, "argv", ["weather_backfill.py"])  # main() reads argv
    return wb, tz, tmp_path


def _since(tz):
    return (datetime.now(tz) - timedelta(days=92)).date()


def _row(con, date, time, *, weather=None):
    cur = con.execute(
        "INSERT INTO sightings (date, time, station, species, weather) "
        "VALUES (?, ?, 'Bench', 'deer', ?)",
        (date, time, weather))
    return cur.lastrowid


def _series(tz):
    """hourly keys/temps for the last 93 days (open-meteo reaches 92)."""
    now = datetime.now(tz)
    times, temps = [], []
    for d in range(93):
        day = (now - timedelta(days=d)).date()
        for h in range(24):
            times.append(f"{day.isoformat()}T{h:02d}:00")
            temps.append(40.0 + h)
    return {
        "hourly": {
            "time": times,
            "temperature_2m": temps,
            "pressure_msl": [1013.0] * len(times),
            "precipitation": [0.0] * len(times),
            "wind_speed_10m": [5.0] * len(times),
            "wind_direction_10m": [180.0] * len(times),
        },
    }


def _fetch_ok(monkeypatch, wb, tz):
    payload = _series(tz)
    for k in ("us_aqi", "uv_index"):
        payload["hourly"][k] = [10.0 if k == "us_aqi" else 1.0
                                for _ in range(len(payload["hourly"]["time"]))]
    monkeypatch.setattr(wb, "fetch", lambda url: payload)


def _weather(con, sid):
    cur = con.execute("SELECT weather FROM sightings WHERE sighting_id=?", (sid,))
    row = cur.fetchone()
    return json.loads(row[0]) if row and row[0] else None


# --- the two cases the brief calls for ---------------------------------------

def test_zero_pending_never_fetches(env, monkeypatch, capsys):
    """No fillable rows: fetch() must not be called and the step returns 0."""
    wb, tz, _ = env
    since = _since(tz)
    con = sqlite3.connect(wb.DB)
    _row(con, since.isoformat(), None)            # no time -> skipped
    _row(con, (since - timedelta(days=200)).isoformat(), "00:30")  # too old
    con.commit()
    con.close()

    calls = []
    monkeypatch.setattr(wb, "fetch", lambda url: calls.append(url) or {})
    assert wb.main() == 0
    assert calls == []
    out = capsys.readouterr().out
    assert "nothing to fill" in out
    assert "1 skipped" in out
    assert "1 outside range" in out


def test_open_meteo_down_is_one_error_line(env, monkeypatch, capsys):
    """A URLError (or any open-meteo failure) is one ERROR line, exit 1, no write."""
    wb, tz, _ = env
    con = sqlite3.connect(wb.DB)
    sid = _row(con, _since(tz).isoformat(), "03:00")   # pending, NULL weather
    con.commit()
    con.close()

    def _boom(url):
        raise urllib.error.URLError("connection failed")

    monkeypatch.setattr(wb, "fetch", _boom)
    assert wb.main() == 1
    err = capsys.readouterr()
    assert err.out.startswith("ERROR weather_backfill: open-meteo unreachable (")
    assert err.out.count("\n") == 1        # exactly one line
    con = sqlite3.connect(wb.DB)
    assert _weather(con, sid) is None      # row not left half-written
    con.close()


def test_bad_json_shape_is_one_error_line(env, monkeypatch, capsys):
    """A payload missing the top-level 'hourly' key also yields one ERROR line."""
    wb, tz, _ = env
    con = sqlite3.connect(wb.DB)
    _row(con, _since(tz).isoformat(), "03:00")
    con.commit()
    con.close()

    monkeypatch.setattr(wb, "fetch", lambda url: {"not_hourly": {}})
    assert wb.main() == 1
    err = capsys.readouterr()
    assert err.out.startswith("ERROR weather_backfill: open-meteo unreachable (")
    assert err.out.count("\n") == 1


def test_happy_path_fills_a_row(env, monkeypatch):
    """A recent NULL row still gets its weather JSON."""
    wb, tz, _ = env
    _fetch_ok(monkeypatch, wb, tz)
    con = sqlite3.connect(wb.DB)
    sid = _row(con, _since(tz).isoformat(), "03:00")
    con.commit()
    con.close()

    assert wb.main() == 0
    con = sqlite3.connect(wb.DB)
    wx = _weather(con, sid)
    con.close()
    assert wx is not None
    assert wx["source"] == "open-meteo"
    assert wx["hour"] == f"{_since(tz).isoformat()}T03:00"
    assert "temp_f" in wx and "pressure_change_3h_inhg" in wx


def test_refresh_always_fetches(env, monkeypatch):
    """--refresh ignores the empty-pending shortcut and fetches regardless."""
    wb, tz, _ = env
    since = _since(tz)
    con = sqlite3.connect(wb.DB)
    # already has weather, so nothing is pending: only --refresh fetches
    sid = _row(con, since.isoformat(), "03:00", weather='{"source": "stale"}')
    con.commit()
    con.close()
    calls = []

    def _fetch(url):
        calls.append(url)
        payload = _series(tz)
        for k in ("us_aqi", "uv_index"):
            payload["hourly"][k] = [10.0 for _ in range(len(payload["hourly"]["time"]))]
        return payload

    monkeypatch.setattr(wb, "fetch", _fetch)
    monkeypatch.setattr(sys, "argv", ["weather_backfill.py", "--refresh"])
    assert wb.main() == 0
    assert calls
    # and it actually recomputes the row that already has weather
    con = sqlite3.connect(wb.DB)
    wx = _weather(con, sid)
    con.close()
    assert wx is not None and wx["source"] == "open-meteo"


def test_out_of_window_rows_reported(env, monkeypatch, capsys):
    """Rows older than the window are 'outside range'; no-time rows are 'skipped'."""
    wb, tz, _ = env
    since = _since(tz)
    con = sqlite3.connect(wb.DB)
    _row(con, since.isoformat(), "01:00")               # pending
    _row(con, (since - timedelta(days=93)).isoformat(), "02:00")  # outside window
    _row(con, (since - timedelta(days=10)).isoformat(), None)     # no time
    con.commit()
    con.close()
    _fetch_ok(monkeypatch, wb, tz)

    assert wb.main() == 0
    out = capsys.readouterr().out
    assert "1 outside" in out
    assert "1 skipped" in out
