#!/usr/bin/env python
"""hoseid-fetch: auto-fetch daemon for Reveal photos, Arlo recordings and
hoseserv's own (Pi) camera recordings.

Run:  .venv-fetch/bin/python -m fetchers.daemon [--once] [--backfill-hours N]

  --once             single pass (poll Reveal, sweep Arlo, poll Pi cameras) then exit
  --backfill-hours N on FIRST run only, set cursors N hours into the past
                     instead of "now" (ingest is idempotent, so overlap with
                     existing archive costs bandwidth, never correctness)

Loop shape: Reveal polls on a fixed interval (no push channel exists; the
cameras batch-transmit anyway). Arlo sweeps when the event stream reports
media activity — debounced — and on a slow fixed interval as a catch-all.
Pi-camera clips come from the local hoseserv (fetchers/picam.py) when it
says a recording finished, and on an hourly catch-all poll; that source alerts like the others but never restarts the daemon, since a restart
cannot fix hoseserv or a Pi being down and would only cut the Arlo session.
A source failing never stops the other; repeated failures alert through
hoseflow (report_health, ntfy as fallback), and past
FAILURE_RESTART_THRESHOLD the daemon exits non-zero so launchd's KeepAlive
brings up a fresh process. Restart is the only known cure for the
pyaarlo media-library freeze (see fetchers/arlo.py _assert_library_fresh):
the library stopped refreshing twice in Aug 2026 and both times the daemon
sat logging the same error for days -- 393 times the second time -- because
"raise and alert" was the whole plan and nothing acted on the alert.
"""
from __future__ import annotations

import argparse
import signal
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fetchers import alerts  # noqa: E402
from fetchers import picam as picam_mod  # noqa: E402
from fetchers import reveal as reveal_mod  # noqa: E402
from fetchers.arlo import (ArloFetcher, LibraryFrozenError,  # noqa: E402
                           SessionDeadError)
from fetchers.common import (State, load_config, log,  # noqa: E402
                             report_health)

FAILURE_ALERT_THRESHOLD = 5
# Consecutive failures of one source after which the whole process exits so
# launchd restarts it (KeepAlive=true, ThrottleInterval=60s). Eight arlo
# sweeps = ~2h at the 15-min catch-all interval; a transient outage clears
# long before that, a wedge never does. Reveal is included on purpose: its
# failure modes have also been "stuck until restart" (the cursor wedge).
FAILURE_RESTART_THRESHOLD = 8
# Sources a daemon restart cannot help: they fail when hoseserv or a Pi is
# down. They still alert at FAILURE_ALERT_THRESHOLD.
NO_RESTART_SOURCES = frozenset({"picam"})
EXIT_RESTART = 3
# Arlo expires every REST session ~90-120 min after login (fetchers/arlo.py
# SessionDeadError), so a SessionDeadError restart is the designed steady
# state (~12/day) and must not page anyone: on 2026-09-02 the restart path
# pushed eleven "arlo failed 1x in a row; exiting" alerts in one day through
# the wildlife ntfy topic, which read as an outage while ingest was healthy.
# A session that dies well inside the expected window is a different problem
# (Arlo rejecting the login, rate limiting, 2FA pushback) and still pages.
SESSION_EXPIRY_EXPECTED_AFTER_S = 60 * 60
# Reveal's cloud drops a connection or answers 502/503/504 a few times a day
# and is fine on the next poll: 213 "reveal: ERROR (1 consecutive)" lines in
# hoseid-fetch.log were exactly that. The first such failure in a row logs a
# plain line; a second in a row is no longer a hiccup and logs ERROR.
TRANSIENT_HTTP_STATUSES = frozenset({502, 503, 504})
# A frozen Arlo media library (LibraryFrozenError) is cured by the restart:
# about 20 such restarts since September 2026 each reconnected within ~10 s,
# and each one paged. The first freeze is routine; a second freeze within
# this window of the last frozen-library restart means the restart did not
# help, and that one pages. The restart time is kept in State under
# FROZEN_RESTART_KEY (epoch seconds) because the process is gone by then.
FROZEN_REPEAT_WINDOW_S = 60 * 60
FROZEN_RESTART_KEY = "arlo_frozen_restart_at"


