"""Shared plumbing for the fetch daemon: config, cursor state, ingest, notify.

Runs in .venv-fetch (requests + pyaarlo). Imports hoseid core the same way the
stages do (sys.path), never the other way around.
"""
from __future__ import annotations

import json
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import requests
import urllib3

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from hoseid import hoseserv, paths  # noqa: E402
from hoseid.fsio import atomic_write_text  # noqa: E402
from hoseid.landing import StoreResult, store_asset  # noqa: E402
from hoseid.sidecar import Sidecar, compute_asset_id  # noqa: E402

CREDS_PATH = Path.home() / ".config/hoseid-fetch/credentials.toml"
STATE_PATH = paths.derived_dir() / "fetch-state.json"
TMP_DIR = Path.home() / ".config/hoseid-fetch/tmp"

# fetch-state.json contract keys (read by hoseserv's System page; see
# AGENTS.md and tests/test_fetch_state_contract.py). A source with no
# fetch_health_<source> key is HEALTHY, the same default this module uses.
HEALTH_KEY_FMT = "fetch_health_{source}"
DEFAULT_HEALTH = "HEALTHY"


def load_config() -> dict:
    cfg = tomllib.loads(CREDS_PATH.read_text())
    fetch = cfg.setdefault("fetch", {})
    fetch.setdefault("reveal_interval_s", 300)
    fetch.setdefault("arlo_sweep_interval_s", 900)
    # hoseserv's own (Pi) cameras: the catch-all poll (new clips are
    # announced, see fetchers/picam.py); 0 turns the source off
    fetch.setdefault("picam_interval_s", 3600)
    fetch.setdefault("backfill_hours", 0)
    return cfg


class State:
    """Cursor state, persisted after every successful batch. Losing this file
    is safe: ingest is idempotent, so a re-scan only costs bandwidth."""

    def __init__(self, path: Path = STATE_PATH):
        self.path = path
        self.data = json.loads(path.read_text()) if path.exists() else {}

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def set(self, key: str, value) -> None:
        self.update({key: value})

    def update(self, values: dict) -> None:
        """Set several keys in one write, so a crash can't split them."""
        self.data.update(values)
        # 0644 keeps the mode the old write_text gave it (mkstemp makes 0600)
        atomic_write_text(self.path, json.dumps(self.data, indent=1), mode=0o644)


def now_utc() -> datetime:
    return datetime.now(UTC)


def download(url: str, dest: Path, timeout: int = 120, *,
             headers: dict | None = None, verify: bool = True) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with requests.get(url, stream=True, timeout=timeout, headers=headers,
                      verify=verify) as r:
        r.raise_for_status()
        tmp = dest.with_suffix(dest.suffix + ".part")
        with open(tmp, "wb") as fh:
            for chunk in r.iter_content(1 << 16):
                fh.write(chunk)
        tmp.replace(dest)
    return dest


def ingest(tmp_file: Path, sidecar_kwargs: dict) -> StoreResult:
    """Build the sidecar for downloaded bytes and land them. The temp copy is
    removed after a successful store."""
    sc = Sidecar(
        asset_id=compute_asset_id(tmp_file),
        bytes=tmp_file.stat().st_size,
        ingested_at=now_utc(),
        **sidecar_kwargs,
    )
    result = store_asset(tmp_file, sc)
    tmp_file.unlink(missing_ok=True)
    return result


def notify_url(cfg: dict) -> str:
    """Where operator alerts go. ``[notify] url`` if set; otherwise the
    ``[alerts]`` ntfy topic P's phone already subscribes to for wildlife
    pages. The fallback exists because for three days in Aug 2026 the
    daemon raised 393 consecutive "library frozen" errors into a notify()
    that had no URL configured, and nobody heard a thing."""
    url = cfg.get("notify", {}).get("url", "")
    if url:
        return url
    a = cfg.get("alerts", {})
    if a.get("ntfy_server") and a.get("ntfy_topic"):
        return f"{a['ntfy_server'].rstrip('/')}/{a['ntfy_topic']}"
    return ""


def notify(cfg: dict, message: str, title: str = "hoseid-fetch") -> None:
    """Best-effort operator alert (ntfy-style POST). Never raises."""
    url = notify_url(cfg)
    if not url:
        log(f"notify: NO URL CONFIGURED, dropping: {message}")
        return
    try:
        # ntfy headers are latin-1; keep the title ASCII-safe.
        requests.post(url, data=message.encode(), timeout=10,
                      headers={"Title": title.encode("ascii", "replace")
                               .decode(), "Priority": "high",
                               "Tags": "warning"})
    except Exception as e:
        log(f"notify: send failed: {type(e).__name__}: {e}")


DEFAULT_WEBHOOK = hoseserv.DEFAULT_WEBHOOK
HEALTH_DEVICE = "hoseid-fetch-health"


