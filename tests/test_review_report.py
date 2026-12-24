"""GET /api/report: the review verdicts' score of the latest run, as hoseserv's
Camera Review page reads it."""
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import app
from hoseid import fsio, paths, reviews

MIGRATIONS = sorted((Path(__file__).resolve().parents[1] / "migrations" / "detections").glob("*.sql"))
ZERO = {"coverage": {"captures": 0, "reviewed": 0, "scored": 0, "unsure": 0},
        "detector": {"fired": 0, "fired_on_empty": 0, "empty_total": 0, "missed": 0},
        "species": [], "mixups": []}


def aid(c):
    return "sha256:" + c * 64


class Store:
    """A temporary detections.db and tags.db, with app's constants on them."""

    def __init__(self, root):
        self.det = root / "detections.db"
        self.tags = root / "tags.db"
        self.sidecars = root / "sidecars"
        self.n = 0

    def create(self):
        with sqlite3.connect(self.det) as conn:
            for f in MIGRATIONS:
                conn.executescript(f.read_text())
        app.init_db()
        return self

    def run(self, run_id="nightly", finished=None):
        with sqlite3.connect(self.det) as conn:
            conn.execute("INSERT INTO runs (run_id, started_at, finished_at, detector_model,"
                         " detector_version, detector_threshold) VALUES (?,'2026-01-01',?,'md','1',0.1)",
                         (run_id, finished))

    def capture(self, c, taxon=None, *, cls="animal", days=1, run_id="nightly", device=None):
        """A capture `days` old; one detection when `taxon` or a non-animal `cls` is given."""
        when = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        with sqlite3.connect(self.det) as conn:
            conn.execute("INSERT INTO captures (asset_id, run_id, station, capture_time)"
                         " VALUES (?,?,'S',?)", (aid(c), run_id, when))
        if taxon or cls != "animal":
            self.detection(c, taxon, cls=cls, run_id=run_id)
        if device:
            p = self.sidecars / (c * 2) / (c * 2) / f"{c * 64}.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"device_id": device}))

    def detection(self, c, taxon, *, cls="animal", run_id="nightly", x=0.1):
        self.n += 1
        with sqlite3.connect(self.det) as conn:
            conn.execute("INSERT INTO detections (detection_id, asset_id, run_id, bbox_x, bbox_y,"
                         " bbox_w, bbox_h, detector_class, detector_confidence, taxon)"
                         " VALUES (?,?,?,?,.1,.1,.1,?,.9,?)",
                         (f"d{self.n}", aid(c), run_id, x, cls, taxon))

    def review(self, c, *tags):
        with sqlite3.connect(self.tags) as conn:
            conn.execute("INSERT INTO reviews (asset_id, basename, image, tags, reviewed_at)"
                         " VALUES (?,?,?,?,'2026-01-02T00:00:00Z')",
                         (aid(c), c, c, json.dumps(tags)))

    def zone(self, device, x=0.0, w=0.5, category="1"):
        with sqlite3.connect(self.tags) as conn:
            conn.execute("INSERT INTO exclusion_zones (device_id, category, x, y, w, h,"
                         " created_at, updated_at) VALUES (?,?,?,0,?,1,'','')",
                         (device, category, x, w))


@pytest.fixture
def paths_only(tmp_path, monkeypatch):
    s = Store(tmp_path)
    monkeypatch.setattr(app, "DETECTIONS_DB", s.det)
    monkeypatch.setattr(app, "DB_PATH", s.tags)
    monkeypatch.setattr(app, "SIDECARS", s.sidecars)
    monkeypatch.setattr(app, "_report_cache", {"at": 0.0, "value": None})
    return s


@pytest.fixture
def store(paths_only):
    return paths_only.create()


def seed(s):
    s.run()
    s.capture("a", "blacktail")
    s.review("a", "deer")                       # right
    s.capture("b", "black_bear", days=200)
    s.review("b", "deer")                       # called bear, was deer; old
    s.capture("c", "blacktail")
    s.review("c", "empty")                      # fired on nothing
    s.capture("d")
    s.review("d", "empty")                      # empty and quiet
    s.capture("e", "blacktail")
    s.review("e", "unsure")
    s.capture("f")                              # never reviewed


