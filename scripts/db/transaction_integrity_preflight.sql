-- Run unchanged before and after in separate sessions with full SELECT access.
-- Compare every result, including the index definition. No unit data is emitted.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL row_security = off; -- fail if rows would be filtered
SET LOCAL timezone = 'UTC';
SET LOCAL datestyle = 'ISO, YMD';
SET LOCAL intervalstyle = 'iso_8601';
SET LOCAL extra_float_digits = 3;
SET LOCAL bytea_output = 'hex';

SELECT source, grouping(source) AS is_total, count(*) AS rows,
       count(id) AS nonnull_ids, count(DISTINCT id) AS distinct_ids
FROM public.property_transactions_v2
GROUP BY GROUPING SETS ((source), ())
ORDER BY is_total, source;

SELECT pg_get_indexdef(indexrelid) AS definition, indisvalid, indisready
FROM pg_index
WHERE indrelid = 'public.property_transactions_v2'::regclass AND indisunique
ORDER BY definition;

-- Fixed-length per-row hashes bound memory for large exports. Sort within
-- 256 buckets so heap order cannot affect the identity or full-content proof.
WITH hashes AS (
    SELECT encode(sha256(convert_to(coalesce(to_jsonb(t.id)::text, 'null'), 'UTF8')), 'hex') AS identity_hash,
           encode(sha256(convert_to(to_jsonb(t)::text, 'UTF8')), 'hex') AS row_hash
    FROM public.property_transactions_v2 t
)
SELECT left(identity_hash, 2) AS bucket, count(*) AS rows,
       encode(sha256(convert_to(string_agg(identity_hash, '' ORDER BY identity_hash COLLATE "C"), 'UTF8')), 'hex') AS ids_sha256,
       encode(sha256(convert_to(string_agg(row_hash, '' ORDER BY row_hash COLLATE "C"), 'UTF8')), 'hex') AS content_sha256
FROM hashes
GROUP BY 1 ORDER BY 1;
COMMIT;
