#!/usr/bin/env bash
# Restore a logical backup.
#
#   restore.sh <database> --list
#   restore.sh <database> --to <new database> [--backup <time>]
#   restore.sh <database> --replace            [--backup <time>]
#
# --to restores beside the live database, which stays untouched. --replace restores under a
# temporary name first and swaps the names only when that worked; the old database is kept as
# <database>_before_<time>, for you to drop. The newest backup is used unless --backup is given.
set -Eeuo pipefail
# shellcheck source=scripts/lib.sh
source "$(dirname "$(readlink -f "$0")")/lib.sh"

usage() {
    sed -n '4,6s/^# *//p' "$0" >&2
    exit 2
}

sql() { psql -XAtq -v ON_ERROR_STOP=1 -d postgres "$@"; }

exists() {
    [[ $(sql -v name="$1" <<<"SELECT count(*) FROM pg_database WHERE datname = :'name'") == 1 ]]
}

restore_into() { # dump database
    sql -v name="$2" <<<'CREATE DATABASE :"name" TEMPLATE template0'
    if ! pg_restore --exit-on-error --jobs="${RESTORE_JOBS:-2}" --dbname="$2" "$1"; then
        sql -v name="$2" <<<'DROP DATABASE :"name"'
        die "restore failed; nothing was changed" database "$2"
    fi
    # A dump carries no statistics, and without them the first queries are slow.
    psql -Xq -d "$2" -c ANALYZE
}

swap() { # new database, live name, name for the old one
    if exists "$2"; then
        # A rename needs the database to itself. Applications reconnect by themselves.
        sql -v db="$2" <<'EOF'
ALTER DATABASE :"db" ALLOW_CONNECTIONS false;
SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :'db' \g /dev/null
EOF
        # Both renames or neither. The owner is not part of a dump, so copy it.
        if ! sql -v new="$1" -v db="$2" -v old="$3" <<'EOF'; then
BEGIN;
SELECT format('ALTER DATABASE %I OWNER TO %I', :'new', pg_get_userbyid(datdba))
FROM pg_database WHERE datname = :'db' \gexec
ALTER DATABASE :"db" RENAME TO :"old";
ALTER DATABASE :"new" RENAME TO :"db";
COMMIT;
EOF
            sql -v db="$2" <<<'ALTER DATABASE :"db" ALLOW_CONNECTIONS true'
            die "could not swap the databases; the live one is unchanged" restored_as "$1"
        fi
        sql -v old="$3" <<<'ALTER DATABASE :"old" ALLOW_CONNECTIONS true'
        log info "restored; the old database was kept" database "$2" kept_as "$3"
    else
        sql -v new="$1" -v db="$2" <<<'ALTER DATABASE :"new" RENAME TO :"db"'
        log info "restored" database "$2"
    fi
}

main() {
    (($# >= 2)) || usage
    local db=$1 target='' replace=0 stamp='' list=0
    shift
    while (($#)); do
        case $1 in
        --to | --backup)
            (($# >= 2)) || usage
            if [[ $1 == --to ]]; then target=$2; else stamp=$2; fi
            shift 2
            ;;
        --replace) replace=1 && shift ;;
        --list) list=1 && shift ;;
        *) usage ;;
        esac
    done
    local dir="$BACKUP_ROOT/logical/$db" m
    [[ -d $dir ]] || die "no backups of this database" database "$db"

    if ((list)); then
        for m in "$dir"/*.json; do
            printf '%s  %12s bytes\n' "$(basename "$m" .json)" "$(manifest_get "$m" bytes)"
        done
        return
    fi
    # Exactly one of --to and --replace.
    [[ (-n $target && $replace == 0) || (-z $target && $replace == 1) ]] || usage

    [[ -n $stamp ]] ||
        stamp=$(find "$dir" -name '*.json' -printf '%f\n' | sort | tail -1 | sed 's/\.json$//')
    local manifest="$dir/$stamp.json" dump="$dir/$stamp.dump"
    [[ -n $stamp && -f $manifest && -f $dump ]] ||
        die "no such backup" database "$db" backup "$stamp"
    sha256sum --check --status <<<"$(manifest_get "$manifest" sha256)  $dump" ||
        die "the file does not match its checksum" file "$dump"

    if ((replace)); then
        local now
        now=$(date -u +%Y%m%d%H%M%S)
        restore_into "$dump" "${db}_restoring_$now"
        swap "${db}_restoring_$now" "$db" "${db}_before_$now"
    else
        ! exists "$target" || die "database exists; choose another name" database "$target"
        restore_into "$dump" "$target"
        log info "restored" database "$target" backup "$stamp"
    fi
}

trap 'log error "restore failed" line "$LINENO"' ERR
main "$@"
