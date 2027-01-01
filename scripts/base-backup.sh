#!/usr/bin/env bash
# Physical backup of the whole server with pg_basebackup. Together with the archived WAL it
# allows a restore to any moment after it finished: see restore-pitr.sh.
#
# Writes $BACKUP_ROOT/base/<time>/ and a manifest $BACKUP_ROOT/base/<time>.json, keeps the
# newest $KEEP_BASE, and removes WAL that no remaining base backup needs.
set -Eeuo pipefail
# shellcheck source=scripts/lib.sh
source "$(dirname "$(readlink -f "$0")")/lib.sh"

KEEP_BASE=${KEEP_BASE:-2}
BASE="$BACKUP_ROOT/base"
WAL="$BACKUP_ROOT/wal"

prune_wal() {
    # The server leaves a small .backup file in the archive for each base backup. It names the
    # first WAL file which that backup needs, and pg_archivecleanup takes it as a cut-off.
    local oldest=$1 history
    history=$(grep -lFx "LABEL: $oldest" "$WAL"/*.backup 2>/dev/null | head -1 || true)
    if [[ -z $history ]]; then
        log warning "WAL not pruned: the start of the oldest base backup is not archived yet" \
            base "$oldest"
        return
    fi
    pg_archivecleanup -x .gz "$WAL" "$(basename "$history")"
    log info "old WAL removed" before "$(basename "$history")"
}

main() {
    ((KEEP_BASE >= 1)) || die "KEEP_BASE must be at least 1"
    take_lock
    install -d -m 755 "$BASE"
    rm -rf "$BASE"/*.partial
    local stamp started start_s=$SECONDS
    stamp=$(date -u +%Y%m%dT%H%M%SZ) started=$(date -u +%FT%TZ)

    pg_basebackup --pgdata="$BASE/$stamp.partial" --format=tar --gzip --wal-method=stream \
        --checkpoint=fast --label="$stamp" --no-password
    mv "$BASE/$stamp.partial" "$BASE/$stamp"
    local seconds=$((SECONDS - start_s)) bytes
    bytes=$(du -sb "$BASE/$stamp" | cut -f1)
    write_atomic "$BASE/$stamp.json" 644 <<EOF
{
  "file": "$stamp",
  "started_at": "$started",
  "finished_at": "$(date -u +%FT%TZ)",
  "seconds": $seconds,
  "bytes": $bytes
}
EOF
    log info "base backup finished" base "$stamp" bytes "$bytes" seconds "$seconds"

    local -a found
    mapfile -t found < <(find "$BASE" -maxdepth 1 -name '*.json' -printf '%f\n' | sort -r)
    local old
    for old in "${found[@]:KEEP_BASE}"; do
        rm -f "$BASE/$old"
        rm -rf "${BASE:?}/${old%.json}"
        log info "old base backup removed" base "${old%.json}"
    done
    local -a kept=("${found[@]:0:KEEP_BASE}")
    prune_wal "${kept[-1]%.json}"
}

umask 077
trap 'log error "base backup failed" line "$LINENO"' ERR
main
