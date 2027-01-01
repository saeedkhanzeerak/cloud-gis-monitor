-- The 50 largest user tables. bloat_pct is filled in by pgstattuple when it is installed;
-- dead_pct comes from the statistics collector and costs nothing.
SELECT
    c.oid::bigint AS oid,
    n.nspname || '.' || c.relname AS "table",
    pg_table_size(c.oid) AS bytes,
    s.n_live_tup AS live_rows,
    s.n_dead_tup AS dead_rows,
    round(100.0 * s.n_dead_tup / greatest(s.n_live_tup + s.n_dead_tup, 1), 1)::float AS dead_pct,
    NULL::float AS bloat_pct,
    s.seq_scan AS seq_scans,
    coalesce(s.idx_scan, 0) AS index_scans,
    round(100.0 * s.idx_scan / nullif(s.seq_scan + s.idx_scan, 0), 1)::float AS index_use_pct,
    greatest(s.last_vacuum, s.last_autovacuum)::text AS last_vacuum
FROM pg_stat_user_tables AS s
JOIN pg_class AS c ON c.oid = s.relid
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'm')
ORDER BY pg_table_size(c.oid) DESC
LIMIT 50
