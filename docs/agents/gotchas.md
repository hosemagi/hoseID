# hoseID gotchas

Part of this repo's agent notes; `AGENTS.md` at the repo root is the short list and points here.

## Gotchas
- Local time is `hoseid.site.TZ` (SITE_TZ, default America/Los_Angeles, the
  same rule as hoseserv). Never define a ZoneInfo per file. It is read at
  import; no plist sets SITE_TZ today, so if the zone ever changes add it to
  each service's EnvironmentVariables and restart them.
- The site's coordinates come from `hoseid.site.site_coords()` -> (lat, lon,
  source): `SITE_LAT`/`SITE_LON` (the same variables as hoseserv's
  `app.utils.site_coords`), else the first stations.json entry with
  coordinates, else Storm Oak. Never hard-code the point elsewhere. It is
  read from the process env, so a service only sees it if its plist's
  EnvironmentVariables set it (none do today).
- pipeline cache in app.py is keyed by file mtime; reset it directly in
  tests rather than touching files.
- detect.py keeps ONE best frame per video clip; all detections of a
  video share frame_offset_s (migrations/detections/002_video.sql).
