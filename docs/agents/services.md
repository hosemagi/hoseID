# hoseID services: what runs, restarts, logs, live data

Part of this repo's agent notes; `AGENTS.md` at the repo root is the short list and points here.

## Running / restarting
- Service: LaunchDaemon `com.hoseid.review` (the installed plist in
  /Library/LaunchDaemons runs as hosebot from `~/venvs/megadetector`), review
  app on port 8870, log `~/logs/hoseid-review.log`. The config/*.plist files
  are templates; all but `com.hoseid.sex-retrain` lack `UserName`: never
  install one of those verbatim (it would run as root). Templates/static are read from disk — a browser reload picks up
  HTML/JS edits, no restart.
- app.py changes need the 8870 process restarted — tell the operator rather
  than restarting it yourself (they run
  `sudo launchctl kickstart -k system/com.hoseid.review`).
- Wildlife MCP (`src/hoseid/mcp_wildlife/`): LaunchDaemon
  `com.hoseid.wildlife-mcp`, `.venv/bin/python`, port 8853 (plain http,
  `WILDLIFE_MCP_TLS=0`), `GET /health` returns `{"ok": true}` (hoseserv's
  Stack panel probes it). Log `~/logs/hoseid-wildlife-mcp.log`. Restart:
  `sudo launchctl kickstart -k system/com.hoseid.wildlife-mcp`.
- Nightly pipeline: LaunchDaemon `com.hoseid.nightly` (scripts/nightly.sh,
  02:30, log `~/logs/hoseid-nightly.log`): `hoseid run --run-id nightly`,
  then sync_wildlife_log, weather_backfill, build_encounters. Each step's exit
  code goes to `~/trailcam/derived/nightly_status.json` via
  scripts/nightly_status.py (hoseserv's System page reads it); a failed
  pipeline or log sync makes the script exit non-zero.
- Fetch daemon: LaunchDaemon `com.hoseid.fetch` (`.venv-fetch/bin/python -m
  fetchers.daemon`, log `~/logs/hoseid-fetch.log`). Don't run it (or
  `--once`) to test a change: it talks to the live Reveal/Arlo accounts
  and lands captures. Config is
  `~/.config/hoseid-fetch/credentials.toml` (don't read it); state is
  `~/trailcam/derived/fetch-state.json`.
- Its third source is hoseserv's own (Pi) cameras (`fetchers/picam.py`):
  the node that finishes a recording tells the local hoseserv, the daemon
  waits on hoseserv's long poll (`/camera/api/recordings/wait`) and then
  asks it for other nodes' recordings; `[fetch] picam_interval_s` (default
  3600; 0 = off) is only the catch-all poll. Each finished clip lands as a
  video capture (station = the camera's hoseserv name, device id
  `<node>:<camera id>`, vendor `hoseserv`). A camera seen for the first time
  starts at "now": older clips are never landed. It pages when it keeps
  failing but never restarts the daemon.
- The Reveal archive is immutable; never write under the archive roots.
  Live data: ~/trailcam/landing (assets/sidecars, stations.json,
  station_overrides.json, station_health.json), ~/trailcam/derived
  (detections.db, encounters.db), ~/trailcam/tags (tags.db, wildlife.db).
