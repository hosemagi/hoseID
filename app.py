#!/usr/bin/env python
"""hoseID review — tag trail-cam images that haven't been human-reviewed.

Run:  ~/venvs/megadetector/bin/uvicorn app:app --host 0.0.0.0 --port 8870
from this directory.

Reads pipeline output from detections.db, serves originals read-only from the
immutable archive, and stores human verdicts in ~/trailcam/tags/tags.db.
The reviews table is insert-only; the latest row per ASSET wins.

Identity is `asset_id`, the content hash — not the filename (2026-08-20). It used
to be the basename, and there were two populations with two naming schemes: a bulk
Reveal export reviewed in place under vendor filenames, and pipeline captures named
by content hash. When the export was finally ingested, every one of those 1,726
captures existed under both names, so the queue offered each of them a second time
as though it had never been reviewed. Filenames were never identity; the same bytes
had two of them. The hash is the same for both, so a verdict recorded under either
name now attaches to the capture itself, and grouping by asset_id means the newest
verdict wins regardless of which name it happened to be recorded under.

That is also why the MegaDetector-results sidecar is gone as an image source: the
export is in the landing zone now, so the pipeline is the single source of captures
and its per-detection taxa replace the separate speciesnet predictions file.

Exclusion zones are the ONE lossy layer in the pipeline, so they carry guards:
  - zones are versioned by camera deployment epoch; "camera moved" bumps the
    epoch, deactivating the old set instead of letting it apply to new framing
  - unions that would grow a zone past MAX_ZONE_AREA_FRAC of the frame are
    refused unless explicitly confirmed
  - every zone mutation lands in the append-only zone_log
  - suppressed detections stay countable via /api/suppressed
"""

import contextlib
import json
import logging
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# this repo's src: the megadetector venv has no hoseid install
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
from hoseid import fsio, hoseserv, reviews as review_scoring, zones as zone_rule
from hoseid.schema import (
    EXCLUSION_ZONES_COLUMNS,
    REVIEWS_COLUMNS,
    ensure_columns,
)
from hoseid.site import TZ as _LOCAL_TZ

ASSETS = Path("/Users/hosebot/trailcam/landing/assets")
SIDECARS = Path("/Users/hosebot/trailcam/landing/sidecars")
DETECTIONS_DB = Path("/Users/hosebot/trailcam/derived/detections.db")
DB_PATH = Path("/Users/hosebot/trailcam/tags/tags.db")
MOVE_FLAGS = Path("/Users/hosebot/trailcam/derived/camera-move-flags.json")
WILDLIFE_DB = Path("/Users/hosebot/trailcam/tags/wildlife.db")
STATIC = Path(__file__).parent / "static"

MAX_ZONE_AREA_FRAC = 0.25   # a single zone larger than this needs confirm
INDIVIDUAL_SEP = "+"        # several individuals in one review: "Al+Ben"

# (tag, hotkey); hotkeys must not collide with UI keys a/h/l/n/x/z/space/enter/arrows.
# "empty" and "unsure" are exclusive flags; every other tag carries a count.
PRESET_TAGS = [
    ("empty", "e"), ("deer", "d"), ("bear", "b"), ("mountain-lion", "m"),
    ("coyote", "c"), ("bobcat", "w"), ("fox", "f"), ("skunk", "k"),
    ("turkey", "t"), ("jackrabbit", "j"), ("squirrel", "s"), ("bird", "i"),
    ("domestic-dog", "g"), ("other-animal", "o"), ("person", "p"),
    ("vehicle", "v"), ("unsure", "u"),
]


