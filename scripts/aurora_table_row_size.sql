-- Aurora PostgreSQL: bytes per row of the largest tables (read-only, any time of day).
-- Converts rows written/s (Performance Insights, Collection 2) into write bytes/s.
-- Run: psql "host=<endpoint> user=<user with pg_monitor> dbname=<database> sslmode=require" -f aurora_table_row_size.sql
-- Output: aurora_table_row_size.csv. Reads catalog statistics only (no table rows).
\set ON_ERROR_STOP on
\pset footer off
\pset format csv
\o aurora_table_row_size.csv
WITH roots AS (
  SELECT c.oid, n.nspname, c.relname, c.relkind
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relkind IN ('r','p') AND NOT c.relispartition
    AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%'
), leaves AS (
  SELECT r.oid AS root, COALESCE(t.relid, r.oid) AS relid
  FROM roots r LEFT JOIN LATERAL pg_partition_tree(r.oid) t ON r.relkind = 'p' AND t.isleaf
)
SELECT r.nspname AS schema, r.relname AS table_name,
       count(*) FILTER (WHERE r.relkind = 'p') AS partitions,
       sum(c.reltuples)::bigint AS est_rows,
       sum(pg_total_relation_size(l.relid)) AS total_bytes,
       sum(pg_relation_size(l.relid)) AS heap_bytes,
       sum(pg_indexes_size(l.relid)) AS index_bytes,
       round(sum(pg_relation_size(l.relid)) / NULLIF(sum(c.reltuples), 0)) AS heap_bytes_per_row,
       round(sum(pg_total_relation_size(l.relid)) / NULLIF(sum(c.reltuples), 0)) AS total_bytes_per_row,
       (SELECT count(*) FROM pg_index i WHERE i.indrelid = r.oid) AS indexes,
       (SELECT count(*) FROM pg_attribute a WHERE a.attrelid = r.oid AND a.attnum > 0 AND NOT a.attisdropped) AS columns
FROM roots r JOIN leaves l ON l.root = r.oid JOIN pg_class c ON c.oid = l.relid
GROUP BY r.oid, r.nspname, r.relname, r.relkind
ORDER BY total_bytes DESC
LIMIT 50;
\o
\pset format aligned
\echo 'Done. File: aurora_table_row_size.csv'
