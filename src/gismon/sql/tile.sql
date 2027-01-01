-- Two layers in one vector tile: "nodes" (points) and "links" (edge collector to its server).
WITH bounds AS (
    SELECT ST_TileEnvelope(%(z)s, %(x)s, %(y)s) AS tile
),
-- A wider box than the tile, so symbols on a tile edge are not cut in half.
search AS (
    SELECT tile, ST_Transform(ST_Intersection(
        ST_Expand(tile, (ST_XMax(tile) - ST_XMin(tile)) / 16),
        ST_MakeEnvelope(-20037508, -20037508, 20037508, 20037508, 3857)), 4326) AS box
    FROM bounds
),
nodes AS (
    SELECT
        n.id, n.name, n.kind, n.region, n.status,
        ST_AsMVTGeom(ST_Transform(n.geom, 3857), s.tile, 4096, 256) AS geom
    FROM monitor.node AS n, search AS s
    WHERE n.active AND n.geom && s.box
),
links AS (
    SELECT
        a.id AS source, b.id AS target, a.status,
        ST_AsMVTGeom(
            ST_Transform(ST_MakeLine(a.geom, b.geom), 3857), s.tile, 4096, 256) AS geom
    FROM monitor.node AS a
    JOIN monitor.node AS b ON b.id = a.upstream
    CROSS JOIN search AS s
    WHERE a.active AND b.active AND ST_MakeLine(a.geom, b.geom) && s.box
)

SELECT
    (SELECT coalesce(ST_AsMVT(nodes, 'nodes'), '') FROM nodes WHERE geom IS NOT NULL)
    || (SELECT coalesce(ST_AsMVT(links, 'links'), '') FROM links WHERE geom IS NOT NULL) AS tile
