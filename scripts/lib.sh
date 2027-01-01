# Shared by the backup and restore scripts. Source it; do not run it.
# shellcheck shell=bash

BACKUP_ROOT=${BACKUP_ROOT:-/backups}

log() { # level message [key value]...
    # One JSON object per line, like the API and the worker.
    local level=$1 message=$2 extra=''
    shift 2
    while (($# >= 2)); do
        extra+=", \"$1\": \"$(json_escape "$2")\""
        shift 2
    done
    printf '{"ts": "%s", "level": "%s", "service": "backup", "message": "%s"%s}\n' \
        "$(date -u +%FT%TZ)" "$level" "$(json_escape "$message")" "$extra" >&2
}

json_escape() {
    local s=${1//\\/\\\\}
    s=${s//\"/\\\"}
    s=${s//$'\n'/ }
    printf '%s' "${s//$'\t'/ }"
}

die() {
    trap - ERR
    log error "$@"
    exit 1
}

# Write a file so that a reader never sees half of it: standard input -> $1
write_atomic() { # file [mode]
    cat >"$1.partial"
    chmod "${2:-600}" "$1.partial"
    sync "$1.partial"
    mv -f "$1.partial" "$1"
}

# Value of a field in one of our own manifests. They hold one field per line.
manifest_get() { # file field
    sed -n "s/^ *\"$2\": \"\{0,1\}\([^\",]*\)\"\{0,1\},\{0,1\}$/\1/p" "$1"
}

# Only one backup job at a time. The lock goes away with the process, however it ends.
take_lock() {
    exec 9>"$BACKUP_ROOT/.lock"
    flock -n 9 || die "another backup job is running"
}

# Grandfather-father-son rotation. Reads backup times such as 20270101T020000Z on standard
# input and prints those to delete. It keeps the newest backup of each of the last D days,
# W weeks and M months that have one, and every backup of the last 48 hours: otherwise a backup
# taken by hand after data was damaged would push out the good one from that morning.
select_expired() { # days weeks months
    local days=$1 weeks=$2 months=$3 stamp day week month at newest='' keep
    local -A seen_day=() seen_week=() seen_month=()
    while read -r stamp; do
        [[ $stamp =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || continue
        day="${stamp:0:4}-${stamp:4:2}-${stamp:6:2}" month=${stamp:0:6} keep=0
        read -r at week < <(date -u +'%s %G-%V' \
            -d "$day ${stamp:9:2}:${stamp:11:2}:${stamp:13:2}")
        newest=${newest:-$at}
        ((newest - at > 48 * 3600)) || keep=1
        if [[ -z ${seen_day[$day]:-} ]] && ((${#seen_day[@]} < days)); then
            seen_day[$day]=1 keep=1
        fi
        if [[ -z ${seen_week[$week]:-} ]] && ((${#seen_week[@]} < weeks)); then
            seen_week[$week]=1 keep=1
        fi
        if [[ -z ${seen_month[$month]:-} ]] && ((${#seen_month[@]} < months)); then
            seen_month[$month]=1 keep=1
        fi
        ((keep)) || printf '%s\n' "$stamp"
    done < <(sort -r)
}