def db():
    conn = fsio.connect_rw(DB_PATH, row_factory=True)
    return conn


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY,
                asset_id TEXT,                -- content hash; THE identity (see module docstring)
                basename TEXT NOT NULL,       -- filename at review time; provenance, not identity
                image TEXT NOT NULL,          -- path relative to landing/assets
                device_id TEXT,
                captured_at TEXT,             -- ISO local
                tags TEXT NOT NULL,           -- JSON array of strings
                notes TEXT NOT NULL DEFAULT '',
                md_max_conf REAL,
                reviewed_at TEXT NOT NULL,    -- ISO UTC
                reviewer TEXT NOT NULL DEFAULT 'p'
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_reviews_basename ON reviews(basename)"
        )
        # columns newer than the CREATE above (see REVIEWS_COLUMNS); the
        # asset_id index below needs that column to exist first
        ensure_columns(conn, "reviews", REVIEWS_COLUMNS)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_reviews_asset ON reviews(asset_id)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS exclusion_zones (
                id INTEGER PRIMARY KEY,
                device_id TEXT NOT NULL,
                epoch INTEGER NOT NULL DEFAULT 1,
                category TEXT NOT NULL,       -- MD category: '1'|'2'|'3'
                x REAL NOT NULL, y REAL NOT NULL,
                w REAL NOT NULL, h REAL NOT NULL,   -- normalized, like MD bboxes
                source_count INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        ensure_columns(conn, "exclusion_zones", EXCLUSION_ZONES_COLUMNS)
        # Deployment epochs: bumping deactivates a camera's zone set wholesale.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS camera_epochs (
                id INTEGER PRIMARY KEY,
                device_id TEXT NOT NULL,
                epoch INTEGER NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
        """)
        # Append-only audit of every zone mutation.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS zone_log (
                id INTEGER PRIMARY KEY,
                ts TEXT NOT NULL,
                device_id TEXT NOT NULL,
                action TEXT NOT NULL,         -- add|merge|delete|epoch_bump
                detail TEXT NOT NULL          -- JSON
            )
        """)
        # People who can be named in reviews.individual. Kept here, not in
        # wildlife.db's individuals table: people are not wildlife, and the
        # wildlife log, its MCP and its encounter chains must never see them.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS people (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            )
        """)


# --- pipeline captures (fetch daemon -> landing zone -> nightly hoseid run) ---
# Read live from detections.db, cached on its mtime, so new nightly output
# appears in the review queue without an app restart.
_CAT_CODE = zone_rule.CAT_CODE
_pipeline_cache = {"mtime": None, "items": {}}


def _sidecar_meta(digest: str) -> dict:
    p = SIDECARS / digest[:2] / digest[2:4] / f"{digest}.json"
    if not p.exists():
        return {}
    return json.loads(p.read_text())


def pipeline_images() -> dict:
    if not DETECTIONS_DB.exists():
        return {}
    mtime = DETECTIONS_DB.stat().st_mtime
    if _pipeline_cache["mtime"] == mtime:
        return _pipeline_cache["items"]
    conn = fsio.connect_ro(DETECTIONS_DB, row_factory=True)
    # latest capture row per asset (a standing run_id keeps this to one row,
    # but re-runs under new ids must not duplicate queue entries)
    caps = {r["asset_id"]: r for r in conn.execute(
        "SELECT * FROM captures ORDER BY rowid")}
    dets_by_asset = {}
    for d in conn.execute("SELECT * FROM detections ORDER BY detection_id"):
        dets_by_asset.setdefault((d["asset_id"], d["run_id"]), []).append(d)
    conn.close()

    items = {}
    for asset_id, cap in caps.items():
        digest = asset_id.split(":", 1)[1]
        hits = list((ASSETS / digest[:2] / digest[2:4]).glob(f"{digest}.*"))
        if not hits:
            continue
        asset = hits[0]
        meta = _sidecar_meta(digest)
        rows = dets_by_asset.get((asset_id, cap["run_id"]), [])
        dets, species = [], []
        for i, d in enumerate(rows):
            dets.append({
                "category": _CAT_CODE.get(d["detector_class"], d["detector_class"]),
                "conf": d["detector_confidence"],
                "bbox": [d["bbox_x"], d["bbox_y"], d["bbox_w"], d["bbox_h"]],
                # sampled frame the video's detections describe; None for stills
                "frame_offset_s": d["frame_offset_s"],
            })
            if d["taxon"]:
                species.append({"det_index": i, "taxon": d["taxon"],
                                "score": d["taxon_confidence"],
                                "taxon_raw": d["taxon_raw"],
                                "review_priority": d["review_priority"]})
        cap_dt = datetime.fromisoformat(cap["capture_time"])
        captured = cap_dt.astimezone(_LOCAL_TZ).replace(tzinfo=None).isoformat()
        items[asset_id] = {
            "asset_id": asset_id,
            "basename": asset.name,
            "image": str(asset.relative_to(ASSETS)),
            "media_type": cap["media_type"] if "media_type" in cap.keys() else "image",
            "station": cap["station"],
            "device_id": meta.get("device_id"),
            "captured_at": captured,
            "detections": dets,
            "md_max_conf": max((d["conf"] for d in dets), default=0.0),
            "pipeline_species": species or None,
        }
    _pipeline_cache.update(mtime=mtime, items=items)
    return items


def all_images() -> dict:
    """asset_id -> capture record. The pipeline is the only source of captures."""
    return pipeline_images()


# The stack panel probes GET /health every few seconds and uvicorn logs every
# one at INFO, so the log was mostly probe lines. _QuietHealth drops only the
# successful health poll; failures and every other path are kept. Installed at
# module import: uvicorn reads the logger config when it starts, so the filter
# must already be attached by then. It is idempotent, so importing twice does not
# stack filters.
_HEALTH_PATH = "/health"


class _QuietHealth(logging.Filter):
    """Drop uvicorn access lines for successful health polls, keeping only the
    time of the newest one (O(1), in `last_ok`). The first success after start
    or after a failure is kept, so the log shows when health came up. The first
    failure after a run of successes is preceded by a uvicorn.error line naming
    the last successful probe. Failures and every other path are kept.
    uvicorn's record.args are (client, method, path, http_version, status)."""

    def __init__(self) -> None:
        super().__init__()
        self.last_ok: float | None = None  # record.created of the newest 2xx probe
        self.failing = True  # until the first success, and after each failure

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not (isinstance(args, tuple) and len(args) == 5):
            return True
        path, status = args[2], args[4]
        if str(path).split("?", 1)[0] != _HEALTH_PATH:
            return True
        if isinstance(status, int) and 200 <= status < 300:
            keep = self.failing
            self.failing = False
            self.last_ok = record.created
            return keep
        if not self.failing and self.last_ok is not None:
            logging.getLogger("uvicorn.error").warning(
                "%s probe failed (status %s); last successful probe at %s",
                _HEALTH_PATH, status,
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.last_ok)),
            )
        self.failing = True
        return True


