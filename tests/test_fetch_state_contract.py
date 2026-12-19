"""The fetch-state.json key names are a cross-repo contract: hoseserv's System
page (app/projects/stack/fetch.py) reads ~/trailcam/derived/fetch-state.json
and shows one "Trail-cam fetch" row per source. This test drives a `State`
through report_health and the frozen-library restart, then asserts the exact
keys hoseserv looks for. Renaming any of them silently blanks a row there.

Keys (see AGENTS.md): reveal_cursor_ms (int epoch ms), arlo_cursors
({device_id: epoch ms}), picam_cursors ({'peer:cam': 'YYYYMMDD_HHMMSS'} UTC
string), fetch_health_<source> ('HEALTHY'|'BROKEN', written only on a
transition, absent means HEALTHY), arlo_frozen_restart_at (epoch seconds).
"""
import importlib.util
import json
import re
import sys
import time
from datetime import UTC, datetime
from unittest import mock

import pytest

# Same stubbing as test_fetch_health.py: the main test venv has neither
# requests nor pyaarlo, and nothing here makes a real HTTP call.
_STUBS = ("requests", "urllib3", "pyaarlo", "pyaarlo.constant", "pyaarlo.util")
_missing = [m for m in _STUBS if importlib.util.find_spec(m.split(".")[0]) is None]
sys.modules.update({m: mock.MagicMock() for m in _missing})
try:
    from fetchers import common, daemon
    from fetchers.common import State
    from fetchers.picam import CURSOR_KEY, STAMP_FMT
finally:
    for m in _missing:
        sys.modules.pop(m, None)


@pytest.fixture
def no_network(monkeypatch):
    monkeypatch.setattr(common, "push_health", lambda *a, **kw: True)
    monkeypatch.setattr(common, "log", lambda msg: None)


def test_report_health_writes_the_exact_verdict_key(no_network, tmp_path):
    state = State(tmp_path / "s.json")
    for source in ("reveal", "arlo", "picam"):
        common.report_health({}, state, source, False, 5, "boom", f"{source} down")
        common.report_health({}, state, source, True, 0, None, "")
    # hoseserv reads fetch_health_<source>; one key per source, and the
    # recovery transition writes HEALTHY (absent would mean the same, but a
    # recovery explicitly rewrites the key). The key format and default come
    # from common's contract constants, the same ones report_health writes.
    for source in ("reveal", "arlo", "picam"):
        key = common.HEALTH_KEY_FMT.format(source=source)
        assert state.get(key) == common.DEFAULT_HEALTH == "HEALTHY"
        assert state.get(key, common.DEFAULT_HEALTH) == "HEALTHY"


def test_state_file_holds_exactly_the_contract_keys(no_network, tmp_path):
    """What the fetch daemon writes into fetch-state.json, driven through the
    real code paths: report_health (verdict), the frozen restart, and the
    three cursor keys with the formats hoseserv's parser expects."""
    path = tmp_path / "s.json"
    state = State(path)
    now = time.time()

    common.report_health({}, state, "arlo", False, 5, "boom", "arlo down")
    state.set(daemon.FROZEN_RESTART_KEY, now)
    state.set("reveal_cursor_ms", int(now * 1000))
    state.set("arlo_cursors", {"AA:BB:CC": int(now * 1000)})
    state.set(CURSOR_KEY, {"node:cam": "20261218_090000"})

    on_disk = json.loads(path.read_text())
    contract = {
        "fetch_health_arlo": "BROKEN",
        "arlo_frozen_restart_at": now,
        "reveal_cursor_ms": int(now * 1000),
        "arlo_cursors": {"AA:BB:CC": int(now * 1000)},
        "picam_cursors": {"node:cam": "20261218_090000"},
    }
    for key, value in contract.items():
        assert on_disk[key] == value, f"fetch-state.json key {key!r} renamed"
    assert CURSOR_KEY == "picam_cursors"
    assert daemon.FROZEN_RESTART_KEY == "arlo_frozen_restart_at"


def test_cursor_value_formats_match_hoseserv_parser():
    """hoseserv parses reveal/arlo cursors as epoch ms and picam cursors as
    'YYYYMMDD_HHMMSS' UTC stamps; if either format changes, every row on the
    System page reads 'no clips yet'."""
    when = datetime(2026, 12, 18, 9, 0, 0, tzinfo=UTC)
    ms = int(when.timestamp() * 1000)
    stamp = when.strftime(STAMP_FMT)
    assert STAMP_FMT == "%Y%m%d_%H%M%S"
    assert re.fullmatch(r"\d{8}_\d{6}", stamp)
    # Round-trip the way hoseserv's parser does: strptime -> UTC -> epoch ms.
    back = datetime.strptime(stamp, STAMP_FMT).replace(tzinfo=UTC)
    assert int(back.timestamp() * 1000) == ms


