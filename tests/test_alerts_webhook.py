"""fetchers.alerts: detections are forwarded to the hoseflow webhook
(policy lives there), exclusion zones still apply here, and a failing
webhook raises one operator alert instead of silently dropping pages."""
import contextlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
import requests
import urllib3

from fetchers import alerts, common
from fetchers.common import State


@pytest.fixture
def det_db(tmp_path, monkeypatch):
    path = tmp_path / "detections.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE captures (asset_id TEXT, run_id TEXT, station TEXT,
                               capture_time TEXT, media_type TEXT);
        CREATE TABLE detections (detection_id TEXT, asset_id TEXT, run_id TEXT,
            bbox_x REAL, bbox_y REAL, bbox_w REAL, bbox_h REAL, detector_class TEXT,
            detector_confidence REAL, taxon TEXT, crop_path TEXT,
            taxon_confidence REAL, taxon_raw TEXT, buck_prob REAL);
    """)
    # 2026-10-26T12:50Z = 05:50 PDT: a pre-dawn capture
    conn.execute("INSERT INTO captures VALUES ('sha256:aa11', 'nightly', 'Bench', "
                 "'2026-10-26T12:50:00+00:00', 'video')")
    conn.executemany("INSERT INTO detections VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
        ("d1", "sha256:aa11", "nightly", .1, .1, .2, .4, "animal", .93, "mountain_lion", None,
         .3024, "u;mammalia;carnivora;felidae;puma;concolor;puma", None),
        ("d2", "sha256:aa11", "nightly", .8, .8, .1, .1, "animal", .40, "blacktail", None, None,
         None, None),
    ])
    conn.commit()
    conn.close()
    monkeypatch.setattr(alerts, "DETECTIONS_DB", path)
    monkeypatch.setattr(alerts, "TAGS_DB", tmp_path / "no-tags.db")
    monkeypatch.setattr(alerts, "_device_for", lambda digest: "cam1")
    monkeypatch.setattr(alerts, "_alert_image", lambda det, digest: None)
    monkeypatch.setattr(alerts, "SEX_CURRENT", tmp_path / "no-sex-model")
    return path


class Webhook:
    """Stands in for hoseserv: records posts; lion events report a sent notification."""

    def __init__(self):
        self.calls = []
        self.fail = False

    def post(self, url, json=None, headers=None, **kw):
        self.calls.append({"url": url, "json": json, "headers": headers})
        if self.fail:
            raise ConnectionError("hoseserv down")
        sent = json["taxon"] == "mountain_lion"
        body = {"fired": sent, "results": {"lion": {
            "wildlife-notify.send": "notification:sent:ch:p5"}} if sent else {}}

        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return body
        return Resp()


@pytest.fixture
def webhook(monkeypatch):
    wh = Webhook()
    monkeypatch.setattr(alerts.requests, "post", wh.post)
    return wh


@pytest.fixture
def operator(monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "notify", lambda cfg, msg, title="": sent.append((title, msg)))
    return sent


CFG = {"alerts": {"hoseflow_api_key": "k"}}


def test_every_detection_forwarded_with_event_fields(det_db, webhook, operator, tmp_path):
    n = alerts.check_and_alert(CFG, State(tmp_path / "s.json"), ["sha256:aa11"])
    assert n == 1  # one notification:sent in the results
    assert [c["json"]["taxon"] for c in webhook.calls] == ["mountain_lion", "blacktail"]
    lion = webhook.calls[0]["json"]
    assert webhook.calls[0]["url"] == alerts.DEFAULT_WEBHOOK
    assert webhook.calls[0]["headers"] == {"X-Api-Key": "k"}
    assert lion["station"] == "Bench"
    assert lion["label"] == "mountain lion"
    assert lion["confidence_pct"] == "93%"
    assert lion["reason"] == "mountain_lion"
    assert (lion["capture_hhmm"], lion["capture_hour"]) == ("05:50", 5)
    assert lion["video_suffix"] == " [VIDEO]"
    assert (lion["taxon_confidence"], lion["taxon_confidence_pct"]) == (0.3024, "30%")
    assert lion["species_guess"] == "puma"
    assert lion["box_area"] == 0.08
    deer = webhook.calls[1]["json"]
    assert (deer["taxon_confidence"], deer["taxon_confidence_pct"], deer["species_guess"]) == (None, "", "")
    assert lion["sex_guess"] == deer["sex_guess"] == ""  # no buck/doe model, no score
    assert "buck_prob" not in deer  # only the guess goes out, never the raw score
    assert operator == []


def _sex_model(tmp_path, monkeypatch, threshold):
    run = tmp_path / "sex/runs/2026-11-01"
    run.mkdir(parents=True)
    (run / "metrics.json").write_text(json.dumps({"threshold": threshold}))
    (tmp_path / "sex/current").symlink_to("runs/2026-11-01")
    monkeypatch.setattr(alerts, "SEX_CURRENT", tmp_path / "sex/current")


def _add_deer(det_db, rows):
    conn = sqlite3.connect(det_db)
    conn.executemany("UPDATE detections SET buck_prob=? WHERE detection_id=?", rows)
    conn.commit()
    conn.close()


@pytest.mark.parametrize("probs, guess", [
    ({"d2": 0.002}, "buck"),       # at/above the model's stored threshold
    ({"d2": 0.0005}, "doe"),
    # a second, fainter deer crop in the same capture: max over crops still says buck
    ({"d2": 0.0005, "d3": 0.003}, "buck"),
])
def test_sex_guess_for_blacktail_only(det_db, webhook, operator, tmp_path, monkeypatch,
                                      probs, guess):
    _sex_model(tmp_path, monkeypatch, 0.001)
    conn = sqlite3.connect(det_db)
    conn.execute("INSERT INTO detections VALUES ('d3', 'sha256:aa11', 'nightly', .5, .5, .1, .1, "
                 "'animal', .5, 'blacktail', NULL, NULL, NULL, NULL)")
    # a lion row with a stray score must not leak into the capture max or its own event
    conn.execute("UPDATE detections SET buck_prob=0.9 WHERE detection_id='d1'")
    conn.commit()
    conn.close()
    _add_deer(det_db, [(p, d) for d, p in probs.items()])
    alerts.check_and_alert(CFG, State(tmp_path / "s.json"), ["sha256:aa11"])
    events = {c["json"]["taxon"]: c["json"] for c in webhook.calls}
    deer = [c["json"] for c in webhook.calls if c["json"]["taxon"] == "blacktail"]
    assert [e["sex_guess"] for e in deer] == [guess, guess]  # capture-level, on every deer crop
    assert events["mountain_lion"]["sex_guess"] == ""


def test_scored_deer_without_model_has_no_guess(det_db, webhook, operator, tmp_path):
    _add_deer(det_db, [(0.9, "d2")])
    alerts.check_and_alert(CFG, State(tmp_path / "s.json"), ["sha256:aa11"])
    assert [c["json"]["sex_guess"] for c in webhook.calls] == ["", ""]


def test_db_without_buck_prob_column_still_alerts(tmp_path, webhook, operator, monkeypatch):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE captures (asset_id TEXT, run_id TEXT, station TEXT,
                               capture_time TEXT, media_type TEXT);
        CREATE TABLE detections (detection_id TEXT, asset_id TEXT, run_id TEXT,
            bbox_x REAL, bbox_y REAL, bbox_w REAL, bbox_h REAL, detector_class TEXT,
            detector_confidence REAL, taxon TEXT, crop_path TEXT,
            taxon_confidence REAL, taxon_raw TEXT);
        INSERT INTO captures VALUES ('sha256:bb', 'nightly', 'Bench', '2026-10-26T12:50:00+00:00',
                                     'image');
        INSERT INTO detections VALUES ('d1', 'sha256:bb', 'nightly', .1, .1, .1, .1, 'animal',
                                       .9, 'blacktail', NULL, NULL, NULL);
    """)
    conn.close()
    monkeypatch.setattr(alerts, "DETECTIONS_DB", path)
    monkeypatch.setattr(alerts, "TAGS_DB", tmp_path / "no-tags.db")
    monkeypatch.setattr(alerts, "_device_for", lambda digest: "cam1")
    monkeypatch.setattr(alerts, "_alert_image", lambda det, digest: None)
    _sex_model(tmp_path, monkeypatch, 0.001)
    alerts.check_and_alert(CFG, State(tmp_path / "s.json"), ["sha256:bb"])
    assert [c["json"]["sex_guess"] for c in webhook.calls] == [""]


