-- Index problems, largest first:
--   invalid           a failed CREATE INDEX CONCURRENTLY: costs writes, never used
--   unused            no scans since statistics were last reset. Advice only: the index may
--                     serve a replica or a yearly job. Keys and constraints are left out.
--   no_spatial_index  a geometry or geography column with no GiST, SP-GiST or BRIN index
WITH candidates AS (
    SELECT
        CASE WHEN NOT x.indisvalid THEN 'invalid' ELSE 'unused' END AS problem,
        n.nspname || '.' || t.relname AS "table",
        i.relname::text AS "index",
        pg_relation_size(i.oid) AS bytes
    FROM pg_index AS x
    JOIN pg_class AS i ON i.oid = x.indexrelid
    JOIN pg_class AS t ON t.oid = x.indrelid
    JOIN pg_namespace AS n ON n.oid = t.relnamespace
    JOIN pg_stat_user_indexes AS s ON s.indexrelid = x.indexrelid
    WHERE i.relkind = 'i'
      AND (
        NOT x.indisvalid
        OR (
            s.idx_scan = 0
            AND NOT x.indisunique
            AND NOT EXISTS (SELECT FROM pg_constraint AS k WHERE k.conindid = x.indexrelid)
        )
      )

    UNION ALL

    SELECT
        'no_spatial_index',
        n.nspname || '.' || t.relname,
        a.attname::text,
        pg_table_size(t.oid)
    FROM pg_attribute AS a
    JOIN pg_class AS t ON t.oid = a.attrelid
    JOIN pg_namespace AS n ON n.oid = t.relnamespace
    JOIN pg_type AS y ON y.oid = a.atttypid
    WHERE t.relkind IN ('r', 'm')
      AND y.typname IN ('geometry', 'geography')
      AND NOT a.attisdropped
      AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'topology', 'tiger')
      AND n.nspname NOT LIKE 'pg\_%'
      AND NOT EXISTS (
          SELECT
          FROM pg_index AS x
          JOIN pg_class AS i ON i.oid = x.indexrelid
          JOIN pg_am AS m ON m.oid = i.relam
          WHERE x.indrelid = t.oid
            AND a.attnum = ANY (x.indkey)
            AND m.amname IN ('gist', 'spgist', 'brin')
      )
)

SELECT * FROM candidates
ORDER BY bytes DESC
LIMIT 100
