-- Availability per node over the time in which the node was observed. See History.sla.
WITH limits AS (
    SELECT *
    FROM unnest(%(nodes)s::text[], %(gaps)s::int[]) AS l (node_id, max_gap)
),
results AS (
    SELECT
        r.node_id, r.at, r.latency_ms, l.max_gap,
        lead(r.at, 1, now()) OVER (PARTITION BY r.node_id ORDER BY r.at) AS next_at
    FROM monitor.check_result AS r
    JOIN limits AS l USING (node_id)
    WHERE r.at >= %(start)s AND r.status <> 'unknown'
),
observed AS (
    SELECT
        node_id,
        min(at) AS first_at,
        count(*) AS samples,
        percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95,
        tstzmultirange(tstzrange(min(at), now())) - coalesce(
            range_agg(tstzrange(at, next_at))
                FILTER (WHERE next_at - at > make_interval(secs => max_gap)),
            '{}') AS periods
    FROM results
    GROUP BY node_id
),
outages AS (
    SELECT
        i.node_id,
        range_agg(tstzrange(i.opened_at, coalesce(i.closed_at, now()))) * o.periods AS periods,
        range_agg(tstzrange(i.opened_at, coalesce(i.closed_at, now()))) AS merged
    FROM monitor.incident AS i
    JOIN observed AS o USING (node_id)
    WHERE i.severity = 'critical' AND coalesce(i.closed_at, now()) > o.first_at
    GROUP BY i.node_id, o.periods
),
totals AS (
    SELECT
        o.node_id, o.first_at, o.samples, o.p95,
        (SELECT extract(epoch FROM sum(upper(p) - lower(p))) FROM unnest(o.periods) AS p) AS seen,
        coalesce((
            SELECT extract(epoch FROM sum(upper(p) - lower(p))) FROM unnest(d.periods) AS p
        ), 0) AS down,
        coalesce((SELECT count(*) FROM unnest(d.merged)), 0) AS outages
    FROM observed AS o
    LEFT JOIN outages AS d USING (node_id)
)

SELECT
    node_id,
    first_at AS measured_from,
    samples,
    outages,
    round(down)::int AS downtime_seconds,
    round(100 * (1 - down / greatest(seen, 1)), 3)::float AS availability_pct,
    round(100 * seen / greatest(extract(epoch FROM now() - first_at), 1), 1)::float
        AS coverage_pct,
    round(p95::numeric, 1)::float AS p95_latency_ms
FROM totals
-- Nothing can be said about a node with a single result a moment ago.
WHERE seen > 0
ORDER BY node_id