def _install_access_filter() -> None:
    """Attach _QuietHealth to uvicorn.access once. Idempotent."""
    access = logging.getLogger("uvicorn.access")
    if not any(type(f).__name__ == _QuietHealth.__name__ for f in access.filters):
        access.addFilter(_QuietHealth())


_install_access_filter()


@contextlib.asynccontextmanager
async def _lifespan(_app):
    """Create or migrate tags.db when the service starts, not when this
    module is imported. It used to run at import, so collecting the test
    suite (every test file does `import app`) opened the real tags.db and
    would have applied a new column or table to it before any test had
    pointed DB_PATH at a temp file. Tests call init_db() themselves after
    they repoint DB_PATH."""
    init_db()
    yield


app = FastAPI(title="hoseID review", lifespan=_lifespan)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_zone(conn, device_id, action, detail):
    conn.execute(
        "INSERT INTO zone_log (ts, device_id, action, detail) VALUES (?,?,?,?)",
        (now_iso(), device_id, action, json.dumps(detail)),
    )


def current_epoch(conn, device_id):
    row = conn.execute(
        "SELECT MAX(epoch) FROM camera_epochs WHERE device_id=?", (device_id,)
    ).fetchone()
    return row[0] or 1


def active_zones(conn, device_id=None):
    """Zones belonging to each device's current epoch (hoseid.zones)."""
    return zone_rule.active_zones(conn, device_id)


def latest_reviews(conn):
    """asset_id -> newest verdict for that capture.

    Grouped by asset_id rather than basename so a capture reviewed under its vendor
    filename and again under its content-addressed name resolves to ONE verdict —
    the newest — instead of two rows that disagree about whether it was reviewed.
    Rows with no asset_id are skipped: they are superseded older reviews from before
    the backfill, and their current verdict is carried by a row that does have one.
    """
    rows = conn.execute("""
        SELECT r.* FROM reviews r
        JOIN (SELECT asset_id, MAX(id) AS id FROM reviews
              WHERE asset_id IS NOT NULL GROUP BY asset_id) m
          ON r.id = m.id
    """).fetchall()
    return {r["asset_id"]: r for r in rows}


def _intersects(a, b):
    return (a[0] < b[0] + b[2] and b[0] < a[0] + a[2]
            and a[1] < b[1] + b[3] and b[1] < a[1] + a[3])


def _union(a, b):
    x1, y1 = min(a[0], b[0]), min(a[1], b[1])
    x2 = max(a[0] + a[2], b[0] + b[2])
    y2 = max(a[1] + a[3], b[1] + b[3])
    return [x1, y1, x2 - x1, y2 - y1]