def health_url(cfg: dict) -> str:
    """``[notify] hoseflow_health_url`` if set; else the ``[alerts]``
    hoseflow_url (or its local default) host with device hoseid-fetch-health."""
    url = cfg.get("notify", {}).get("hoseflow_health_url", "")
    if url:
        return url
    base = hoseserv.webhook_url(cfg)
    return f"{base.rstrip('/').rsplit('/', 1)[0]}/{HEALTH_DEVICE}"


DEFAULT_HEALTH_WEBHOOK = health_url({})


def never_reached(exc: Exception) -> bool:
    """True only when the request was never sent: a connect timeout, or a
    connection that could not be opened (urllib3 NewConnectionError). Any
    other ConnectionError is not enough: requests also raises it for
    "Connection aborted" after the request went out, when hoseflow may
    already have acted."""
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if not isinstance(exc, requests.exceptions.ConnectionError):
        return False
    # requests wraps urllib3's MaxRetryError, which holds the cause in .reason
    reason = getattr(exc.args[0] if exc.args else None, "reason", None)
    return isinstance(reason, urllib3.exceptions.NewConnectionError)


def post_to_hoseflow_checked(url: str, key: str, payload: dict,
                             label: str) -> tuple[dict | None, bool]:
    """Like post_to_hoseflow, plus a second value: True when the host was
    never reached (see never_reached), so the caller may queue a retry."""
    try:
        # hoseserv's self-signed cert: verify is off for loopback only.
        resp = requests.post(url, json=payload, timeout=30,
                             verify=hoseserv.verify_for(url),
                             headers=hoseserv.headers(key))
        resp.raise_for_status()
        return resp.json(), False
    except Exception as e:  # noqa: BLE001 - webhook must never raise
        _log_post_failure(e, label)
        return None, never_reached(e)


def post_to_hoseflow(url: str, key: str, payload: dict,
                     label: str) -> dict | None:
    """POST one event to a hoseflow webhook; hoseflow's {fired, results}, or
    None (logged under ``label``) on any failure. Never raises."""
    body, _unreached = post_to_hoseflow_checked(url, key, payload, label)
    return body


def _log_post_failure(e: Exception, label: str) -> None:
    # A 404 on the fetch-health post just means the webhook device does
    # not exist on this node yet (nothing was seeded there), and the
    # caller's ntfy fallback covers it: a plain line, not an ERROR. Any
    # other label keeps its 404 as a real fault.
    if (isinstance(e, requests.exceptions.HTTPError)
            and getattr(getattr(e, "response", None), "status_code", None) == 404
            and label == "health"):
        log(f"{label}: no hoseflow device yet; using ntfy")
        return
    log(f"{label}: ERROR hoseflow webhook failed: {type(e).__name__}: {e}")


def hoseflow_results(response: dict | None) -> list[str]:
    """Every per-action result string in a hoseflow webhook response."""
    return [str(r) for rule in ((response or {}).get("results") or {}).values()
            for r in rule.values()]


def notifications_sent(response: dict | None) -> int:
    """How many notifications hoseflow reports actually sent. A 2xx with no
    rule behind it, or a rule whose send failed, counts 0."""
    return sum(1 for r in hoseflow_results(response)
               if r.startswith("notification:sent"))


def push_health(cfg: dict, source: str, verdict: str, failures: int,
                error: str | None) -> bool:
    """POST one fetch-health transition to hoseflow. Never raises. True only
    when hoseflow answered 2xx AND a rule actually sent a notification: a
    webhook with no (enabled) rule behind it answers 2xx with nothing fired,
    and counting that as delivered would make the outage page silent."""
    key = cfg.get("alerts", {}).get("hoseflow_api_key", "")
    if not key:
        log("health: no [alerts] hoseflow_api_key; using ntfy")
        return False
    payload = {"source": source, "verdict": verdict, "failures": failures,
               "error": error[:200] if error else None}
    body = post_to_hoseflow(health_url(cfg), key, payload, "health")
    if body is None:
        return False
    if not notifications_sent(body):
        log(f"health: hoseflow sent no notification for {source} {verdict}: "
            f"{json.dumps(body)[:300]}")
        return False
    return True


def report_health(cfg: dict, state: State, source: str, ok: bool,
                  failures: int, error: str | None, fallback_msg: str) -> None:
    """Announce a source going BROKEN or coming back HEALTHY, once per
    transition. The verdict lives in State, not memory: the daemon exits for
    a launchd restart while a source is failing, and an in-memory flag would
    forget BROKEN and never announce the recovery. ntfy (notify()) is the
    fallback whenever hoseflow didn't deliver, so an alert can't go silent."""
    key = HEALTH_KEY_FMT.format(source=source)
    verdict = DEFAULT_HEALTH if ok else "BROKEN"
    if state.get(key, DEFAULT_HEALTH) == verdict:
        return
    if not push_health(cfg, source, verdict, failures, None if ok else error):
        notify(cfg, f"hoseid-fetch: {source} recovered" if ok else fallback_msg)
    state.set(key, verdict)


def log(msg: str) -> None:
    print(f"{now_utc().isoformat(timespec='seconds')} {msg}", flush=True)
