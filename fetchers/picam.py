"""Pi-camera recordings (hoseserv's own cameras, e.g. WSCam on nvws) -> landing zone.

hoseserv on a Pi records a clip to that Pi's disk and nothing copies it.
The hoseserv on this machine lists every other node's clips at
/camera/api/recordings/remote and serves each one through
/camera/peer/<node>/file/<name>, so this source needs no route to the Pis and
no credentials beyond the hoseflow key the daemon already holds.

A clip is one capture, landed like an Arlo clip: station is the camera's
hoseserv name, device_id is "<node>:<camera id>", vendor is "hoseserv".
Capture time is the UTC stamp in the file name, which is when the clip
starts (pre-roll included), not when motion was seen.

Cursor: per camera, the newest file-name stamp already handled, in State
under CURSOR_KEY. A camera seen for the first time starts at "now" (or
backfill_hours ago), so clips that predate this source are never landed:
the landing zone is append-only and they cannot be taken back out.

The daemon does not find clips by polling: the node that finishes a
recording tells this machine's hoseserv, and Watcher waits on hoseserv's
long-poll (/camera/api/recordings/wait) and asks the daemon for a pass the
moment that happens. The fixed interval (hourly) is only the catch-all for a
notice lost while either end was restarting.

hoseserv writes a clip in place and makes its thumbnail afterwards, so a clip
without a thumbnail may still be growing and is left for a later poll; after
READY_WITHOUT_THUMB_S it is taken anyway (thumbnail extraction can fail).
"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from .common import TMP_DIR, State, download, ingest, log, now_utc

from hoseid import hoseserv  # noqa: E402
from hoseid.landing import ImmutabilityError  # noqa: E402

CURSOR_KEY = "picam_cursors"
LIST_PATH = "/camera/api/recordings/remote"
WAIT_PATH = "/camera/api/recordings/wait"
WAIT_S = 50                 # how long hoseserv holds one long poll
WAIT_RETRY_S = 30           # hoseserv down or restarting
WAIT_UNSUPPORTED_RETRY_S = 600   # a hoseserv without the route
READY_WITHOUT_THUMB_S = 30 * 60
STAMP_FMT = "%Y%m%d_%H%M%S"
# <camera id>_<YYYYMMDD>_<HHMMSS>.mp4, the name hoseserv gives a recording.
_NAME_RE = re.compile(r"^(?P<cam>.+)_(?P<stamp>\d{8}_\d{6})\.mp4$")
_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")


def clip_time(name: str) -> datetime | None:
    """The UTC start time in a recording's file name, or None if the name is
    not a hoseserv recording."""
    m = _NAME_RE.match(name)
    if not m:
        return None
    try:
        return datetime.strptime(m["stamp"], STAMP_FMT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def is_ready(row: dict, when: datetime, now: datetime) -> bool:
    return bool(row.get("thumb")) or (now - when).total_seconds() >= READY_WITHOUT_THUMB_S


def list_clips(base: str, key: str) -> list[dict]:
    url = base + LIST_PATH
    resp = requests.get(url, headers=hoseserv.headers(key), timeout=30,
                        verify=hoseserv.verify_for(url))
    resp.raise_for_status()
    rows = resp.json()
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _sidecar(row: dict, when: datetime, tmp: Path) -> dict:
    from hoseid.video import probe_safe
    meta, err = probe_safe(tmp)
    video_fields = dict(
        duration_s=meta.duration_s, fps=meta.fps, frame_count=meta.frame_count,
    ) if meta else dict(probe_status="failed", probe_error=err)
    return dict(
        media_type="video",
        source="hoseserv_camera",
        resolution_class="original",   # the Pi's clip IS the recording
        station=row.get("device_name") or row["device_id"],
        station_source="vendor_label",
        device_id=f"{row['peer']}:{row['device_id']}",
        vendor="hoseserv",
        vendor_asset_id=f"{row['peer']}/{row['name']}",
        capture_time=when,
        capture_time_source="vendor_api",
        capture_time_confidence="high",
        # hoseserv records on a rule or on a button; the listing says neither.
        trigger_type="unknown",
        raw_vendor_payload={k: row.get(k) for k in
                            ("peer", "name", "device_id", "device_name",
                             "size_mb", "category")},
        **video_fields,
    )


def poll(cfg: dict, state: State, backfill_hours: float = 0,
         now: datetime | None = None) -> list[str]:
    """One pass: land every finished clip newer than its camera's cursor,
    oldest first. Returns the new asset ids.

    A failed listing raises. A failed clip stops that camera for this pass
    (its cursor stays put, so order is kept and the clip is retried) and the
    other cameras carry on; the failure is raised only when the pass landed
    nothing, so fresh captures still reach the alert path."""
    key = hoseserv.api_key(cfg)
    if not key:
        raise RuntimeError("no [alerts] hoseflow_api_key: cannot ask hoseserv "
                           "for camera recordings")
    base = hoseserv.base_url(cfg)
    now = now or now_utc()
    cursors: dict[str, str] = dict(state.get(CURSOR_KEY) or {})
    start = (now - timedelta(hours=backfill_hours)).strftime(STAMP_FMT)

    by_cam: dict[str, list[tuple[datetime, dict]]] = {}
    for row in list_clips(base, key):
        when = clip_time(str(row.get("name") or ""))
        if when is None or not row.get("peer") or not row.get("device_id"):
            continue
        by_cam.setdefault(f"{row['peer']}:{row['device_id']}", []).append((when, row))

    new_assets: list[str] = []
    errors: list[str] = []
    for cam, clips in sorted(by_cam.items()):
        if cam not in cursors:
            cursors[cam] = start
            state.set(CURSOR_KEY, cursors)
            log(f"picam: new camera {cam}, taking clips after {start} UTC")
        for when, row in sorted(clips, key=lambda c: c[0]):
            stamp = when.strftime(STAMP_FMT)
            if stamp <= cursors[cam]:
                continue
            if not is_ready(row, when, now):
                break            # still being written; later clips wait too
            name = row["name"]
            tmp = TMP_DIR / _SAFE_RE.sub("_", f"picam_{row['peer']}_{name}")
            url = f"{base}/camera/peer/{row['peer']}/file/{name}"
            try:
                download(url, tmp, headers=hoseserv.headers(key),
                         verify=hoseserv.verify_for(url))
                result = ingest(tmp, _sidecar(row, when, tmp))
            except ImmutabilityError as e:
                # Deterministic: the same bytes conflict on every poll, so
                # retrying would block this camera forever (see reveal.poll).
                log(f"picam: SKIP {cam} {name} (conflicting sidecar, not "
                    f"retryable): {e}")
                tmp.unlink(missing_ok=True)
            except Exception as e:
                tmp.unlink(missing_ok=True)
                errors.append(f"{cam} {name}: {type(e).__name__}: {e}")
                break
            else:
                if not result.already_present:
                    new_assets.append(result.asset_id)
                    log(f"picam: landed {cam} {name}")
            cursors[cam] = stamp
            state.set(CURSOR_KEY, cursors)
    if errors:
        if not new_assets:
            raise RuntimeError("; ".join(errors))
        for e in errors:
            log(f"picam: will retry: {e}")
    return new_assets


class Watcher(threading.Thread):
    """Sets `wanted` when hoseserv says some camera finished a recording.

    hoseserv's token changes on every announcement and on its own restart,
    so the pass after an outage on its side is requested too. Failures are
    logged once per outage, without ERROR: the interval poll still runs."""

    def __init__(self, cfg: dict):
        super().__init__(name="picam-watcher", daemon=True)
        self.wanted = threading.Event()
        self._base = hoseserv.base_url(cfg)
        self._key = hoseserv.api_key(cfg)
        self._token: str | None = None
        self._down = False

    def step(self) -> float:
        """One long poll; how long to sleep before the next."""
        url = self._base + WAIT_PATH
        try:
            resp = requests.get(
                url, params={"after": self._token or "", "timeout": WAIT_S},
                headers=hoseserv.headers(self._key), timeout=WAIT_S + 20,
                verify=hoseserv.verify_for(url))
            if resp.status_code in (404, 405):
                if not self._down:
                    log("picam: this hoseserv has no recording notices; "
                        "clips wait for the interval poll")
                self._down = True
                return WAIT_UNSUPPORTED_RETRY_S
            resp.raise_for_status()
            body = resp.json()
            token = body["token"]
        except Exception as e:
            if not self._down:
                log(f"picam: recording notices unavailable "
                    f"({type(e).__name__}); retrying")
            self._down = True
            return WAIT_RETRY_S
        if self._down:
            log("picam: recording notices back")
            self._down = False
        if body.get("changed"):
            self.wanted.set()
        self._token = token
        return 0.0

    def run(self) -> None:
        while True:
            delay = self.step()
            if delay:
                time.sleep(delay)