def _excluded(det, zones):
    """Center test (hoseid.zones.in_zone): a detection is excluded when its
    center falls inside an active zone of the same category. Callers pass one
    device's zones, so the device check is skipped."""
    return zone_rule.in_zone(det["bbox"], det["category"], zone_rule.ANY_DEVICE, zones)


class ReviewIn(BaseModel):
    asset_id: str
    tags: list[str]
    counts: dict[str, int] = {}   # tag -> count, only for counts > 1
    individual: str | None = None
    individual_confidence: str | None = None
    sex: Literal["M", "F"] = "F"   # female unless marked male; no "not set"
    notes: str = ""


class ZoneBox(BaseModel):
    category: str                 # MD category code
    bbox: list[float]             # [x, y, w, h] normalized


class ZonesIn(BaseModel):
    device_id: str
    boxes: list[ZoneBox]
    confirm: bool = False         # required when a union exceeds the area cap


class EpochIn(BaseModel):
    device_id: str
    reason: str = ""


@app.get("/api/config")
def config():
    devices = sorted({im["device_id"] for im in all_images().values() if im["device_id"]})
    move_flags = (
        json.loads(MOVE_FLAGS.read_text()) if MOVE_FLAGS.exists() else {}
    )
    with db() as conn:
        epochs = {d: current_epoch(conn, d) for d in devices}
        people = list_people(conn)
    return {
        "preset_tags": [{"tag": t, "key": k} for t, k in PRESET_TAGS],
        "no_count_tags": ["empty", "unsure"],
        "devices": devices,
        "epochs": epochs,
        "max_zone_area_frac": MAX_ZONE_AREA_FRAC,
        "move_flags": move_flags,
        "individuals": wildlife_individuals(),
        "people": people,          # ordered: the first nine are hotkeys 1-9
    }


def wildlife_individuals() -> list[dict]:
    if not WILDLIFE_DB.exists():
        return []
    wconn = fsio.connect_ro(WILDLIFE_DB)
    out = [{"name": n, "species": sp} for n, sp in
           wconn.execute("SELECT name, species FROM individuals ORDER BY name")]
    wconn.close()
    return out


def list_people(conn) -> list[dict]:
    return [{"id": r["id"], "name": r["name"]}
            for r in conn.execute("SELECT id, name FROM people ORDER BY id")]


def individual_names(value: str | None) -> list[str]:
    """reviews.individual holds one name or several joined with '+' ("Al+Ben"),
    the same convention build_encounters.py uses for animals seen together."""
    return [n for n in (value or "").split(INDIVIDUAL_SEP) if n]


class PersonIn(BaseModel):
    name: str


@app.post("/api/people")
def add_person(p: PersonIn):
    name = p.name.strip()
    if not name or INDIVIDUAL_SEP in name:
        raise HTTPException(400, f"name required, without '{INDIVIDUAL_SEP}'")
    if name in {i["name"] for i in wildlife_individuals()}:
        raise HTTPException(409, f"{name!r} is already a wildlife individual")
    with db() as conn:
        try:
            cur = conn.execute("INSERT INTO people (name, created_at) VALUES (?,?)",
                               (name, now_iso()))
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"{name!r} already exists")
    return {"id": cur.lastrowid, "name": name}


@app.get("/api/zones")
def zones(device: str = ""):
    with db() as conn:
        return {"zones": active_zones(conn, device or None)}


