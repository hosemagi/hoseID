"""fetchers.picam: hoseserv's own (Pi) camera clips land once each, oldest
first, only when finished and only if newer than the camera's cursor; a new
camera starts at "now" so old clips are never landed."""
import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import pytest

# Same reason as tests/test_daemon.py: the test venv may lack requests.
_missing = [m for m in ("requests",) if importlib.util.find_spec(m) is None]
sys.modules.update({m: mock.MagicMock() for m in _missing})
try:
    from fetchers import picam
finally:
    for m in _missing:
        sys.modules.pop(m, None)

from hoseid.landing import ImmutabilityError
from hoseid.sidecar import Sidecar

NOW = datetime(2026, 12, 13, 20, 0, 0, tzinfo=timezone.utc)
CFG = {"alerts": {"hoseflow_api_key": "k"}}


class State:
    def __init__(self, data=None):
        self.data = data or {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = dict(value)


def clip(minutes_ago, *, peer="nvws", cam="WSCam", thumb=True, name=None):
    when = NOW - timedelta(minutes=minutes_ago)
    name = name or f"{cam}_{when.strftime(picam.STAMP_FMT)}.mp4"
    return {"peer": peer, "name": name, "device_id": cam, "device_name": cam,
            "is_video": True, "size_mb": 4.3, "category": None,
            "thumb": name.replace(".mp4", ".jpg") if thumb else None}


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Fake hoseserv listing + download + landing zone. `w.rows` is the
    listing; `w.fail` names clips whose download raises; `w.landed` records
    (url, sidecar) per ingest."""
    w = SimpleNamespace(rows=[], fail={}, landed=[], logs=[], dup=set())
    monkeypatch.setattr(picam, "TMP_DIR", tmp_path)
    monkeypatch.setattr(picam, "log", w.logs.append)
    monkeypatch.setattr(picam, "list_clips", lambda base, key: list(w.rows))

    def download(url, dest, **kw):
        name = url.rsplit("/", 1)[1]
        if name in w.fail:
            raise w.fail[name]
        assert kw["headers"] == {"X-Api-Key": "k"} and kw["verify"] is False
        dest.write_bytes(name.encode())
        w.url = url
        return dest
    monkeypatch.setattr(picam, "download", download)

    def ingest(tmp, sidecar):
        assert tmp.exists()
        w.landed.append((w.url, sidecar))
        tmp.unlink()
        name = sidecar["raw_vendor_payload"]["name"]
        return SimpleNamespace(asset_id=f"sha256:{name}",
                               already_present=name in w.dup)
    monkeypatch.setattr(picam, "ingest", ingest)
    return w


def names(w):
    return [s["raw_vendor_payload"]["name"] for _, s in w.landed]


def test_clip_time_reads_the_utc_stamp():
    assert picam.clip_time("WSCam_20261213_181028.mp4") == datetime(
        2026, 12, 13, 18, 10, 28, tzinfo=timezone.utc)
    assert picam.clip_time("front_cam_20261213_181028.mp4") is not None
    for bad in ("WSCam_20261213_181028_0.jpg", "WSCam_20261399_181028.mp4",
                "notes.mp4", ""):
        assert picam.clip_time(bad) is None


def test_new_camera_starts_at_now_and_old_clips_are_never_landed(world):
    world.rows = [clip(600), clip(5)]
    state = State()
    assert picam.poll(CFG, state, now=NOW) == []
    assert world.landed == []
    assert state.get(picam.CURSOR_KEY) == {"nvws:WSCam": "20261213_200000"}
    # a clip recorded after that is landed on the next pass, once
    later = NOW + timedelta(minutes=10)
    new = clip(-8)
    world.rows.append(new)
    assert picam.poll(CFG, state, now=later) == [f"sha256:{new['name']}"]
    assert picam.poll(CFG, state, now=later) == []
    assert names(world) == [new["name"]]
    assert world.landed[0][0] == (
        f"https://127.0.0.1:8000/camera/peer/nvws/file/{new['name']}")


def test_backfill_hours_reaches_back_for_a_new_camera(world):
    world.rows = [clip(600), clip(90), clip(30)]
    assert len(picam.poll(CFG, State(), backfill_hours=2, now=NOW)) == 2
    assert names(world) == [world.rows[1]["name"], world.rows[2]["name"]]


def test_oldest_first_per_camera_and_cursors_are_separate(world):
    state = State({picam.CURSOR_KEY: {"nvws:WSCam": "20261213_000000"}})
    a, b = clip(20), clip(40)
    other = clip(30, peer="mhgr", cam="front_cam")
    world.rows = [a, other, b]
    assert len(picam.poll(CFG, state, now=NOW)) == 2
    assert names(world) == [b["name"], a["name"]]      # mhgr is new: starts now
    assert state.get(picam.CURSOR_KEY)["nvws:WSCam"] == a["name"][6:-4]


def test_a_clip_still_being_written_waits_and_holds_later_clips(world):
    state = State({picam.CURSOR_KEY: {"nvws:WSCam": "20261213_000000"}})
    writing, after = clip(10, thumb=False), clip(5)
    world.rows = [writing, after]
    assert picam.poll(CFG, state, now=NOW) == []
    writing["thumb"] = "x.jpg"
    assert len(picam.poll(CFG, state, now=NOW)) == 2
    assert names(world) == [writing["name"], after["name"]]


def test_a_clip_whose_thumbnail_never_came_is_taken_after_the_wait(world):
    state = State({picam.CURSOR_KEY: {"nvws:WSCam": "20261213_000000"}})
    world.rows = [clip(31, thumb=False)]
    assert len(picam.poll(CFG, state, now=NOW)) == 1


def test_failed_download_keeps_the_cursor_and_raises_when_nothing_landed(world):
    state = State({picam.CURSOR_KEY: {"nvws:WSCam": "20261213_000000"}})
    bad, after = clip(20), clip(10)
    world.rows = [bad, after]
    world.fail[bad["name"]] = OSError("peer down")
    with pytest.raises(RuntimeError, match="peer down"):
        picam.poll(CFG, state, now=NOW)
    assert world.landed == []
    assert state.get(picam.CURSOR_KEY) == {"nvws:WSCam": "20261213_000000"}
    assert list(picam.TMP_DIR.iterdir()) == []
    world.fail.clear()
    assert len(picam.poll(CFG, state, now=NOW)) == 2


def test_one_camera_failing_does_not_hold_back_another(world):
    state = State({picam.CURSOR_KEY: {"nvws:WSCam": "20261213_000000",
                                      "mhgr:front_cam": "20261213_000000"}})
    bad, good = clip(20, peer="mhgr", cam="front_cam"), clip(10)
    world.rows = [bad, good]
    world.fail[bad["name"]] = OSError("peer down")
    assert picam.poll(CFG, state, now=NOW) == [f"sha256:{good['name']}"]
    assert any("will retry" in line for line in world.logs)
    assert state.get(picam.CURSOR_KEY)["mhgr:front_cam"] == "20261213_000000"


def test_conflicting_sidecar_is_skipped_not_retried(world, monkeypatch):
    state = State({picam.CURSOR_KEY: {"nvws:WSCam": "20261213_000000"}})
    world.rows = [clip(20)]

    def ingest(tmp, sidecar):
        raise ImmutabilityError("conflict")
    monkeypatch.setattr(picam, "ingest", ingest)
    assert picam.poll(CFG, state, now=NOW) == []
    assert state.get(picam.CURSOR_KEY)["nvws:WSCam"] == world.rows[0]["name"][6:-4]
    assert any("SKIP" in line for line in world.logs)


def test_already_landed_clip_advances_the_cursor_without_a_new_asset(world):
    state = State({picam.CURSOR_KEY: {"nvws:WSCam": "20261213_000000"}})
    world.rows = [clip(20)]
    world.dup.add(world.rows[0]["name"])
    assert picam.poll(CFG, state, now=NOW) == []
    assert state.get(picam.CURSOR_KEY)["nvws:WSCam"] != "20261213_000000"


def test_junk_rows_are_ignored_and_no_key_is_an_error(world):
    world.rows = [{"name": "x.mp4", "peer": "nvws", "device_id": "WSCam"},
                  {"name": "WSCam_20261213_190000.mp4", "device_id": "WSCam"},
                  {"name": "WSCam_20261213_190000_0.jpg", "peer": "nvws",
                   "device_id": "WSCam"}]
    state = State()
    assert picam.poll(CFG, state, now=NOW) == []
    assert state.get(picam.CURSOR_KEY) is None
    with pytest.raises(RuntimeError, match="hoseflow_api_key"):
        picam.poll({}, state, now=NOW)


def test_sidecar_is_a_valid_video_capture(tmp_path):
    """Unreadable bytes still make a valid sidecar (probe_status failed)."""
    tmp = tmp_path / "c.mp4"
    tmp.write_bytes(b"not a video")
    row = clip(20)
    kw = picam._sidecar(row, picam.clip_time(row["name"]), tmp)
    sc = Sidecar(asset_id="sha256:" + "0" * 64, bytes=11, ingested_at=NOW, **kw)
    assert (sc.station, sc.device_id, sc.vendor, sc.source) == (
        "WSCam", "nvws:WSCam", "hoseserv", "hoseserv_camera")
    assert sc.media_type == "video" and sc.probe_status == "failed"
    assert sc.vendor_asset_id == f"nvws/{row['name']}"
    assert sc.capture_time == NOW - timedelta(minutes=20)


# --- Watcher: a pass is asked for when hoseserv announces a recording -------

def _watcher(monkeypatch, answers):
    """A Watcher whose long polls get `answers` in turn (a dict body, an int
    status, or an exception to raise). Returns (watcher, calls, logs)."""
    calls, logs = [], []

    def get(url, params, headers, timeout, verify):
        calls.append((url, dict(params)))
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        if isinstance(a, int):
            return SimpleNamespace(status_code=a, raise_for_status=lambda: None)
        return SimpleNamespace(status_code=200, json=lambda: a,
                               raise_for_status=lambda: None)
    monkeypatch.setattr(picam, "requests", SimpleNamespace(get=get))
    monkeypatch.setattr(picam, "log", logs.append)
    return picam.Watcher(CFG), calls, logs


def test_watcher_asks_for_a_pass_only_when_something_changed(monkeypatch):
    w, calls, logs = _watcher(monkeypatch, [
        {"token": "b-0", "changed": False},
        {"token": "b-0", "changed": False},
        {"token": "b-1", "changed": True}])
    assert w.step() == 0 and w.step() == 0 and not w.wanted.is_set()
    assert w.step() == 0 and w.wanted.is_set()
    assert calls[0] == ("https://127.0.0.1:8000/camera/api/recordings/wait",
                        {"after": "", "timeout": picam.WAIT_S})
    assert [c[1]["after"] for c in calls] == ["", "b-0", "b-0"]
    assert logs == []


def test_watcher_outage_logs_once_without_error_and_recovers(monkeypatch):
    w, calls, logs = _watcher(monkeypatch, [
        {"token": "b-3", "changed": False},
        OSError("refused"), OSError("refused"),
        {"token": "c-0", "changed": True}])      # hoseserv came back restarted
    assert w.step() == 0
    assert w.step() == picam.WAIT_RETRY_S and w.step() == picam.WAIT_RETRY_S
    assert not w.wanted.is_set()
    assert w.step() == 0 and w.wanted.is_set()
    assert calls[-1][1]["after"] == "b-3"
    assert len(logs) == 2 and "unavailable" in logs[0] and "back" in logs[1]
    assert not any("ERROR" in line for line in logs)


def test_watcher_backs_off_on_a_hoseserv_without_the_route(monkeypatch):
    w, _calls, logs = _watcher(monkeypatch, [404, 404])
    assert w.step() == picam.WAIT_UNSUPPORTED_RETRY_S
    assert w.step() == picam.WAIT_UNSUPPORTED_RETRY_S
    assert len(logs) == 1 and not w.wanted.is_set()
