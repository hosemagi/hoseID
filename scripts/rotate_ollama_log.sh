#!/bin/zsh
# Truncate ~/.ollama/logs/server.log when it exceeds a size threshold.
#
# Context (see vision-model-findings.md §A8): the Ollama desktop app spawns llama-server with
# --log-verbosity 4, hardcoded, with nothing rotating the output. It reached 6.2 GB by 2026-08-04
# and regrows at roughly 110 MB/day.
#
# Truncate in place rather than delete: the `ollama serve` process holds the file open as stdout
# and stderr, so unlinking it would not reclaim space until Ollama restarts (which evicts both
# resident Sage tiers). `: >` keeps the descriptor valid and logging continues normally.
#
# This does NOT touch --log-verbosity, which cannot be changed without restarting the app.
#
# Before truncating, the old log is gzipped into $LOG_ARCHIVE_DIR (default: the Carbonite backup
# drive) as ollama-server.log.<UTC stamp>.gz. If that is not writable (drive absent or locked, or
# macOS refusing a launchd job access to a removable volume) it goes to $LOG_ARCHIVE_FALLBACK
# (default ~/logs/archive), which the Carbonite backup run sweeps onto the drive. If neither
# works the log is still truncated: bounding the internal disk matters more than keeping the text.

set -u

LOG="${HOME}/.ollama/logs/server.log"
ARCHIVE_DIR=${LOG_ARCHIVE_DIR:-/Volumes/Carbonite/backups/logs}
ARCHIVE_FALLBACK=${LOG_ARCHIVE_FALLBACK:-$HOME/logs/archive}
MAX_BYTES=${OLLAMA_LOG_MAX_BYTES:-524288000}   # 500 MB
STAMP=$(date -u '+%Y-%m-%dT%H:%M:%SZ')

[[ -f "$LOG" ]] || exit 0

SIZE=$(stat -f%z "$LOG" 2>/dev/null || echo 0)
if (( SIZE > MAX_BYTES )); then
    # Try the backup drive first, then the local staging folder. Never create a
    # directory's parent: a missing parent means the drive is not mounted.
    ARCHIVED="not archived: no archive directory writable"
    for DIR in "$ARCHIVE_DIR" "$ARCHIVE_FALLBACK"; do
        [[ -d "${DIR:h}" ]] && mkdir -p "$DIR" 2>/dev/null || continue
        DEST="$DIR/ollama-server.log.${STAMP//:/}.gz"
        if { gzip -c "$LOG" > "$DEST.tmp" } 2>/dev/null && mv "$DEST.tmp" "$DEST"; then
            ARCHIVED="archived to $DEST"; break
        fi
        rm -f "$DEST.tmp" 2>/dev/null
    done
    : > "$LOG"
    echo "$STAMP rotate_ollama_log: truncated server.log at ${SIZE} bytes (threshold ${MAX_BYTES}; $ARCHIVED)"
else
    echo "$STAMP rotate_ollama_log: no action, ${SIZE} bytes under threshold ${MAX_BYTES}"
fi
