# hoseID review app (app.py, static/): testing and frontend

Part of this repo's agent notes; `AGENTS.md` at the repo root is the short list and points here.

## Testing app.py (the review API)
- app.py's data paths are HARDCODED module constants (app.py:57-62:
  ASSETS, SIDECARS, DETECTIONS_DB, DB_PATH, MOVE_FLAGS, WILDLIFE_DB). They do NOT read
  HOSEID_ROOT. Do NOT refactor them through src/hoseid/paths.py to make a
  test possible — that is a production change nobody asked for.
- The right pattern: `import app`, then monkeypatch the constants
  directly (app.DETECTIONS_DB = tmp_db, app.ASSETS = tmp_assets, ...)
  and call the handler functions (e.g. app.queue()) as plain functions.
  Importing app opens no database: init_db() runs at service startup (the
  FastAPI lifespan), not at import (`tests/test_app_import.py`). After you
  repoint `app.DB_PATH`, call `app.init_db()` yourself to create the
  reviews/zone tables in the tmp DB.
- HOSEID_ROOT redirection works only for code that goes through
  src/hoseid/paths.py (the pipeline stages, tests/test_video.py pattern).
- Seed schemas by applying migrations/detections/*.sql to the tmp DB.
- Run tests with `~/venvs/megadetector/bin/python -m pytest -q -rs` from the
  repo root (the review app's venv; `-rs` shows skips: the two wildlife MCP
  test files skip there, 388 passed / 2 skipped on 2026-11-09). The wildlife
  MCP tests need the repo `.venv` (it has `mcp`): `.venv/bin/python -m pytest
  -q tests/test_mcp_wildlife.py tests/test_mcp_wildlife_log_noise.py`. `.venv` alone cannot run the suite (no
  fastapi, numpy or requests; `fetchers` imports fail).
- sqlite: open databases through `hoseid.fsio.connect_ro` / `connect_rw`
  (encoded URI; 5 s busy timeout for readers, 30 s for writers). A drift test
  rejects a bare `sqlite3.connect(` outside fsio.py, db.py and
  camera_names.py. Add-if-missing columns go through
  `hoseid.schema.ensure_columns` (it does not commit; the caller does), and
  `SIGHTINGS_COLUMNS` must stay identical to what hoseserv's `_ensure_schema`
  adds (drift test). File writes that others read: `fsio.atomic_write_*`.

## Frontend (static/index.html)
- There is NO JS test harness in this repo and none should be built for a
  routine change. Frontend changes are verified by hand on port 8870;
  say so in the final report instead of inventing a node/jsdom harness.
- No query-stringed assets: the ?v= cache-buster convention does NOT
  apply here (that is a hoseserv convention).

## Keeper star (☆/★, hotkey `l`)
- The page calls `/api/keepers` here; `app.py` passes it on to hoseserv's
  `/api/v1/keepers` with the key from the fetch credentials (the browser
  cannot: hoseserv is another origin). Tests fake `fetchers.common.load_config`
  and `hoseid.hoseserv.request`.
- Contract with hoseserv: `PUT`/`DELETE /api/v1/keepers/capture/{asset_id}`
  and `assets` in `GET /api/v1/keepers/ids`. A star on an unsynced capture
  waits in hoseserv until `sync_wildlife_log.py` makes its sighting, which
  needs an animal tag: `NO_SIGHTING` in index.html is `PRESET_TAGS` minus
  that script's `ANIMAL_TAGS`.