@app.post("/api/zones")
def add_zones(z: ZonesIn):
    now = now_iso()
    added, rejected = [], []
    with db() as conn:
        epoch = current_epoch(conn, z.device_id)
        for box in z.boxes:
            merged = list(box.bbox)
            sources = 1
            absorbed = []
            changed = True
            while changed:
                changed = False
                for row in conn.execute(
                    "SELECT * FROM exclusion_zones"
                    " WHERE device_id=? AND category=? AND epoch=?",
                    (z.device_id, box.category, epoch),
                ).fetchall():
                    zr = [row["x"], row["y"], row["w"], row["h"]]
                    if row["id"] not in [a["id"] for a in absorbed] \
                            and _intersects(merged, zr):
                        merged = _union(merged, zr)
                        sources += row["source_count"]
                        absorbed.append(dict(row))
                        changed = True
            area = merged[2] * merged[3]
            if area > MAX_ZONE_AREA_FRAC and not z.confirm:
                # refuse silent growth past the cap; client must confirm
                rejected.append({
                    "category": box.category, "bbox": box.bbox,
                    "merged_bbox": merged, "merged_area": round(area, 3),
                })
                continue
            for a in absorbed:
                conn.execute("DELETE FROM exclusion_zones WHERE id=?", (a["id"],))
            conn.execute(
                "INSERT INTO exclusion_zones"
                " (device_id, epoch, category, x, y, w, h, source_count,"
                "  created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (z.device_id, epoch, box.category, *merged, sources, now, now),
            )
            log_zone(conn, z.device_id, "merge" if absorbed else "add", {
                "epoch": epoch, "category": box.category, "box": box.bbox,
                "absorbed": [
                    {k: a[k] for k in ("id", "x", "y", "w", "h")} for a in absorbed
                ],
                "result": merged, "area": round(area, 3),
                "confirmed_oversize": area > MAX_ZONE_AREA_FRAC,
            })
            added.append({"category": box.category, "bbox": merged})
        result = active_zones(conn, z.device_id)
    return {"ok": True, "added": added, "rejected": rejected, "zones": result}


@app.delete("/api/zones/{zone_id}")
def delete_zone(zone_id: int):
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM exclusion_zones WHERE id=?", (zone_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404)
        conn.execute("DELETE FROM exclusion_zones WHERE id=?", (zone_id,))
        log_zone(conn, row["device_id"], "delete",
                 {k: row[k] for k in ("id", "epoch", "category", "x", "y", "w", "h")})
    return {"ok": True}


@app.post("/api/epoch")
def bump_epoch(e: EpochIn):
    """'I moved this camera': deactivate its zone set by starting a new epoch."""
    with db() as conn:
        old = current_epoch(conn, e.device_id)
        n_zones = conn.execute(
            "SELECT COUNT(*) FROM exclusion_zones WHERE device_id=? AND epoch=?",
            (e.device_id, old),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO camera_epochs (device_id, epoch, reason, created_at)"
            " VALUES (?,?,?,?)",
            (e.device_id, old + 1, e.reason, now_iso()),
        )
        log_zone(conn, e.device_id, "epoch_bump",
                 {"from": old, "to": old + 1, "reason": e.reason,
                  "zones_deactivated": n_zones})
    return {"ok": True, "epoch": old + 1, "zones_deactivated": n_zones}


@app.get("/api/suppressed")
def suppressed(device: str = "", since: str = "", until: str = ""):
    """What is exclusion dropping? Counts detections whose center falls in an
    ACTIVE zone, over images captured in [since, until] (ISO date prefixes)."""
    with db() as conn:
        zones_all = active_zones(conn, device or None)
    by_dev = {}
    for z in zones_all:
        by_dev.setdefault(z["device_id"], []).append(z)
    total, by_cat, by_month = 0, {}, {}
    for im in all_images().values():
        if device and im["device_id"] != device:
            continue
        cap = im["captured_at"] or ""
        if since and cap < since:
            continue
        if until and cap > until + "￿":
            continue
        dev_zones = by_dev.get(im["device_id"], [])
        if not dev_zones:
            continue
        for d in im["detections"]:
            if _excluded(d, dev_zones):
                total += 1
                by_cat[d["category"]] = by_cat.get(d["category"], 0) + 1
                mo = cap[:7]
                by_month[mo] = by_month.get(mo, 0) + 1
    return {"total": total, "by_category": by_cat,
            "by_month": dict(sorted(by_month.items()))}


