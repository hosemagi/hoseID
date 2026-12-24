# hoseID real-time alerts and fetch state

Part of this repo's agent notes; `AGENTS.md` at the repo root is the short list and points here.

## Real-time alerts (fetchers/alerts.py)
- hoseID decides only what was detected (detect/classify + exclusion zones).
  Who gets paged is hoseflow rules on nvlm (`wildlife-*`, hoseserv
  `data/hoseflow/rules.yaml`): every non-zone detection is POSTed to
  hoseserv's `wildlife-webhook`. Don't add species/threshold/cooldown logic
  back here, and don't filter by species before posting (invariant 4).
- The event fields in `build_event()` are a contract with those rules'
  `match` clauses and `{field}` message templates — renaming one silently
  breaks alerts. Taxon labels are classifier labels (deer = `blacktail`).
- `sex_guess` ("buck"/"doe"/"") is part of that contract: the capture's max
  `detections.buck_prob` (stages/sex.py, migration 004) against the current
  buck/doe model's own `metrics.json` threshold. The raw score is deliberately
  NOT in the payload (uncalibrated; the threshold is ~0.001). The sex step in
  `run_pipeline_incremental` is best-effort: its failure logs, never returns
  False (that would count toward "alerts DOWN").
- No direct-ntfy fallback. 3 failed batches in a row (webhook down, or a rule
  fired but its notification wasn't delivered) send one "alerts DOWN" via
  `common.notify()`, which goes straight to ntfy.
- Fetch-source outages (`common.report_health`, from `daemon.run_source`)
  POST `{source, verdict: BROKEN|HEALTHY, failures, error}` to hoseserv's
  `hoseid-fetch-health` webhook once per transition (verdict kept in
  fetch-state.json); those keys are a contract with the `fetch-*` rules in
  hoseserv docs/ALERTS.md. Unless hoseflow reports a notification sent, it
  falls back to `notify()` (ntfy).
- An event that never reached hoseserv (`common.never_reached`: refused or
  timed out while connecting) is held in fetch-state.json and resent by
  `alerts.process` on later daemon ticks. Anything else (a response, a read
  timeout, "Connection aborted") may mean hoseflow already acted, so it is
  never resent. The first failure counts toward "alerts DOWN"; refused
  resends don't. Keys, which hoseserv ignores:
  - `pending_alerts`: list of {asset_id, detection_id, queued_at (epoch s),
    event (the full payload)}; at most 100, dropped after 6 h, drops logged.
  - `pending_assets`: {asset_id: epoch s recorded}, captures not yet checked.
    Written as each source returns, removed in the same write that holds the
    capture's unsent events, dropped after 6 h. A failed pipeline leaves them
    for the next run (`pending_assets_last_retry_at`: at most every 5 minutes
    when nothing new arrives).
- `~/trailcam/derived/fetch-state.json` (written atomically by
  `fetchers/common.py State`) is a contract with hoseserv's System page, which
  reads it for one "Trail-cam fetch" row per source
  (hoseserv app/projects/stack/fetch.py; tests/test_fetch_state_contract.py
  here fails if a key is renamed). Contract keys, all optional on read:
  `reveal_cursor_ms` (int epoch ms of the newest Reveal clip); `arlo_cursors`
  ({device_id: epoch ms}); `picam_cursors` ({'peer:cam': 'YYYYMMDD_HHMMSS'
  UTC string, NOT ms); `fetch_health_<source>` ('HEALTHY'|'BROKEN', written
  only on a transition, absent means HEALTHY); `arlo_frozen_restart_at`
  (epoch seconds, the last frozen-library restart). Other keys
  (alert_cooldowns, arlo_names) are not part of the contract.
- After editing it, restart the fetch daemon (it runs from `.venv-fetch`):
  `sudo launchctl kickstart -k system/com.hoseid.fetch`.
