\timing on
\set ON_ERROR_STOP on

CREATE SCHEMA IF NOT EXISTS perf;

DROP TABLE IF EXISTS perf.components;
CREATE TABLE perf.components (
    chunk_index smallint NOT NULL,
    change_class text NOT NULL,
    geom geometry(Polygon, 4326) NOT NULL
);

INSERT INTO perf.components (chunk_index, change_class, geom)
WITH b AS (
    SELECT 37.290502::float8 AS w, 55.516684::float8 AS s,
           37.967428::float8 AS e, 55.957772::float8 AS n
), chunks AS (
    SELECT 1 + i * 2 + j AS chunk_index,
           ST_MakeEnvelope(
               w + i * (e - w) / 3.0, s + j * (n - s) / 2.0,
               w + (i + 1) * (e - w) / 3.0, s + (j + 1) * (n - s) / 2.0,
               4326
           ) AS box
    FROM b, generate_series(0, 2) AS i, generate_series(0, 1) AS j
), pieces AS (
    SELECT ch.chunk_index, z.change_class,
           (ST_Dump(ST_Intersection(z.geom, ch.box))).geom AS geom
    FROM change_zone z
    JOIN chunks ch ON ST_Intersects(z.geom, ch.box)
    WHERE z.result_territory_id = 'bd65770e-4bfe-47ae-9c67-3ac7bfb25335'
)
SELECT chunk_index, change_class, geom
FROM pieces
WHERE GeometryType(geom) = 'POLYGON' AND NOT ST_IsEmpty(geom);

CREATE INDEX perf_components_geom_idx ON perf.components USING gist (geom);
ANALYZE perf.components;

SELECT change_class, chunk_index, count(*) AS components, sum(ST_NPoints(geom)) AS npoints
FROM perf.components
GROUP BY change_class, chunk_index
ORDER BY change_class, chunk_index;

SELECT change_class, count(*) AS components, sum(ST_NPoints(geom)) AS npoints
FROM perf.components
GROUP BY change_class
ORDER BY change_class;

-- Эквивалентность восстановленных компонент сохранённым объединённым геометриям.
SELECT c.change_class,
       ST_Equals(ST_Union(c.geom), z.geom) AS equals_stored,
       round((ST_Area(ST_Union(c.geom)::geography) - ST_Area(z.geom::geography))::numeric, 3) AS area_diff_m2
FROM perf.components c
JOIN change_zone z
  ON z.result_territory_id = 'bd65770e-4bfe-47ae-9c67-3ac7bfb25335'
 AND z.change_class = c.change_class
GROUP BY c.change_class, z.geom
ORDER BY c.change_class;