@app.get("/api/queue")
def queue(status: str = "unreviewed", device: str = "", sort: str = "conf",
          since: str = ""):
    # since: local ISO date (YYYY-MM-DD); captures before it are dropped up front
    if since:
        try:
            since = datetime.strptime(since, "%Y-%m-%d").date().isoformat()
        except ValueError:
            raise HTTPException(400, f"since must be YYYY-MM-DD, got {since!r}")
    with db() as conn:
        reviewed = latest_reviews(conn)
        zones_all = active_zones(conn)
        people = {p["name"] for p in list_people(conn)}
    by_dev = {}
    for z in zones_all:
        by_dev.setdefault(z["device_id"], []).append(z)
    items = []
    for im in all_images().values():
        if device and im["device_id"] != device:
            continue
        if since and (im["captured_at"] or "")[:10] < since:
            continue
        r = reviewed.get(im["asset_id"])
        if status == "unreviewed" and r:
            continue
        if status == "reviewed" and not r:
            continue
        if status == "people":
            # person captures not yet named: the detector saw a person or the
            # review says person, and the verdict names no one from `people`
            has_person = (any(d["category"] == "2" for d in im["detections"])
                          or (r is not None and "person" in json.loads(r["tags"])))
            named = r is not None and people & set(individual_names(r["individual"]))
            if not has_person or named:
                continue
        item = dict(im)
        dev_zones = by_dev.get(im["device_id"], [])
        dets = [dict(d, excluded=_excluded(d, dev_zones)) for d in im["detections"]]
        item["detections"] = dets
        item["species"] = im.get("pipeline_species")
        item.pop("pipeline_species", None)
        item["md_max_conf_eff"] = max(
            (d["conf"] for d in dets if not d["excluded"]), default=0.0
        )
        item["review"] = (
            {"tags": json.loads(r["tags"]), "counts": json.loads(r["counts"]),
             "individual": r["individual"],
             "individual_confidence": r["individual_confidence"],
             "sex": r["sex"],
             "notes": r["notes"], "reviewed_at": r["reviewed_at"]} if r else None
        )
        items.append(item)
    if sort == "conf":
        items.sort(key=lambda i: -i["md_max_conf_eff"])
    elif sort == "time_asc":
        items.sort(key=lambda i: i["captured_at"] or "")
    else:
        items.sort(key=lambda i: i["captured_at"] or "", reverse=True)
    return {"count": len(items), "items": items}


def _keepers_call(method, path, body=None):
    """One hoseserv Keepers call through the fetchers' config loader. Raises
    HTTPException 502 when the config is missing or hoseserv fails, so the
    review page can say the star was not saved."""
    try:
        from fetchers import common
        cfg = common.load_config()
    except Exception as e:
        raise HTTPException(502, "star not saved") from e
    key = hoseserv.api_key(cfg)
    if not key:
        raise HTTPException(502, "star not saved")
    resp = hoseserv.request(method, hoseserv.base_url(cfg) + path, key,
                            json=body, timeout=5, label="hoseserv keepers")
    if resp is None:
        raise HTTPException(502, "star not saved")
    try:
        return resp.json()
    except Exception as e:
        raise HTTPException(502, "star not saved") from e


@app.get("/api/keepers")
def keeper_assets():
    data = _keepers_call("GET", "/api/v1/keepers/ids")
    return {"ok": True, "assets": data.get("assets", [])}


@app.put("/api/keepers/{asset_id}")
def star_capture(asset_id: str):
    im = all_images().get(asset_id)
    if not im:
        raise HTTPException(404, f"unknown asset {asset_id}")
    _keepers_call("PUT", f"/api/v1/keepers/capture/{asset_id}",
                  {"station": im.get("station"), "captured_at": im.get("captured_at")})
    return {"ok": True, "starred": True}


@app.delete("/api/keepers/{asset_id}")
def unstar_capture(asset_id: str):
    if asset_id not in all_images():
        raise HTTPException(404, f"unknown asset {asset_id}")
    _keepers_call("DELETE", f"/api/v1/keepers/capture/{asset_id}")
    return {"ok": True, "starred": False}


@app.get("/api/stats")
def stats():
    with db() as conn:
        reviewed = latest_reviews(conn)
    per_tag, individuals = {}, {}
    for r in reviewed.values():
        counts = json.loads(r["counts"])
        for t in json.loads(r["tags"]):
            per_tag[t] = per_tag.get(t, 0) + 1
            individuals[t] = individuals.get(t, 0) + counts.get(t, 1)
    return {
        "total": len(all_images()),
        "reviewed": len(reviewed),
        "unreviewed": len(all_images()) - len(reviewed),
        "per_tag": dict(sorted(per_tag.items(), key=lambda kv: -kv[1])),
        "individuals": dict(sorted(individuals.items(), key=lambda kv: -kv[1])),
    }