def classify_failure(exc: Exception, failures: int, session_age: float,
                     last_frozen_restart: float | None = None,
                     now: float | None = None) -> tuple[bool, bool, bool]:
    """(restart, alert, routine) for one failed run of a source.

    A frozen library or expired REST session never recovers without a
    re-login, so waiting out the threshold only adds hours of silent loss
    (5.5h on 2026-08-25, 2 days on 2026-08-30): restart on first detection.
    A SessionDeadError past the expected session lifetime is routine -- no
    alert, and no ERROR in the log (hoseserv's Stack panel and the improver
    treat a newest line containing ERROR as broken). A LibraryFrozenError is
    routine too unless the last frozen-library restart (`last_frozen_restart`,
    epoch seconds) was within FROZEN_REPEAT_WINDOW_S of `now`. The separate
    "failing repeatedly" report_health at FAILURE_ALERT_THRESHOLD is not part
    of this."""
    restart = (isinstance(exc, (LibraryFrozenError, SessionDeadError))
               or failures >= FAILURE_RESTART_THRESHOLD)
    if isinstance(exc, LibraryFrozenError):
        now = time.time() if now is None else now
        routine = (last_frozen_restart is None
                   or now - last_frozen_restart > FROZEN_REPEAT_WINDOW_S)
    else:
        routine = (isinstance(exc, SessionDeadError)
                   and session_age >= SESSION_EXPIRY_EXPECTED_AFTER_S)
    return restart, restart and not routine, routine


def is_transient_reveal(exc: Exception, name: str, failures: int) -> bool:
    """True for the first Reveal failure in a row that looks like a cloud
    hiccup (dropped connection, timeout, 502/503/504). Only the log wording
    changes; the failure still counts toward the alert/restart thresholds."""
    if name != "reveal" or failures != 1:
        return False
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    if isinstance(exc, requests.HTTPError):
        response = getattr(exc, "response", None)
        return getattr(response, "status_code", None) in TRANSIENT_HTTP_STATUSES
    return False


def run_source(name: str, fn, *, cfg: dict, state: State,
               failures: dict[str, int], login_at: float, once: bool,
               stop) -> list[str]:
    """Run one source pass; on failure log, alert and maybe exit for a
    launchd restart. `stop` shuts down the Arlo fetcher before exiting.
    BROKEN/HEALTHY transitions go to hoseflow via report_health(), and so
    does the restart page (ntfy is its fallback)."""
    try:
        new = fn() or []
        report_health(cfg, state, name, True, failures[name], None, "")
        failures[name] = 0
        return new
    except Exception as e:
        failures[name] += 1
        now = time.time()
        session_age = now - login_at
        frozen = isinstance(e, LibraryFrozenError)
        last_frozen = (state.get(FROZEN_RESTART_KEY)
                       if frozen and state is not None else None)
        restart, alert, routine = classify_failure(e, failures[name],
                                                   session_age, last_frozen,
                                                   now)
        if name in NO_RESTART_SOURCES:
            restart = alert = False
        if once:
            # --once never restarts or retries, so a dead session or a Reveal
            # hiccup there is unexpected and logs as an ERROR like any other
            # failure.
            restart = alert = routine = False
        if routine and frozen:
            log(f"{name}: media library frozen (routine); restarting")
        elif routine:
            log(f"{name}: session expired after {session_age / 60:.0f} min "
                "(routine); restarting")
        elif not once and is_transient_reveal(e, name, failures[name]):
            log(f"{name}: transient {type(e).__name__}, retrying next sweep")
        else:
            log(f"{name}: ERROR ({failures[name]} consecutive): "
                f"{type(e).__name__}: {e}")
        if failures[name] == FAILURE_ALERT_THRESHOLD:
            report_health(cfg, state, name, False, failures[name],
                          f"{type(e).__name__}: {e}",
                          f"hoseid-fetch: {name} failing repeatedly: {e}")
        if restart:
            if frozen and state is not None:
                state.set(FROZEN_RESTART_KEY, now)
            if alert:
                msg = (f"hoseid-fetch: {name} failed {failures[name]}x in a "
                       f"row; exiting for a launchd restart. Last: {e}")
                log(msg)
                report_health(cfg, state, name, False, failures[name],
                              f"{type(e).__name__}: {e}", msg)
            try:
                stop()
            except Exception:
                pass
            sys.exit(EXIT_RESTART)
        return []


def run_and_record(name: str, fn, *, cfg: dict, state: State,
                   failures: dict[str, int], login_at: float, once: bool,
                   stop) -> list[str]:
    """One source pass plus the pending-assets record: ids land in State
    as soon as this source returns, before a later source can exit the
    process for a restart and lose them."""
    new = run_source(name, fn, cfg=cfg, state=state, failures=failures,
                     login_at=login_at, once=once, stop=stop)
    alerts.record_pending_assets(state, new)
    return new


