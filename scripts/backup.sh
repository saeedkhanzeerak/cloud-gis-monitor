#!/usr/bin/env bash
# Logical backup of each database with pg_dump, then rotation.
#
#   backup.sh [database...]        default: $BACKUP_DATABASES
#
# Connects with the usual PGHOST, PGUSER and PGPASSWORD. Writes, under $BACKUP_ROOT/logical/<db>/:
#   <time>.dump          pg_dump custom format, compressed
#   <time>.globals.sql   roles and grants, without passwords
#   <time>.json          manifest: written last, so a backup without one is not a backup
set -Eeuo pipefail
# shellcheck source=scripts/lib.sh
source "$(dirname "$(readlink -f "$0")")/lib.sh"

KEEP_DAILY=${KEEP_DAILY:-7} KEEP_WEEKLY=${KEEP_WEEKLY:-4} KEEP_MONTHLY=${KEEP_MONTHLY:-6}

backup() {
    local db=$1 dir="$BACKUP_ROOT/logical/$1" stamp started start_s=$SECONDS
    [[ $db =~ ^[A-Za-z0-9_-]+$ ]] || die "unsupported database name" database "$db"
    # The monitor reads the manifests as another user. The dumps stay private (see umask).
    install -d -m 755 "$BACKUP_ROOT/logical" "$dir"
    rm -f "$dir"/*.partial # left by a job that was killed
    stamp=$(date -u +%Y%m%dT%H%M%SZ) started=$(date -u +%FT%TZ)
    local dump="$dir/$stamp.dump"
    [[ ! -e $dump ]] || die "a backup with this time exists" file "$dump"

    # Running out of space half way would also stop WAL archiving, so check first.
    local previous need free
    previous=$(find "$dir" -name '*.dump' -printf '%f %s\n' | sort | tail -1 | cut -d' ' -f2)
    need=$((${previous:-0} * 3 / 2)) free=$(df -PB1 "$dir" | awk 'NR == 2 {print $4}')
    ((free > need)) || die "not enough space for a backup" need "$need" free "$free"

    pg_dumpall --globals-only --no-role-passwords | write_atomic "$dir/$stamp.globals.sql"
    pg_dump --format=custom --dbname="$db" --file="$dump.partial"
    # Reads the whole archive back, so a truncated or damaged file is caught now.
    pg_restore --file=/dev/null "$dump.partial"
    sync "$dump.partial"
    mv "$dump.partial" "$dump"

    local bytes sha version seconds
    bytes=$(stat -c %s "$dump") sha=$(sha256sum "$dump" | cut -d' ' -f1)
    version=$(psql -XAtd "$db" -c 'SHOW server_version_num')
    seconds=$((SECONDS - start_s))
    write_atomic "$dir/$stamp.json" 644 <<EOF
{
  "database": "$db",
  "file": "$stamp.dump",
  "started_at": "$started",
  "finished_at": "$(date -u +%FT%TZ)",
  "seconds": $seconds,
  "bytes": $bytes,
  "sha256": "$sha",
  "server_version": "$version"
}
EOF
    log info "backup finished" database "$db" file "$dump" bytes "$bytes" seconds "$seconds"
}

rotate() {
    local dir="$BACKUP_ROOT/logical/$1" stamp
    while read -r stamp; do
        # The manifest goes first: what remains is then clearly not a backup.
        rm -f "$dir/$stamp.json"
        rm -f "$dir/$stamp.dump" "$dir/$stamp.globals.sql"
        log info "old backup removed" database "$1" backup "$stamp"
    done < <(find "$dir" -name '*.json' -printf '%f\n' | sed 's/\.json$//' |
        select_expired "$KEEP_DAILY" "$KEEP_WEEKLY" "$KEEP_MONTHLY")
}

main() {
    local -a databases=("$@")
    ((${#databases[@]})) || read -ra databases <<<"${BACKUP_DATABASES:?list the databases to back up}"
    take_lock
    local db
    for db in "${databases[@]}"; do
        backup "$db"
        rotate "$db" # only reached after a good backup, because of set -e
    done
}

umask 077
trap 'log error "backup failed" line "$LINENO"' ERR
main "$@"
