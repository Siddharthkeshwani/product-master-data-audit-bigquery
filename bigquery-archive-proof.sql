WITH
  change_counts AS (
    SELECT
      change_type,
      COUNT(*) AS product_keys,
      ARRAY_AGG(
        STRUCT(gtin14, market, old_fdc_id, new_fdc_id)
        ORDER BY gtin14, market
        LIMIT 1
      )[OFFSET(0)] AS example
    FROM `product-master-data-audit.product_master_audit.release_diff`
    GROUP BY change_type
  ),
  source_counts AS (
    SELECT
      MAX(IF(release_date = '2025-12-18', product_rows, NULL)) AS december_source_rows,
      MAX(IF(release_date = '2026-04-30', product_rows, NULL)) AS april_source_rows,
      MAX(IF(release_date = '2025-12-18', invalid_or_missing_gtin, NULL)) AS december_invalid_gtins,
      MAX(IF(release_date = '2026-04-30', invalid_or_missing_gtin, NULL)) AS april_invalid_gtins
    FROM `product-master-data-audit.product_master_audit.file_profile`
  ),
  raw_april_additions AS (
    SELECT
      COUNT(*) AS april_only_source_records,
      ARRAY_AGG(
        STRUCT(a.fdc_id, a.gtin, a.valid_gtin)
        ORDER BY a.fdc_id LIMIT 1
      )[SAFE_OFFSET(0)] AS example
    FROM `product-master-data-audit.product_master_audit.products` AS a
    LEFT JOIN `product-master-data-audit.product_master_audit.products` AS d
      ON a.fdc_id = d.fdc_id AND d.release_date = '2025-12-18'
    WHERE a.release_date = '2026-04-30' AND d.fdc_id IS NULL
  )
SELECT
  @@project_id AS project_id,
  @@current_job_id AS job_id,
  CURRENT_TIMESTAMP() AS executed_at_utc,
  '2025-12-18' AS december_release,
  '2026-04-30' AS april_release,
  s.december_source_rows,
  s.april_source_rows,
  s.december_invalid_gtins,
  s.april_invalid_gtins,
  additions.april_only_source_records,
  additions.example.fdc_id AS april_only_example_fdc_id,
  additions.example.gtin AS april_only_example_gtin,
  additions.example.valid_gtin AS april_only_example_valid_gtin,
  c.change_type,
  c.product_keys,
  c.example.gtin14 AS example_gtin14,
  c.example.market AS example_market,
  c.example.old_fdc_id AS example_december_fdc_id,
  c.example.new_fdc_id AS example_april_fdc_id
FROM change_counts AS c
CROSS JOIN source_counts AS s
CROSS JOIN raw_april_additions AS additions
ORDER BY c.change_type;