@app.post("/api/review")
def review(r: ReviewIn):
    im = all_images().get(r.asset_id)
    if not im:
        raise HTTPException(404, f"unknown asset {r.asset_id}")
    if not r.tags:
        raise HTTPException(400, "at least one tag required")
    counts = {t: c for t, c in r.counts.items() if c > 1}
    if bad := set(counts) - set(r.tags):
        raise HTTPException(400, f"counts for untagged: {sorted(bad)}")
    if r.individual and not r.individual_confidence:
        raise HTTPException(400, "individual_confidence required when naming "
                                 "an individual (a wrong name is worse than "
                                 "no name)")
    with db() as conn:
        known = ({i["name"] for i in wildlife_individuals()}
                 | {p["name"] for p in list_people(conn)})
        if unknown := [n for n in individual_names(r.individual) if n not in known]:
            raise HTTPException(400, f"unknown individual(s): {unknown}")
        conn.execute(
            "INSERT INTO reviews (asset_id, basename, image, device_id, captured_at,"
            " tags, counts, individual, individual_confidence, sex, notes,"
            " md_max_conf, reviewed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (im["asset_id"], im["basename"], im["image"], im["device_id"],
             im["captured_at"],
             json.dumps(sorted(r.tags)), json.dumps(counts), r.individual,
             r.individual_confidence, r.sex, r.notes.strip(),
             im["md_max_conf"], now_iso()),
        )
    return {"ok": True}


@app.post("/api/sync-wildlife")
def sync_wildlife():
    """On-demand reviews → wildlife-log sync: the same scripts the 02:30
    nightly runs (sync, weather, encounters), so a fresh review session can
    land in the log without waiting for tonight."""
    repo = Path(__file__).parent
    py = repo / ".venv/bin/python"
    output = []
    for script, fatal in (("sync_wildlife_log.py", True),
                          ("weather_backfill.py", False),
                          ("build_encounters.py", False)):
        args = [str(py), str(repo / "scripts" / script)]
        if script == "build_encounters.py":
            args += ["--gap-min", "90"]
        r = subprocess.run(args, capture_output=True, text=True,
                           timeout=300, cwd=str(repo))
        if r.returncode != 0:
            if fatal:
                raise HTTPException(500, f"{script}: {r.stderr.strip()[-300:]}")
            output.append(f"{script}: failed (non-fatal)")
            continue
        output.append(r.stdout.strip())
    return {"ok": True, "output": output}


@app.get("/health")
def health() -> JSONResponse:
    """Liveness for hoseserv's stack panel. A 200 means the review DB (tags.db)
    opens read-only and its reviews can be read, not just that the static UI is
    served. queue_depth is the number of distinct captures with no review
    (captures minus reviewed, by asset_id; captures holds one row per capture
    per run, so it is de-duplicated). A missing detections DB is a queue of 0,
    the same empty state pipeline_images() reports. Any sqlite/OS error on
    either DB is a 503. Deliberately not all_images(): that globs the assets
    directory for every capture."""
    where = "tags.db"
    try:
        conn = fsio.connect_ro(DB_PATH, row_factory=True)
        try:
            reviewed = set(latest_reviews(conn))
        finally:
            conn.close()
        captures: set[str] = set()
        if DETECTIONS_DB.exists():
            where = "detections.db"
            conn = fsio.connect_ro(DETECTIONS_DB)
            try:
                captures = {r[0] for r in conn.execute(
                    "SELECT DISTINCT asset_id FROM captures")}
            finally:
                conn.close()
    except (sqlite3.Error, OSError) as e:
        return JSONResponse(status_code=503,
                            content={"ok": False, "error": f"{where}: {e}"})
    return JSONResponse({"ok": True, "queue_depth": len(captures - reviewed)})


# --- how often the AI was right (read by hoseserv's Camera Review page) -------
REPORT_RECENT_DAYS = 90
REPORT_TTL_S = 300
REPORT_THIN_BELOW = 30      # a species named fewer times than this is a thin sample
REPORT_MIXUPS = 8
_report_cache = {"at": 0.0, "value": None}