def test_buck_threshold_follows_current(tmp_path, monkeypatch):
    _sex_model(tmp_path, monkeypatch, 0.001)
    assert alerts.buck_threshold() == 0.001
    run2 = tmp_path / "sex/runs/2026-12-01"
    run2.mkdir()
    (run2 / "metrics.json").write_text(json.dumps({"threshold": 0.02}))
    (tmp_path / "sex/current").unlink()
    (tmp_path / "sex/current").symlink_to("runs/2026-12-01")
    assert alerts.buck_threshold() == 0.02  # a promotion or rewind needs no daemon restart


def test_sex_step_failure_does_not_fail_the_pipeline(tmp_path, monkeypatch):
    """detect + classify succeed, the buck/doe step crashes or hangs: still True
    (alerts go out without a sex guess), and it was logged."""
    import subprocess

    monkeypatch.setattr(alerts, "PIPELINE_LOCK", tmp_path / ".lock")
    logged = []
    monkeypatch.setattr(alerts, "log", logged.append)
    calls = []

    class R:
        def __init__(self, rc):
            self.returncode, self.stderr = rc, b"Traceback: boom"

    def run(cmd, **kw):
        calls.append(cmd[1])
        if cmd[1].endswith("sex.py"):
            if len(calls) > 3:
                raise subprocess.TimeoutExpired(cmd, kw["timeout"])
            return R(1)
        return R(0)
    monkeypatch.setattr(alerts.subprocess, "run", run)
    assert alerts.run_pipeline_incremental() is True
    assert alerts.run_pipeline_incremental() is True
    assert [Path(c).name for c in calls] == ["detect.py", "classify.py", "sex.py"] * 2
    assert len(logged) == 2 and all("buck/doe step failed" in m for m in logged)


