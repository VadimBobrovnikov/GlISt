\timing on
\set ON_ERROR_STOP on

-- 1. Union по (участок, класс) — как в текущей реализации сохранения.
DROP TABLE IF EXISTS perf.u_chunk;
CREATE TABLE perf.u_chunk AS
SELECT chunk_index, change_class,
       ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_Union(geom)), 3)) AS geom
FROM perf.components
GROUP BY chunk_index, change_class;

-- 2. Union по классу целиком — как в эталонном московском прогоне.
DROP TABLE IF EXISTS perf.u_class;
CREATE TABLE perf.u_class AS
SELECT change_class,
       ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_Union(geom)), 3)) AS geom
FROM perf.components
GROUP BY change_class;

-- 3. Проверка эквивалентности восстановленного union эталонной геометрии.
SELECT c.change_class,
       ST_Equals(c.geom, z.geom) AS equals_stored,
       ST_NumGeometries(c.geom) AS components,
       ST_NPoints(c.geom) AS npoints
FROM perf.u_class c
JOIN change_zone z
  ON z.result_territory_id = 'bd65770e-4bfe-47ae-9c67-3ac7bfb25335'
 AND z.change_class = c.change_class
ORDER BY c.change_class;

-- 4. Стоимость проверки валидности и MakeValid на готовом union.
SELECT change_class, ST_IsValid(geom) AS is_valid FROM perf.u_class ORDER BY change_class;
SELECT change_class, ST_NPoints(ST_MakeValid(geom)) AS npoints FROM perf.u_class ORDER BY change_class;

-- 5. Площадь: geography (текущий способ) против равновеликой проекции.
SELECT change_class, ST_Area(geom::geography) / 1e6 AS area_km2_geography
FROM perf.u_class ORDER BY change_class;
SELECT change_class, ST_Area(ST_Transform(geom, 6933)) / 1e6 AS area_km2_equal_area
FROM perf.u_class ORDER BY change_class;
SELECT change_class,
       ST_Area(geom::geography) - ST_Area(ST_Transform(geom, 6933)) AS diff_m2
FROM perf.u_class ORDER BY change_class;

-- 6. Упрощение для карты и сериализация GeoJSON.
SELECT change_class,
       length(ST_AsGeoJSON(ST_SimplifyPreserveTopology(geom, 0.0002))) AS geojson_len,
       ST_NPoints(ST_SimplifyPreserveTopology(geom, 0.0002)) AS simplified_npoints
FROM perf.u_class ORDER BY change_class;

-- 7. Третий проход текущей реализации: повторный union по классу над u_chunk.
SELECT change_class, ST_NPoints(ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_Union(geom)), 3))) AS npoints
FROM perf.u_chunk GROUP BY change_class ORDER BY change_class;

-- 8. Площадь по geography для построчных (участок, класс) значений.
SELECT chunk_index, change_class, ST_Area(geom::geography) / 1e6 AS area_km2
FROM perf.u_chunk ORDER BY chunk_index, change_class;