def test_counts_for_each_window(store):
    seed(store)
    r = app.report()
    assert (r["run_id"], r["recent_days"]) == ("nightly", 90)
    assert datetime.fromisoformat(r["generated_at"]).utcoffset() == timedelta(0)
    assert r["windows"]["all"] == {
        "coverage": {"captures": 6, "reviewed": 5, "scored": 4, "unsure": 1},
        "detector": {"fired": 3, "fired_on_empty": 1, "empty_total": 2, "missed": 0},
        "species": [
            {"tag": "bear", "said": 1, "said_right": 0, "actual": 0, "found": 0, "thin": True},
            {"tag": "deer", "said": 1, "said_right": 1, "actual": 2, "found": 1, "thin": True}],
        "mixups": [{"said": "bear", "was": "deer", "n": 1}]}
    assert r["windows"]["recent"] == {
        "coverage": {"captures": 5, "reviewed": 4, "scored": 3, "unsure": 1},
        "detector": {"fired": 2, "fired_on_empty": 1, "empty_total": 2, "missed": 0},
        "species": [
            {"tag": "deer", "said": 1, "said_right": 1, "actual": 1, "found": 1, "thin": True}],
        "mixups": []}


def test_the_databases_are_not_written(store):
    seed(store)
    before = store.det.read_bytes(), store.tags.read_bytes()
    app.report()
    assert (store.det.read_bytes(), store.tags.read_bytes()) == before


def test_detections_inside_a_zone_are_left_out(store):
    store.run()
    store.zone("dev1")
    store.capture("a", "blacktail", device="dev1")
    store.review("a", "empty")                  # masked: not a false alarm
    store.capture("b", "blacktail", device="dev2")
    store.review("b", "empty")                  # another camera: still counts
    store.capture("c", "black_bear", device="dev1")
    store.detection("c", "blacktail", x=0.8)
    store.review("c", "deer")                   # only the bear box is masked
    store.capture("d", cls="vehicle", device="dev1")
    store.review("d", "vehicle")                # the zone masks animals only
    w = app.report()["windows"]["all"]
    assert w["detector"] == {"fired": 3, "fired_on_empty": 1, "empty_total": 2, "missed": 0}
    assert [(s["tag"], s["said"], s["said_right"]) for s in w["species"]] == [
        ("deer", 1, 1), ("vehicle", 1, 1)]


def test_a_re_reviewed_capture_counts_once_with_its_newest_verdict(store):
    store.run()
    store.capture("a", "blacktail")
    store.review("a", "deer")
    store.review("a", "empty")
    w = app.report()["windows"]["all"]
    assert w["coverage"] == {"captures": 1, "reviewed": 1, "scored": 1, "unsure": 0}
    assert w["detector"]["fired_on_empty"] == 1 and w["species"] == []


def test_reviews_of_captures_outside_the_run_are_not_coverage(store):
    store.run()
    store.capture("a", "blacktail")
    store.review("a", "deer")
    store.review("b", "deer")
    store.review("c", "unsure")
    assert app.report()["windows"]["all"]["coverage"] == {
        "captures": 1, "reviewed": 1, "scored": 1, "unsure": 0}


def test_without_nightly_the_last_finished_run_is_scored(store):
    store.run("newer", finished="2026-02-02")
    store.run("older", finished="2026-01-02")
    store.run("unfinished")
    store.capture("a", "blacktail", run_id="newer")
    r = app.report()
    assert r["run_id"] == "newer" and r["windows"]["all"]["coverage"]["captures"] == 1


def test_nightly_wins_over_a_later_run(store):
    store.run("experiment", finished="2026-02-02")
    store.run("nightly")
    assert app.report()["run_id"] == "nightly"