def test_classify_failure_skips_sex_step(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "PIPELINE_LOCK", tmp_path / ".lock")
    monkeypatch.setattr(alerts, "log", lambda m: None)
    calls = []

    class R:
        returncode, stderr = 1, b"x"
    monkeypatch.setattr(alerts.subprocess, "run", lambda cmd, **kw: calls.append(cmd[1]) or R())
    assert alerts.run_pipeline_incremental() is False
    assert len(calls) == 1


def test_exclusion_zone_detections_not_forwarded(det_db, webhook, operator, tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "_in_zone", lambda det, dev, zones: det["taxon"] == "blacktail")
    alerts.check_and_alert(CFG, State(tmp_path / "s.json"), ["sha256:aa11"])
    assert [c["json"]["taxon"] for c in webhook.calls] == ["mountain_lion"]


def test_webhook_failure_logged_not_raised_then_one_operator_alert(
        det_db, webhook, operator, tmp_path):
    webhook.fail = True
    state = State(tmp_path / "s.json")
    for _ in range(alerts.WEBHOOK_FAIL_ALERT_AFTER + 1):
        assert alerts.check_and_alert(CFG, state, ["sha256:aa11"]) == 0
    assert len(operator) == 1  # once at the threshold, not every batch
    title, msg = operator[0]
    assert "DOWN" in title and "mountain lion @ Bench" in msg

    webhook.fail = False
    alerts.check_and_alert(CFG, state, ["sha256:aa11"])
    assert operator[-1][0] == "hoseid alerts recovered"
    assert state.get("alert_webhook_failures") == 0


def test_matched_but_undelivered_counts_toward_down_alert(det_db, webhook, operator, tmp_path,
                                                          monkeypatch):
    """A rule fired but hosenotify/ntfy didn't deliver: same as the webhook failing."""
    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"fired": True, "results": {"lion": {
                "wildlife-notify.send": "error:notification_undelivered:ch:1/1:429"}}}

    monkeypatch.setattr(alerts.requests, "post", lambda *a, **k: Resp())
    state = State(tmp_path / "s.json")
    for _ in range(alerts.WEBHOOK_FAIL_ALERT_AFTER):
        assert alerts.check_and_alert(CFG, state, ["sha256:aa11"]) == 0
    assert len(operator) == 1 and "DOWN" in operator[0][0]