def tick(cfg: dict, state: State, fresh: list[str]) -> None:
    """One real-time alerts pass; a failure here must not kill the loop."""
    try:
        alerts.process(cfg, state, fresh)
    except Exception as e:  # noqa: BLE001 - one bad tick must not kill the loop
        log(f"alerts: ERROR {type(e).__name__}: {e}")


def wait_any(events, timeout: float, tick: float = 1.0) -> bool:
    """Sleep until one of `events` is set or `timeout` passes. True if set."""
    deadline = time.time() + timeout
    while True:
        if any(e.is_set() for e in events):
            return True
        left = deadline - time.time()
        if left <= 0:
            return False
        time.sleep(min(tick, left))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--backfill-hours", type=int, default=None)
    args = ap.parse_args()

    cfg = load_config()
    state = State()
    stopping = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stopping.update(flag=True))

    reveal = reveal_mod.RevealClient(cfg["reveal"]["email"], cfg["reveal"]["password"])
    arlo = ArloFetcher(cfg, state)

    backfill_h = args.backfill_hours
    if backfill_h is None:
        backfill_h = cfg["fetch"].get("backfill_hours", 0)

    # First-run bootstrap: place cursors so history isn't re-downloaded.
    if state.get("reveal_cursor_ms") is None and backfill_h:
        cutoff = int((time.time() - backfill_h * 3600) * 1000)
        state.set("reveal_cursor_ms", cutoff)
        log(f"reveal: cursor backfilled {backfill_h}h -> {cutoff}")

    arlo.connect()
    login_at = time.time()
    if state.get("arlo_cursors") is None:
        if backfill_h:
            cutoff = int((time.time() - backfill_h * 3600) * 1000)
            state.set("arlo_cursors",
                      {c.device_id: cutoff for c in arlo._arlo.cameras})
            log(f"arlo: cursors backfilled {backfill_h}h")
        else:
            arlo.bootstrap_cursors()

    reveal_interval = cfg["fetch"]["reveal_interval_s"]
    arlo_interval = cfg["fetch"]["arlo_sweep_interval_s"]
    picam_interval = cfg["fetch"]["picam_interval_s"]
    failures = {"reveal": 0, "arlo": 0, "picam": 0}
    next_run = {"reveal": 0.0, "arlo": 0.0}
    wake = [arlo.sweep_wanted]
    picam_watch = None
    if picam_interval:
        next_run["picam"] = 0.0
        if not args.once:
            picam_watch = picam_mod.Watcher(cfg)
            picam_watch.start()
            wake.append(picam_watch.wanted)

    def run(name: str, fn) -> list[str]:
        return run_and_record(name, fn, cfg=cfg, state=state,
                              failures=failures, login_at=login_at,
                              once=args.once, stop=arlo.stop)

    log(f"hoseid-fetch up (reveal every {reveal_interval}s, "
        f"arlo sweep every {arlo_interval}s + event-driven, "
        + (f"pi cameras on notice + every {picam_interval}s)" if picam_interval
           else "pi cameras off)"))

    while True:
        now = time.time()
        fresh: list[str] = []
        if now >= next_run["reveal"]:
            fresh += run("reveal", lambda: reveal_mod.poll(reveal, state))
            next_run["reveal"] = now + reveal_interval
        if now >= next_run["arlo"] or arlo.sweep_wanted.is_set():
            if arlo.sweep_wanted.is_set():
                arlo.sweep_wanted.clear()
                time.sleep(20)   # debounce: let the clip finish uploading
            fresh += run("arlo", arlo.sweep)
            next_run["arlo"] = time.time() + arlo_interval
        announced = picam_watch is not None and picam_watch.wanted.is_set()
        if picam_interval and (announced or now >= next_run["picam"]):
            if announced:
                picam_watch.wanted.clear()   # before the pass: a notice during it asks again
            fresh += run("picam", lambda: picam_mod.poll(cfg, state, backfill_h))
            next_run["picam"] = time.time() + picam_interval
        # Real-time path on every tick: resend pending alerts, and analyze
        # new captures (or retry pending assets at most every 5 minutes).
        tick(cfg, state, fresh)
        if args.once:
            break
        # wake early for arlo events, otherwise tick towards the next poll
        wait_any(wake, min(30.0, max(1.0,
            min(next_run.values()) - time.time())))
        if stopping["flag"]:
            break

    arlo.stop()
    log("hoseid-fetch stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