def _has_table(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def _report_rows():
    """(run_id, captures, detections by asset, latest reviews, active zones),
    read-only. The run is `nightly`, or the last one to finish when there is
    none. A database that is missing or has no tables yet reads as no rows; one
    that can't be read raises, so a locked file is never reported as zeros."""
    run_id, caps, dets, reviewed, zones_all = "nightly", {}, {}, {}, []
    if DETECTIONS_DB.exists():
        with contextlib.closing(fsio.connect_ro(DETECTIONS_DB, row_factory=True)) as conn:
            if _has_table(conn, "runs"):
                row = conn.execute(
                    "SELECT run_id FROM runs WHERE run_id='nightly' OR finished_at IS NOT NULL "
                    "ORDER BY run_id='nightly' DESC, finished_at DESC LIMIT 1").fetchone()
                run_id = row["run_id"] if row else run_id
                caps = {r["asset_id"]: r for r in conn.execute(
                    "SELECT * FROM captures WHERE run_id=?", (run_id,))}
                for d in conn.execute("SELECT * FROM detections WHERE run_id=?", (run_id,)):
                    dets.setdefault(d["asset_id"], []).append(d)
    if DB_PATH.exists():
        with contextlib.closing(fsio.connect_ro(DB_PATH, row_factory=True)) as conn:
            if _has_table(conn, "reviews"):
                reviewed = latest_reviews(conn)
                zones_all = active_zones(conn)
    return run_id, caps, dets, reviewed, zones_all


def _outside_zones(asset_id: str, rows: list, by_dev: dict) -> list:
    """The capture's detections the review queue does not mark excluded."""
    dev_zones = by_dev.get(zone_rule.device_for(asset_id.split(":", 1)[1], SIDECARS), [])
    return [d for d in rows if not _excluded(
        {"bbox": [d["bbox_x"], d["bbox_y"], d["bbox_w"], d["bbox_h"]],
         "category": d["detector_class"]}, dev_zones)]


def _report_window(run_id: str, caps: dict, dets: dict, reviews: list) -> dict:
    """One window's scorecard. `reviews` holds only verdicts on `caps`."""
    score = review_scoring.score_against_pipeline(
        run_id, captures=caps, detections=dets, reviews=reviews, unjoinable=0)
    cov, det, cls = score["coverage"], score["detector"], score["classifier"]
    species = [{"tag": tag, "said": v["tp"] + v["fp"], "said_right": v["tp"],
                "actual": v["tp"] + v["fn"], "found": v["tp"],
                "thin": v["tp"] + v["fp"] < REPORT_THIN_BELOW}
               for tag, v in cls["per_taxon"].items()]
    return {
        "coverage": {"captures": len(caps), "reviewed": len(reviews),
                     "scored": cov["scored"], "unsure": cov["excluded_unsure"]},
        "detector": {"fired": det["tp"] + det["fp"], "fired_on_empty": det["fp"],
                     "empty_total": det["fp"] + det["tn"], "missed": det["fn"]},
        "species": sorted(species, key=lambda s: (-s["said"], s["tag"])),
        "mixups": [{"said": c["pipeline"], "was": c["human"], "n": c["n"]}
                   for c in cls["confusion"][:REPORT_MIXUPS]],
    }


@app.get("/api/report")
def report():
    """How often the detector and classifier agreed with the review verdicts,
    over all captures of the latest run and those of the last 90 days. Leaves
    out detections inside exclusion zones, as the queue does; `hoseid score`
    does not. Cached for REPORT_TTL_S. hoseserv's Camera Review page reads it:
    renaming a key here breaks that panel silently."""
    now = time.monotonic()
    if _report_cache["value"] is not None and now - _report_cache["at"] < REPORT_TTL_S:
        return _report_cache["value"]
    run_id, caps, dets, reviewed, zones_all = _report_rows()
    reviews = [review_scoring._row_to_review(r) for a, r in reviewed.items() if a in caps]
    if zones_all:
        by_dev = {}
        for z in zones_all:
            by_dev.setdefault(z["device_id"], []).append(z)
        # only reviewed captures are scored, so only their sidecars are read
        dets = {rv.asset_id: _outside_zones(rv.asset_id, dets.get(rv.asset_id, []), by_dev)
                for rv in reviews}
    cutoff = datetime.now(timezone.utc) - timedelta(days=REPORT_RECENT_DAYS)
    recent = {a: c for a, c in caps.items()
              if datetime.fromisoformat(c["capture_time"]).astimezone(timezone.utc) >= cutoff}
    value = {
        "run_id": run_id, "generated_at": now_iso(), "recent_days": REPORT_RECENT_DAYS,
        "windows": {
            "all": _report_window(run_id, caps, dets, reviews),
            "recent": _report_window(run_id, recent, dets,
                                     [rv for rv in reviews if rv.asset_id in recent]),
        },
    }
    _report_cache.update(at=now, value=value)
    return value


@app.get("/images/{rel:path}")
def image(rel: str):
    path = (ASSETS / rel).resolve()
    if not path.is_relative_to(ASSETS) or not path.is_file():
        raise HTTPException(404)
    return FileResponse(path)


app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
