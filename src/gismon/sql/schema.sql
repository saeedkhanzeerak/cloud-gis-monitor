-- Applied by the worker whenever it connects. Every statement can be run again safely.
CREATE SCHEMA IF NOT EXISTS monitor;

CREATE TABLE IF NOT EXISTS monitor.node (
    id text PRIMARY KEY,
    name text NOT NULL,
    kind text NOT NULL,
    region text NOT NULL,
    upstream text,
    active boolean NOT NULL DEFAULT true,
    status text NOT NULL DEFAULT 'unknown',
    geom geometry(Point, 4326) NOT NULL
);
CREATE INDEX IF NOT EXISTS node_geom_idx ON monitor.node USING gist (geom);

-- One partition per day, so old results are dropped as files. Deleting rows instead would
-- give this monitor the very table bloat that it watches for.
CREATE TABLE IF NOT EXISTS monitor.check_result (
    at timestamptz NOT NULL,
    id uuid NOT NULL,
    node_id text NOT NULL,
    check_name text NOT NULL,
    status text NOT NULL,
    latency_ms real,
    message text NOT NULL,
    data jsonb NOT NULL,
    PRIMARY KEY (at, id)
) PARTITION BY RANGE (at);
CREATE INDEX IF NOT EXISTS check_result_series_idx
    ON monitor.check_result (node_id, check_name, at DESC) INCLUDE (status, latency_ms);

CREATE TABLE IF NOT EXISTS monitor.incident (
    id uuid PRIMARY KEY,
    node_id text NOT NULL,
    check_name text NOT NULL,
    severity text NOT NULL,
    opened_at timestamptz NOT NULL,
    closed_at timestamptz,
    message text NOT NULL
);
CREATE INDEX IF NOT EXISTS incident_opened_idx ON monitor.incident (opened_at DESC);

CREATE OR REPLACE FUNCTION monitor.ensure_partition(day date) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    part text := 'check_result_' || to_char(day, 'YYYYMMDD');
BEGIN
    IF to_regclass('monitor.' || part) IS NULL THEN
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS monitor.%I PARTITION OF monitor.check_result
             FOR VALUES FROM (%L) TO (%L)',
            part, day::timestamp AT TIME ZONE 'UTC', (day + 1)::timestamp AT TIME ZONE 'UTC');
    END IF;
END $$;

CREATE OR REPLACE FUNCTION monitor.drop_old_partitions(keep_days int) RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
    part text;
    dropped int := 0;
    oldest text := to_char((now() AT TIME ZONE 'UTC')::date - keep_days, 'YYYYMMDD');
BEGIN
    FOR part IN
        SELECT c.relname
        FROM pg_inherits AS h
        JOIN pg_class AS c ON c.oid = h.inhrelid
        WHERE h.inhparent = 'monitor.check_result'::regclass
          AND right(c.relname, 8) < oldest
    LOOP
        EXECUTE format('DROP TABLE monitor.%I', part);
        dropped := dropped + 1;
    END LOOP;
    RETURN dropped;
END $$;
