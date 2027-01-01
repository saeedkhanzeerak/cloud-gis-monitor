#!/usr/bin/env bash
# Runs the backup jobs when they are due. A plain loop, because cron needs root in a container.
#
# What is due is read from the manifests on disk, not from a clock that ticks past a minute.
# A backup that was missed because the host was off therefore runs as soon as it is back.
set -euo pipefail
here=$(dirname "$(readlink -f "$0")")
# shellcheck source=scripts/lib.sh
source "$here/lib.sh"

BACKUP_AT=${BACKUP_AT:-02:00}         # UTC, daily
BASE_EVERY_DAYS=${BASE_EVERY_DAYS:-7} # 0 turns base backups off
TEST_EVERY_DAYS=${TEST_EVERY_DAYS:-7} # 0 turns restore tests off
RETRY_MINUTES=${RETRY_MINUTES:-15}
read -ra databases <<<"${BACKUP_DATABASES:?list the databases to back up}"

finished() { # manifest -> seconds since 1970, or 0
    if [[ -f $1 ]]; then date -d "$(manifest_get "$1" finished_at)" +%s; else echo 0; fi
}

newest() { find "$1" -maxdepth 1 -name '*.json' 2>/dev/null | sort | tail -1; }

last_slot() { # the latest moment when BACKUP_AT came round
    local slot
    slot=$(date -u -d "today $BACKUP_AT" +%s)
    (($(date +%s) >= slot)) || slot=$((slot - 86400))
    echo "$slot"
}

older_than_days() { # manifest days
    (($(date +%s) - $(finished "$1") >= $2 * 86400))
}

run_due_jobs() {
    local db failed=0
    for db in "${databases[@]}"; do
        if (($(finished "$(newest "$BACKUP_ROOT/logical/$db")") < $(last_slot))); then
            "$here/backup.sh" "$db" || failed=1
        fi
    done
    if ((BASE_EVERY_DAYS > 0)) &&
        older_than_days "$(newest "$BACKUP_ROOT/base")" "$BASE_EVERY_DAYS"; then
        "$here/base-backup.sh" || failed=1
    fi
    if ((TEST_EVERY_DAYS > 0 && failed == 0)) &&
        older_than_days "$BACKUP_ROOT/restore-test.json" "$TEST_EVERY_DAYS"; then
        "$here/restore-test.sh" "${databases[0]}" || failed=1
    fi
    return "$failed"
}

date -u -d "today $BACKUP_AT" >/dev/null 2>&1 || die "BACKUP_AT is not a time" value "$BACKUP_AT"
trap 'exit 0' TERM INT
log info "backup scheduler started" daily_at "$BACKUP_AT UTC" databases "${databases[*]}"
while true; do
    pause=60
    # Called in a condition, so that one failed job does not end the loop.
    run_due_jobs || pause=$((RETRY_MINUTES * 60))
    # In the background, so that the trap above ends a long pause at once.
    sleep "$pause" &
    wait $!
done