def test_absent_verdict_means_healthy_as_hoseserv_defaults(no_network, tmp_path):
    """hoseID's own default (state.get(key, DEFAULT_HEALTH)) is what hoseserv
    assumes for a missing fetch_health_<source>: a fresh state has no keys at
    all and must read HEALTHY, not BROKEN. Both the key format and the
    default are common's contract constants."""
    # Pin the contract format itself: report_health builds its key from
    # HEALTH_KEY_FMT (common.py:202), and hoseserv reads that exact string, so
    # changing the format constant renames every verdict key at once. This is
    # the assertion that fails if HEALTH_KEY_FMT is edited -- driving
    # report_health alone can't catch it, because the same constant is used on
    # both sides of the comparison.
    assert common.HEALTH_KEY_FMT == "fetch_health_{source}"
    assert common.DEFAULT_HEALTH == "HEALTHY"
    state = State(tmp_path / "s.json")
    key = common.HEALTH_KEY_FMT.format(source="reveal")
    assert key == "fetch_health_reveal"
    assert state.get(key, common.DEFAULT_HEALTH) == "HEALTHY"
    assert "fetch_health_reveal" not in state.data


def test_cursor_setters_write_the_contract_keys(tmp_path, monkeypatch):
    """The brief asks for the key names to be driven through the cursor
    setters themselves (reveal/arlo/picam), not typed into this test: rename
    the key a fetcher writes and this fails, wherever the rename happened.
    The fakes stand in for network + landing only -- the state.set() calls
    under test are the fetchers' own."""
    from types import SimpleNamespace

    from fetchers import arlo, picam, reveal

    path = tmp_path / "fetch-state.json"
    state = State(path)
    now = time.time()
    when = datetime.fromtimestamp(now, tz=UTC)

    # --- Reveal: poll() advances the cursor it reads. Seed a cursor so the
    # photo counts as new (poll() filters by createdTimestamp > cursor). ---
    class RevealClient:
        def photos(self, page=0, size=reveal.PAGE_SIZE):
            return ([{"photoId": "p1", "photoUrl": "https://x/1",
                      "createdTimestamp": int(now * 1000),
                      "cameraName": "Ridge", "cameraId": "dev-1",
                      "photoTimestamp": when.strftime("%m%d%Y%H%M%S"),
                      "metadata": {}}] if page == 0 else [])
    state.set("reveal_cursor_ms", 0)
    monkeypatch.setattr(reveal, "TMP_DIR", tmp_path)
    monkeypatch.setattr(reveal, "download", lambda url, dest: dest)
    monkeypatch.setattr(reveal, "ingest", lambda tmp, sc: SimpleNamespace(
        already_present=False, asset_id="sha256:x"))
    monkeypatch.setattr(reveal, "log", lambda msg: None)
    assert len(reveal.poll(RevealClient(), state)) == 1

    # --- Arlo: sweep() advances each camera's cursor ---
    def _write_bytes(path):
        with open(path, "wb") as fh:
            fh.write(b"x")

    class Cam:
        device_id, name, model_id = "MAD1", "Cabin - Madrone", "ABC1000"

        def last_n_videos(self, n):
            created_ms = int(now * 1000)
            vid = SimpleNamespace(created_at=created_ms, content_type="video/mp4",
                                  id="v1", download_video=_write_bytes)
            return [vid]

    f = arlo.ArloFetcher.__new__(arlo.ArloFetcher)
    f._state = state
    f._arlo = type("A", (), {"cameras": [Cam()]})()
    f._excluded_prefixes = ()
    monkeypatch.setattr(f, "_assert_session_alive", lambda: None)
    monkeypatch.setattr(f, "follow_renames", lambda: None)
    monkeypatch.setattr(f, "_ingest_video", lambda cam, vid, tmp, ms: "sha256:x")
    monkeypatch.setattr(arlo, "log", lambda msg: None)
    # sweep() downloads into TMP_DIR before ingest; keep it out of the live
    # ~/.config/hoseid-fetch/tmp.
    monkeypatch.setattr(arlo, "TMP_DIR", tmp_path)
    f.sweep()

    # --- Pi cameras: poll() stamps 'YYYYMMDD_HHMMSS' cursors ---
    class PicamState:
        def __init__(self, inner):
            self._inner = inner

        def get(self, key, default=None):
            return self._inner.get(key, default)

        def set(self, key, value):
            self._inner.set(key, value)

    monkeypatch.setattr(picam, "TMP_DIR", tmp_path)
    monkeypatch.setattr(picam, "log", lambda msg: None)
    monkeypatch.setattr(picam, "list_clips", lambda base, key: [
        {"peer": "nvws", "device_id": "WSCam", "device_name": "WSCam",
         "name": f"WSCam_{when.strftime(STAMP_FMT)}.mp4", "is_video": True,
         "size_mb": 1.0, "category": None, "thumb": "t.jpg"}])
    monkeypatch.setattr(picam, "download",
                        lambda url, dest, **kw: dest.write_bytes(b"x"))
    monkeypatch.setattr(picam, "ingest", lambda tmp, sc: SimpleNamespace(
        already_present=False, asset_id="sha256:y"))
    picam.poll({"alerts": {"hoseflow_api_key": "k"}}, PicamState(state),
               now=when)

    on_disk = json.loads(path.read_text())
    # The exact key names hoseserv reads, written by the setters themselves.
    assert on_disk["reveal_cursor_ms"] == int(now * 1000)
    assert on_disk["arlo_cursors"] == {"MAD1": int(now * 1000)}
    assert on_disk["picam_cursors"] == {"nvws:WSCam": when.strftime(STAMP_FMT)}