def _conn_error(reason):
    """requests' ConnectionError as its adapter raises it."""
    return requests.exceptions.ConnectionError(
        urllib3.exceptions.MaxRetryError(None, "/hooks/x", reason))


def _refused():
    return _conn_error(urllib3.exceptions.NewConnectionError(None, "Connection refused"))


@pytest.mark.parametrize("connect, reached", [
    (ConnectionRefusedError(61, "Connection refused"), False),
    (TimeoutError("timed out"), False),   # while connecting
    (None, True),                         # connected, then dropped: "Connection aborted"
], ids=["refused", "connect-timeout", "aborted"])
def test_never_reached_on_errors_requests_really_raises(monkeypatch, connect, reached):
    """Only the socket is faked, so this follows how requests/urllib3 wrap it."""
    import socket

    def create_connection(*a, **kw):
        if connect:
            raise connect
        ours, theirs = socket.socketpair()
        theirs.close()
        return ours
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(urllib3.util.connection, "create_connection", create_connection)
    with pytest.raises(requests.exceptions.RequestException) as e:
        requests.post("http://127.0.0.1:9/hooks/x", json={}, timeout=1)
    assert common.never_reached(e.value) is not reached


class Poster:
    """Fake requests.post. `script` is consumed one item per call: an exception
    is raised, "undelivered" and None (sent) are answered. `then` follows it."""

    def __init__(self):
        self.calls, self.script, self.then = [], [], None

    def post(self, url, json=None, **kw):
        self.calls.append((json["asset_id"], json["taxon"]))
        what = self.script.pop(0) if self.script else self.then
        if isinstance(what, Exception):
            raise what
        result = ("error:notification_undelivered:ch:1/1:429" if what == "undelivered"
                  else "notification:sent:ch:p5")

        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"fired": True, "results": {"lion": {"wildlife-notify.send": result}}}
        return Resp()


@pytest.fixture
def poster(monkeypatch):
    p = Poster()
    monkeypatch.setattr(alerts.requests, "post", p.post)
    return p


@pytest.fixture
def logged(monkeypatch):
    lines = []
    monkeypatch.setattr(alerts, "log", lines.append)
    return lines


@pytest.fixture
def pipeline(monkeypatch):
    """Stands in for detect/classify: `result` is returned, or raised."""
    class P:
        runs, result = 0, True

        def run(self):
            self.runs += 1
            if isinstance(self.result, Exception):
                raise self.result
            return self.result
    p = P()
    monkeypatch.setattr(alerts, "run_pipeline_incremental", p.run)
    return p


@pytest.fixture
def state(tmp_path):
    return State(tmp_path / "s.json")


AA = "sha256:aa11"
BB = "sha256:bb22"
BOTH = [(AA, "mountain_lion"), (AA, "blacktail")]


@pytest.fixture
def second_capture(det_db):
    conn = sqlite3.connect(det_db)
    conn.execute(f"INSERT INTO captures VALUES ('{BB}', 'nightly', 'Bench', "
                 "'2026-10-26T13:00:00+00:00', 'image')")
    conn.execute(f"INSERT INTO detections VALUES ('d9', '{BB}', 'nightly', .1, .1, .1, .1, "
                 "'animal', .9, 'black_bear', NULL, NULL, NULL, NULL)")
    conn.commit()
    conn.close()


def _hold(state, *ids, at=1000.0):
    state.set(alerts.PENDING_ALERTS_KEY, [
        {"asset_id": a, "detection_id": f"d-{a}", "queued_at": at,
         "event": {"asset_id": a, "taxon": "bear", "label": "bear", "station": "S"}}
        for a in ids])


def _held(state):
    return [e["asset_id"] for e in State(state.path).get(alerts.PENDING_ALERTS_KEY, [])]


def _unchecked(state):
    return list(State(state.path).get(alerts.PENDING_ASSETS_KEY, {}))