@pytest.mark.parametrize("state", ["missing", "zero-byte", "no rows"])
def test_missing_or_empty_databases_give_zeros(paths_only, state):
    if state == "zero-byte":
        paths_only.det.touch()
        paths_only.tags.touch()
    elif state == "no rows":
        paths_only.create()
    assert app.report()["windows"] == {"all": ZERO, "recent": ZERO}
    if state == "missing":
        assert not paths_only.det.exists() and not paths_only.tags.exists()


def test_an_unreadable_database_is_an_error_not_zeros(store):
    store.det.write_bytes(b"not a sqlite database" * 100)
    with pytest.raises(sqlite3.DatabaseError):
        app.report()
    assert app._report_cache["value"] is None


def test_the_result_is_cached_for_five_minutes(store, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(app.time, "monotonic", lambda: clock[0])
    store.run()
    first = app.report()
    store.capture("a", "blacktail")
    clock[0] += 299
    assert app.report() is first
    clock[0] += 2
    assert app.report()["windows"]["all"]["coverage"]["captures"] == 1


def test_connections_are_closed(store, monkeypatch):
    opened = []
    real = fsio.connect_ro
    monkeypatch.setattr(app.fsio, "connect_ro",
                        lambda *a, **k: opened.append(real(*a, **k)) or opened[-1])
    app.report()
    assert len(opened) == 2
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


def _score(monkeypatch, per_taxon, confusion=()):
    monkeypatch.setattr(app.review_scoring, "score_against_pipeline", lambda *a, **k: {
        "detector": {"tp": 0, "fp": 0, "fn": 0, "tn": 0},
        "coverage": {"scored": 0, "excluded_unsure": 0},
        "classifier": {"per_taxon": per_taxon, "confusion": list(confusion)}})
    return app._report_window("nightly", {}, {}, [])


def test_thin_is_fewer_than_30_calls(monkeypatch):
    w = _score(monkeypatch, {"deer": {"tp": 29, "fp": 0, "fn": 5},
                             "bear": {"tp": 1, "fp": 29, "fn": 0}})
    assert [(s["tag"], s["said"], s["thin"]) for s in w["species"]] == [
        ("bear", 30, False), ("deer", 29, True)]


def test_mixups_stop_at_eight(monkeypatch):
    confusion = [{"pipeline": f"p{i}", "human": "deer", "n": 10 - i} for i in range(10)]
    assert _score(monkeypatch, {}, confusion)["mixups"] == [
        {"said": f"p{i}", "was": "deer", "n": 10 - i} for i in range(8)]


def test_injected_rows_score_the_same_as_the_command_line(store, monkeypatch):
    """`hoseid score` loads through HOSEID_ROOT; the same rows passed in agree."""
    seed(store)
    root = store.det.parent / "root"
    monkeypatch.setenv("HOSEID_ROOT", str(root))
    paths.ensure_layout()
    for src, dest in ((store.det, paths.detections_db()), (store.tags, paths.tags_db())):
        dest.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(src) as a, sqlite3.connect(dest) as b:
            a.backup(b)
    # the numbered migrations are already in the copy
    with sqlite3.connect(paths.detections_db()) as conn:
        conn.execute(f"PRAGMA user_version = {len(MIGRATIONS)}")
    loaded = reviews.score_against_pipeline("nightly")
    caps, dets = reviews._capture_rows("nightly")
    monkeypatch.setattr(reviews, "db", None)    # injected rows open no database
    with fsio.connect_ro(store.tags, row_factory=True) as conn:
        latest = [reviews._row_to_review(r) for r in conn.execute(reviews._LATEST)]
    assert loaded["detector"]["tp"] == 2 and loaded["coverage"]["excluded_unsure"] == 1
    assert reviews.score_against_pipeline("nightly", captures=caps, detections=dets,
                                          reviews=latest, unjoinable=0) == loaded


def test_injected_rows_must_come_together():
    with pytest.raises(ValueError, match="given together"):
        reviews.score_against_pipeline("nightly", captures={})
