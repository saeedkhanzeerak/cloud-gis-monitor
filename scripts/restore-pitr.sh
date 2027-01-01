#!/usr/bin/env bash
# Point-in-time restore: bring the whole server back as it was at a given moment, from the
# last base backup before it plus the archived WAL.
#
#   restore-pitr.sh --pgdata <empty directory> [--time '2027-01-01 12:30:00+00'] [--start]
#
# Without --time it replays all archived WAL. --start then runs PostgreSQL on the result.
# It never writes into a directory that already holds files, so the live server is safe.
set -Eeuo pipefail
# shellcheck source=scripts/lib.sh
source "$(dirname "$(readlink -f "$0")")/lib.sh"

usage() {
    sed -n '5s/^# *//p' "$0" >&2
    exit 2
}

pgdata='' target='' start=0
while (($#)); do
    case $1 in
    --pgdata | --time)
        (($# >= 2)) || usage
        if [[ $1 == --time ]]; then target=$2; else pgdata=$2; fi
        shift 2
        ;;
    --start) start=1 && shift ;;
    *) usage ;;
    esac
done
[[ -n $pgdata ]] || usage
trap 'log error "point-in-time restore failed" line "$LINENO"' ERR

# Archiving stays off: a restored copy must not write into the archive of the live server.
run_postgres() { exec postgres -D "$pgdata" -c archive_mode=off -c listen_addresses='*'; }

wanted=${target:-the end of the archive}
if ((start)) && [[ -f $pgdata/restored-to && ! -e $pgdata/.restore-incomplete ]]; then
    # The container was restarted. Carry on, unless another moment is asked for now: showing an
    # old restore under a new date would be worse than an error.
    [[ $(<"$pgdata/restored-to") == "$wanted" ]] ||
        die "this directory holds another restore; empty it first" \
            pgdata "$pgdata" holds "$(<"$pgdata/restored-to")" wanted "$wanted"
    log info "already restored; starting PostgreSQL" pgdata "$pgdata" to "$wanted"
    run_postgres
fi

mkdir -p "$pgdata"
[[ -z $(ls -A "$pgdata") ]] || die "directory is not empty" pgdata "$pgdata"
chmod 700 "$pgdata"

target_s=$(date +%s)
if [[ -n $target ]]; then
    target_s=$(date -u -d "$target" +%s) || die "cannot read this time" time "$target"
fi

# The newest base backup that had finished by then.
base=''
while read -r manifest; do
    if (($(date -d "$(manifest_get "$manifest" finished_at)" +%s) <= target_s)); then
        base=${manifest%.json}
        break
    fi
done < <(find "$BACKUP_ROOT/base" -maxdepth 1 -name '*.json' | sort -r)
[[ -n $base ]] || die "no base backup finished before this time" time "${target:-now}"
(($(find "$base" -name '*.tar.gz' | wc -l) == 2)) ||
    die "this server uses tablespaces; restore it by hand" base "$base"
log info "restoring" base "$(basename "$base")" to "$wanted"

touch "$pgdata/.restore-incomplete"
tar -xzf "$base/base.tar.gz" -C "$pgdata"
tar -xzf "$base/pg_wal.tar.gz" -C "$pgdata/pg_wal"
cp "$base/backup_manifest" "$pgdata/backup_manifest"
# Compares every file with the checksums that the server wrote during the backup.
pg_verifybackup --quiet --ignore=.restore-incomplete "$pgdata"

{
    echo "restore_command = 'f=\"$BACKUP_ROOT/wal/%f\"; if [ -f \"\$f.gz\" ]; then gunzip -c \"\$f.gz\" > \"%p\"; else cp \"\$f\" \"%p\" 2>/dev/null; fi'"
    echo "recovery_target_action = 'promote'"
    [[ -z $target ]] || echo "recovery_target_time = '$(date -u -d "$target" '+%F %T.%6N+00')'"
} >>"$pgdata/postgresql.auto.conf"
touch "$pgdata/recovery.signal"
echo "$wanted" >"$pgdata/restored-to"
rm "$pgdata/.restore-incomplete"
log info "files restored; PostgreSQL will now replay the WAL" pgdata "$pgdata"

((start)) && run_postgres
echo "Now start it, with archiving off:  postgres -D $pgdata -c archive_mode=off" >&2
