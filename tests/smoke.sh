#!/usr/bin/env bash
# Checks the running Compose stack, then takes PostGIS away and restores a dropped table.
#   docker compose --profile demo up -d --build --wait && tests/smoke.sh
# It stops the database for about a minute. Do not run it against a stack that people use.
set -euo pipefail
cd "$(dirname "$0")/.."

url="http://127.0.0.1:${GISMON_PORT:-8000}"
step() { printf '\n== %s\n' "$*"; }
get() { curl -fsS --max-time 10 "$url$1"; }
field() { python3 -c "import json, sys; d = json.load(sys.stdin); print($1)"; }
psql_in() { docker compose exec -T "$1" psql -XAtq -v ON_ERROR_STOP=1 -U postgres -d gismon -c "$2"; }

wait_for() { # seconds description command...
    local deadline=$((SECONDS + $1)) what=$2
    shift 2
    until "$@" >/dev/null 2>&1; do
        ((SECONDS < deadline)) || { echo "gave up waiting: $what" >&2 && return 1; }
        sleep 2
    done
    echo "ok: $what"
}
node_is() { [[ $(get "/api/v1/nodes/$1" | field "d['status']") == "$2" ]]; }
check_is() { [[ $(get "/api/v1/nodes/$1" | field "d['checks']['$2']['status']") == "$3" ]]; }

step "Endpoints"
get /readyz
[[ $(get /api/v1/nodes.geojson | field "len(d['features'])") == 9 ]]
get / | grep -q "<title>Cloud GIS Monitor"
get /metrics | grep -q '^gismon_worker_up 1'
wait_for 60 "PostGIS check is up" check_is core-db postgres up
tile_has_content() { (($(get /tiles/nodes/0/0/0.mvt | wc -c) > 500)); }
wait_for 60 "vector tile has content" tile_has_content
for node in edge-dubai edge-nairobi edge-islamabad edge-sao-paulo; do
    wait_for 90 "$node reports" node_is "$node" up
done

step "No container runs as root"
for id in $(docker compose --profile demo ps -q); do
    users=$(docker top "$id" -eo pid,uid | awk 'NR > 1 {print $2}' | sort -u | xargs)
    echo "$(docker inspect -f '{{.Name}}' "$id"): user $users"
    [[ " $users " != *" 0 "* ]]
done

step "Backups"
wait_for 180 "first backup, base backup and restore test" check_is core-db backup up
get /api/v1/nodes/core-db | field "d['checks']['backup']"
docker compose exec -T backup cat /backups/restore-test.json | field "d['detail'] if d['ok'] else 1 / 0"

step "PostGIS goes away: live status must go on"
docker compose stop db
wait_for 90 "core-db is shown as down" check_is core-db postgres down
get /api/v1/summary >/dev/null
get /readyz | grep -q '"database":"unavailable"'
[[ $(curl -s -o /dev/null -w '%{http_code}' "$url/api/v1/sla") == 503 ]]
wait_for 120 "incident opened" bash -c "curl -fsS $url/api/v1/incidents | grep -q '\"node_id\":\"core-db\"'"
waiting=$(get /api/v1/summary | field "d['pending_results']")
echo "results waiting in Redis: $waiting"
((waiting > 0))
docker compose start db
written() { [[ $(get /api/v1/summary | field "d['pending_results']") == 0 ]]; }
wait_for 90 "waiting results were written" written
stored=$(psql_in db "SELECT count(*) FROM monitor.check_result WHERE node_id = 'core-db' AND status = 'down'")
echo "results from the outage now in PostGIS: $stored"
((stored > 0))
wait_for 120 "core-db recovered" check_is core-db postgres up

step "A dropped table comes back with a point-in-time restore"
psql_in db "CREATE TABLE public.survey AS SELECT g AS id, ST_Point(g, g, 4326) AS geom FROM generate_series(1, 50) g"
sleep 2
moment=$(psql_in db "SELECT clock_timestamp()")
sleep 2
psql_in db "DROP TABLE public.survey"
psql_in db "SELECT pg_switch_wal()"
sleep 5
# A volume left by an earlier run must be refused, not shown as if it were the new restore.
remove_restore() {
    docker compose --profile pitr rm -sf pitr >/dev/null 2>&1
    docker volume rm -f gismon_pitr >/dev/null
}
remove_restore
PITR_TIME=$moment docker compose --profile pitr up -d --wait pitr
[[ $(psql_in pitr "SELECT count(*) FROM public.survey") == 50 ]]
[[ $(psql_in db "SELECT to_regclass('public.survey') IS NULL") == t ]]
[[ $(psql_in pitr "SELECT max(at) <= '$moment' FROM monitor.check_result") == t ]]
echo "restored 50 rows as of $moment"
if PITR_TIME='2020-01-01 00:00:00+00' docker compose --profile pitr up -d --wait pitr 2>/dev/null; then
    echo "an old restore was shown under a new date" >&2
    exit 1
fi
docker compose logs pitr --no-log-prefix 2>&1 | grep -m1 "holds another restore"
remove_restore

step "All good"