def test_refused_then_recovered_sends_each_event_once(det_db, poster, pipeline, operator, state):
    poster.then = _refused()
    assert alerts.process(CFG, state, [AA]) == 0
    assert poster.calls == BOTH
    held = State(state.path).get(alerts.PENDING_ALERTS_KEY)
    assert [(e["asset_id"], e["detection_id"]) for e in held] == [(AA, "d1"), (AA, "d2")]
    # what the page's "when" is templated from is kept with the event
    assert held[0]["event"]["capture_hhmm"] == "05:50"
    assert _unchecked(state) == []

    poster.then = None
    poster.calls.clear()
    reloaded = State(state.path)
    assert alerts.process(CFG, reloaded, []) == 2
    assert alerts.process(CFG, reloaded, []) == 0
    assert poster.calls == BOTH
    assert _held(state) == []
    assert pipeline.runs == 1
    assert operator == []


def test_connect_timeout_is_held(det_db, poster, operator, state):
    poster.then = requests.exceptions.ConnectTimeout("connect timed out")
    alerts.check_and_alert(CFG, state, [AA])
    assert _held(state) == [AA, AA]


MAYBE_ACTED = [
    requests.exceptions.ReadTimeout("read timed out"),
    _conn_error(urllib3.exceptions.ProtocolError("Connection aborted.")),
    requests.exceptions.ConnectionError(urllib3.exceptions.ProtocolError("Connection aborted.")),
    requests.exceptions.SSLError("bad cert"),
    requests.exceptions.HTTPError("500 Server Error"),
    "undelivered",
]


@pytest.mark.parametrize("outcome", MAYBE_ACTED, ids=repr)
def test_not_resent_when_hoseflow_may_have_acted(det_db, poster, operator, state, outcome):
    poster.then = outcome
    alerts.check_and_alert(CFG, state, [AA])
    assert _held(state) == []
    assert state.get("alert_webhook_failures") == 1

    _hold(state, "a1", "a2")   # the same outcome on a resend drops the event too
    poster.calls.clear()
    alerts._retry_pending(CFG, state, 1000.0)
    assert [a for a, _ in poster.calls] == ["a1", "a2"]
    assert _held(state) == []
    assert state.get("alert_webhook_failures") == 2   # one pass counts once
    assert operator == []


def test_resend_stops_at_first_refusal_and_keeps_the_rest(poster, operator, state):
    _hold(state, "a1", "a2", "a3")
    poster.script = [None, _refused()]
    assert alerts._retry_pending(CFG, state, 1000.0) == 1
    assert [a for a, _ in poster.calls] == ["a1", "a2"]
    assert _held(state) == ["a2", "a3"]


def test_answered_event_is_removed_before_the_next_is_sent(poster, state, monkeypatch):
    _hold(state, "a1", "a2")
    seen = []

    def post(url, json=None, **kw):
        seen.append(_held(state))
        return poster.post(url, json=json)
    monkeypatch.setattr(alerts.requests, "post", post)
    alerts._retry_pending(CFG, state, 1000.0)
    assert seen == [["a1", "a2"], ["a2"]]


def test_held_alert_expires_after_6h(poster, logged, state):
    _hold(state, "a1")
    alerts._retry_pending(CFG, state, 1000.0 + 6 * 3600 + 1)
    assert poster.calls == [] and _held(state) == []
    assert any("a1" in m and "expired" in m for m in logged)
    _hold(state, "a2")
    assert alerts._retry_pending(CFG, state, 1000.0 + 6 * 3600) == 1


def test_held_alerts_are_capped_at_100(det_db, poster, operator, logged, state):
    _hold(state, *[f"a{i}" for i in range(99)], at=datetime.now(UTC).timestamp())
    poster.then = _refused()
    alerts.check_and_alert(CFG, state, [AA])
    held = _held(state)
    assert len(held) == 100
    assert held[0] == "a1" and held[-2:] == [AA, AA]   # the oldest went
    assert any("asset a0)" in m and "cap" in m for m in logged)


def test_same_detection_is_held_once(det_db, poster, operator, state):
    poster.then = _refused()
    alerts.check_and_alert(CFG, state, [AA])
    alerts.check_and_alert(CFG, state, [AA])
    assert _held(state) == [AA, AA]   # d1 and d2


