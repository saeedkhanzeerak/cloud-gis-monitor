#!/usr/bin/env bash
# Runs once, when the data directory is created.
set -euo pipefail

psql -v ON_ERROR_STOP=1 -v password="${GISMON_DB_PASSWORD:?}" -U "$POSTGRES_USER" -d postgres <<'EOF'
CREATE ROLE gismon LOGIN PASSWORD :'password';
-- Enough to read statistics and table bloat, without access to the data itself.
GRANT pg_monitor TO gismon;
CREATE DATABASE gismon OWNER gismon;
EOF
# Creating PostGIS needs a superuser, so it happens here and not in the application.
psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d gismon <<'EOF'
CREATE EXTENSION postgis;
CREATE EXTENSION pgstattuple;
EOF

# pg_basebackup connects as a replication client, which the default rules do not allow.
echo "host replication $POSTGRES_USER all scram-sha-256" >>"$PGDATA/pg_hba.conf"
