# hoseID — notes for coding agents

Trail-camera pipeline: fetch daemon (`fetchers/`) -> detect/classify
(`src/hoseid/stages/`) -> review app (`app.py`, port 8870) -> wildlife log and
MCP (`src/hoseid/mcp_wildlife/`, port 8853). This file is the short list.
**Before editing an area, read its note in the table at the end.**

## Tests
- Whole suite: `~/venvs/megadetector/bin/python -m pytest -q -rs` from the
  repo root. The repo `.venv` cannot run it (no fastapi, numpy, requests).
- The two wildlife MCP test files skip there. Run them with
  `.venv/bin/python -m pytest -q tests/test_mcp_wildlife.py tests/test_mcp_wildlife_log_noise.py`.
- Testing `app.py`: `import app`, set its path constants on the module
  (`app.DETECTIONS_DB = tmp_db`, `app.ASSETS = ...`), call handlers as plain
  functions. Do not route those constants through `src/hoseid/paths.py`.
- There is no JS test harness and none should be built. Frontend changes
  are checked by hand on port 8870; say so in your report.

## Never do these
- Run the fetch daemon (`python -m fetchers.daemon`, or `--once`): it logs in
  to the live Reveal/Arlo accounts and lands captures.
- Run `retrain.sh` or `promote.py`: real email, and it repoints the model.
- Write under the Reveal archive roots (immutable). Live data is
  `~/trailcam/landing`, `~/trailcam/derived`, `~/trailcam/tags`: tests use
  tmp copies, never these.
- Read `~/.config/hoseid-fetch/credentials.toml`.
- Restart a service or install a `config/*.plist`. Tell the operator which
  one needs it: `app.py` -> `com.hoseid.review`; `fetchers/` ->
  `com.hoseid.fetch`; `mcp_wildlife/` -> `com.hoseid.wildlife-mcp`.
  `static/index.html` is read from disk: an edit is live on browser reload.

## Rules you cannot see from one file
- sqlite only through `hoseid.fsio.connect_ro` / `connect_rw` (a drift test
  rejects a bare `sqlite3.connect(`). Files others read: `fsio.atomic_write_*`.
- hoseID decides what was detected; hoseserv's hoseflow rules decide who is
  paged. No species filter, threshold or cooldown in `fetchers/alerts.py`.
- Contracts with hoseserv, renaming a key breaks it silently: the event
  fields in `build_event()`, the keys of `fetch-state.json`, the shape of
  `config/station_renames.json`, and `SIGHTINGS_COLUMNS`.
- Station names go through `hoseid.stations.resolve_station` and
  `hoseid.station_renames.normalize_station`. Keep the `Bench (Arlo)` entry.
- Time zone is `hoseid.site.TZ`, coordinates `hoseid.site.site_coords()`.
  Never define either in another file.

## Read before editing
| You are changing | Read first |
|---|---|
| `app.py`, `static/`, review API tests | `docs/agents/review-app.md` |
| a service, plist, the nightly run, the fetch daemon, data paths | `docs/agents/services.md` |
| station or camera naming | `docs/agents/stations.md` |
| `fetchers/alerts.py`, `fetch-state.json`, health reports | `docs/agents/alerts.md` |
| `training/sex/` | `docs/agents/sex-model.md` |
| pipeline cache, `detect.py`, time zone, coordinates | `docs/agents/gotchas.md` |
