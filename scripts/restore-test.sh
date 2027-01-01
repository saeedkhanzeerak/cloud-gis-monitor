#!/usr/bin/env bash
# Prove that the newest backup of a database can be restored: restore it under a temporary
# name, check that every table in the dump arrived, and drop it again.
# The result goes to $BACKUP_ROOT/restore-test.json, where the monitor picks it up.
#
#   restore-test.sh <database>
set -euo pipefail
here=$(dirname "$(readlink -f "$0")")
# shellcheck source=scripts/lib.sh
source "$here/lib.sh"

db=${1:?usage: restore-test.sh <database>}
scratch="restore_test_$(date -u +%Y%m%d%H%M%S)"

report() { # true|false detail
    write_atomic "$BACKUP_ROOT/restore-test.json" 644 <<EOF
{
  "database": "$db",
  "finished_at": "$(date -u +%FT%TZ)",
  "ok": $1,
  "detail": "$(json_escape "$2")"
}
EOF
}

finish() {
    local status=$?
    psql -Xq -d postgres -c "SET client_min_messages = warning" \
        -c "DROP DATABASE IF EXISTS $scratch" || true
    if ((status)); then
        report false "see the log of the backup service"
        log error "restore test failed" database "$db"
    fi
}
umask 077
trap finish EXIT

dir="$BACKUP_ROOT/logical/$db"
stamp=$(find "$dir" -name '*.json' -printf '%f\n' | sort | tail -1 | sed 's/\.json$//')
"$here/restore.sh" "$db" --to "$scratch" --backup "$stamp"

expected=$(pg_restore --list "$dir/$stamp.dump" | grep -c ' TABLE DATA ' || true)
# Counts real rows, because estimates would hide an empty table.
read -r tables rows < <(psql -XAt -F' ' -d "$scratch" <<'EOF'
SELECT count(*), coalesce(sum((xpath('/row/n/text()', query_to_xml(
         format('SELECT count(*) AS n FROM %I.%I', n.nspname, c.relname), false, true, '')
       ))[1]::text::bigint), 0)
FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE c.relkind = 'r' AND n.nspname NOT IN ('pg_catalog', 'information_schema')
EOF
)
((tables >= expected)) || die "tables are missing" expected "$expected" found "$tables"
report true "$tables tables, $rows rows from $stamp"
log info "restore test passed" database "$db" backup "$stamp" tables "$tables" rows "$rows"