def test_refused_resends_do_not_count_toward_down(det_db, poster, pipeline, operator, state):
    poster.then = _refused()
    alerts.process(CFG, state, [AA])
    for _ in range(5):
        alerts.process(CFG, state, [])
    assert state.get("alert_webhook_failures") == 1   # the batch itself, once
    assert operator == []


def test_long_outage_still_pages_down_then_recovers(det_db, poster, pipeline, operator, state):
    """Refused batches are held, and still count: 3 in a row is an outage."""
    poster.then = _refused()
    for _ in range(alerts.WEBHOOK_FAIL_ALERT_AFTER + 1):
        alerts.process(CFG, state, [AA])
    assert [t for t, _ in operator] == ["hoseid alerts DOWN"]
    poster.then = None
    alerts.process(CFG, state, [])
    assert [t for t, _ in operator] == ["hoseid alerts DOWN", "hoseid alerts recovered"]
    assert state.get("alert_webhook_failures") == 0


def test_batch_with_nothing_to_send_is_not_a_recovery(det_db, poster, operator, state):
    state.set("alert_webhook_failures", alerts.WEBHOOK_FAIL_ALERT_AFTER)
    alerts.check_and_alert(CFG, state, ["sha256:no-such-capture"])
    assert operator == []
    assert state.get("alert_webhook_failures") == alerts.WEBHOOK_FAIL_ALERT_AFTER


@pytest.mark.parametrize("failure", [False, RuntimeError("detect timed out")], ids=repr)
def test_failed_pipeline_keeps_captures_for_the_next_good_run(
        det_db, second_capture, poster, pipeline, operator, state, failure):
    pipeline.result = failure
    with contextlib.suppress(RuntimeError):
        alerts.process(CFG, state, [AA], now=1000.0)
    assert _unchecked(state) == [AA]
    assert poster.calls == []

    # the next run is triggered by another capture: it alerts on both
    pipeline.result = True
    alerts.process(CFG, state, [BB], now=1030.0)
    assert poster.calls == [*BOTH, (BB, "black_bear")]
    assert _unchecked(state) == []


def test_old_captures_alone_run_the_pipeline_every_5_minutes(
        det_db, poster, pipeline, operator, state):
    pipeline.result = False
    alerts.process(CFG, state, [AA], now=1000.0)
    alerts.process(CFG, state, [], now=1299.0)
    assert pipeline.runs == 1
    pipeline.result = True
    alerts.process(CFG, state, [], now=1300.0)
    assert pipeline.runs == 2
    assert poster.calls == BOTH
    alerts.process(CFG, state, [], now=2000.0)
    assert pipeline.runs == 2   # nothing left to check


def test_unchecked_capture_expires_after_6h(pipeline, logged, state):
    pipeline.result = False
    alerts.process(CFG, state, [AA], now=1000.0)
    alerts.process(CFG, state, [], now=1000.0 + 6 * 3600 + 1)
    assert pipeline.runs == 1 and _unchecked(state) == []
    assert any(AA in m and "expired" in m for m in logged)


def test_unreadable_capture_neither_blocks_nor_repeats_the_others(
        det_db, second_capture, poster, pipeline, operator, state, monkeypatch):
    real = alerts._device_for

    def device_for(digest):
        if digest == "aa11":
            raise OSError("sidecar unreadable")
        return real(digest)
    monkeypatch.setattr(alerts, "_device_for", device_for)
    alerts.process(CFG, state, [AA, BB], now=1000.0)
    alerts.process(CFG, state, [], now=1300.0)
    assert poster.calls == [(BB, "black_bear")]   # paged once
    assert _unchecked(state) == [AA]


def test_capture_is_cleared_in_the_write_that_holds_its_events(det_db, poster, operator, state,
                                                               monkeypatch):
    alerts.record_pending_assets(state, [AA])
    poster.then = _refused()
    on_disk = []
    write = common.atomic_write_text

    def spy(path, text, **kw):
        on_disk.append(json.loads(text))
        write(path, text, **kw)
    monkeypatch.setattr(common, "atomic_write_text", spy)
    alerts.check_and_alert(CFG, state, [AA])
    assert on_disk[0][alerts.PENDING_ASSETS_KEY] == {}
    assert len(on_disk[0][alerts.PENDING_ALERTS_KEY]) == 2
