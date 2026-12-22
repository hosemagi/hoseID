# hoseID stations and camera names

Part of this repo's agent notes; `AGENTS.md` at the repo root is the short list and points here.

## Stations and camera names
- A station name lives in several layers (docs/CAMERA_RENAMES.md). Vendor
  label -> station goes through `hoseid.stations.resolve_station` (overrides
  by device id and date) and `hoseid.station_renames.normalize_station`
  (config/station_renames.json: `strip_prefix`, `renames`, `special`).
  hoseserv reads this repo's copy of that JSON, so its shape is a contract.
- Arlo renames are followed automatically by device id
  (`hoseid.camera_names`, called by the fetch daemon on every connect and
  sweep); it rewrites station_renames.json, the registry, overrides,
  wildlife.db and detections.db. Reveal renames are by hand, per the runbook.
- The Arlo camera `Cabin - Bench` is station `Bench (Arlo)` (a `special`
  entry), not the Reveal station `Bench`. Don't "simplify" that entry away.
- Reveal battery/signal readings (station_health.json) are named like
  captures: station override for the serial first, then the rename rules.
- Sidecars keep the vendor label of capture time and are never rewritten.
