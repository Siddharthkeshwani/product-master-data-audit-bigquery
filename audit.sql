CREATE OR REPLACE VIEW @.file_profile AS
SELECT release_date, COUNT(*) AS product_rows, COUNT(DISTINCT fdc_id) AS distinct_fdc_ids,
       SUM(CASE WHEN COALESCE(gtin, '') = '' THEN 1 ELSE 0 END) AS missing_gtin,
       SUM(CASE WHEN valid_gtin = 0 THEN 1 ELSE 0 END) AS invalid_or_missing_gtin,
       SUM(CASE WHEN gtin LIKE '0%' THEN 1 ELSE 0 END) AS gtins_with_leading_zero,
       SUM(CASE WHEN COALESCE(description, '') = '' THEN 1 ELSE 0 END) AS missing_description
FROM @.products
GROUP BY release_date;

CREATE OR REPLACE VIEW @.product_candidates AS
WITH ranked AS (
  SELECT *, SUBSTR('00000000000000' || gtin, -14) AS gtin14,
         DENSE_RANK() OVER (
           PARTITION BY release_date, SUBSTR('00000000000000' || gtin, -14), market
           ORDER BY COALESCE(modified_date, '') DESC
         ) AS date_rank
  FROM @.products
  WHERE valid_gtin = 1 AND COALESCE(market, '') <> ''
)
SELECT * FROM ranked WHERE date_rank = 1;

CREATE OR REPLACE VIEW @.product_review AS
WITH attributes AS (
  SELECT DISTINCT release_date, gtin14, market, description, brand, owner, category,
                  ingredients, package_weight, discontinued_date
  FROM @.product_candidates
)
SELECT release_date, gtin14, market, COUNT(*) AS competing_versions
FROM attributes
GROUP BY release_date, gtin14, market
HAVING COUNT(*) > 1;

CREATE OR REPLACE VIEW @.product_master AS
WITH unambiguous AS (
  SELECT c.*, ROW_NUMBER() OVER (
    PARTITION BY c.release_date, c.gtin14, c.market ORDER BY c.fdc_id DESC
  ) AS row_choice
  FROM @.product_candidates AS c
  LEFT JOIN @.product_review AS r
    ON c.release_date = r.release_date AND c.gtin14 = r.gtin14 AND c.market = r.market
  WHERE r.gtin14 IS NULL
)
SELECT release_date, fdc_id, gtin14, market, brand, owner, description, category,
       ingredients, package_weight, modified_date, discontinued_date
FROM unambiguous
WHERE row_choice = 1;

CREATE OR REPLACE VIEW @.release_diff AS
WITH snapshots AS (
  SELECT MIN(release_date) AS old_date, MAX(release_date) AS new_date
  FROM @.products HAVING COUNT(DISTINCT release_date) > 1
), keys AS (
  SELECT gtin14, market FROM @.product_candidates GROUP BY gtin14, market
)
SELECT k.gtin14, k.market, old.fdc_id AS old_fdc_id, new_product.fdc_id AS new_fdc_id,
       old.description AS old_description, new_product.description AS new_description,
       CASE
         WHEN old_review.gtin14 IS NOT NULL OR new_review.gtin14 IS NOT NULL THEN 'review'
         WHEN old.fdc_id IS NULL THEN 'added_in_scope'
         WHEN new_product.fdc_id IS NULL THEN 'missing_in_scope'
         WHEN COALESCE(old.description, '') <> COALESCE(new_product.description, '')
           OR COALESCE(old.brand, '') <> COALESCE(new_product.brand, '')
           OR COALESCE(old.owner, '') <> COALESCE(new_product.owner, '')
           OR COALESCE(old.category, '') <> COALESCE(new_product.category, '')
           OR COALESCE(old.ingredients, '') <> COALESCE(new_product.ingredients, '')
           OR COALESCE(old.package_weight, '') <> COALESCE(new_product.package_weight, '')
           OR COALESCE(old.discontinued_date, '') <> COALESCE(new_product.discontinued_date, '')
           THEN 'attributes_changed'
         ELSE 'unchanged'
       END AS change_type
FROM keys AS k
CROSS JOIN snapshots AS d
LEFT JOIN @.product_master AS old
  ON k.gtin14 = old.gtin14 AND k.market = old.market AND old.release_date = d.old_date
LEFT JOIN @.product_master AS new_product
  ON k.gtin14 = new_product.gtin14 AND k.market = new_product.market AND new_product.release_date = d.new_date
LEFT JOIN @.product_review AS old_review
  ON k.gtin14 = old_review.gtin14 AND k.market = old_review.market AND old_review.release_date = d.old_date
LEFT JOIN @.product_review AS new_review
  ON k.gtin14 = new_review.gtin14 AND k.market = new_review.market AND new_review.release_date = d.new_date;

CREATE OR REPLACE VIEW @.retailer_feed AS
SELECT p.*
FROM @.product_master AS p
JOIN @.market_reference AS r ON p.market = r.market
WHERE p.release_date = (SELECT MAX(release_date) FROM @.products)
  AND COALESCE(p.discontinued_date, '') = ''
  AND COALESCE(p.description, '') <> '';

CREATE OR REPLACE VIEW @.mapping_copy_diff AS
SELECT COALESCE(m.retailer_sku, c.retailer_sku) AS retailer_sku,
       m.gtin14 AS legacy_gtin14, c.gtin14 AS regional_gtin14,
       CASE
         WHEN c.retailer_sku IS NULL THEN 'Missing in regional copy'
         WHEN m.retailer_sku IS NULL THEN 'Only in regional copy'
         ELSE 'Conflicting mapping'
       END AS difference
FROM @.legacy_mapping AS m
FULL OUTER JOIN @.regional_mapping_copy AS c ON m.retailer_sku = c.retailer_sku
WHERE m.retailer_sku IS NULL OR c.retailer_sku IS NULL
   OR m.gtin14 <> c.gtin14 OR m.market <> c.market;

CREATE OR REPLACE VIEW @.canonical_mapping AS
SELECT m.retailer_sku, m.gtin14, m.market, p.fdc_id
FROM @.legacy_mapping AS m
JOIN @.retailer_feed AS p ON m.gtin14 = p.gtin14 AND m.market = p.market;

CREATE OR REPLACE VIEW @.migration_reconciliation AS
WITH checks AS (
  SELECT o.consumer, o.line_id, o.units, o.amount_cents,
         COUNT(DISTINCT m.gtin14 || '|' || m.market) AS legacy_keys,
         COUNT(DISTINCT c.gtin14 || '|' || c.market) AS canonical_keys,
         COUNT(c.fdc_id) AS joined_rows
  FROM @.orders AS o
  LEFT JOIN @.legacy_mapping AS m ON o.retailer_sku = m.retailer_sku
  LEFT JOIN @.canonical_mapping AS c ON o.retailer_sku = c.retailer_sku
  GROUP BY o.consumer, o.line_id, o.units, o.amount_cents
)
SELECT consumer, COUNT(*) AS order_lines,
       SUM(units) AS before_units, SUM(units * joined_rows) AS after_units,
       SUM(amount_cents) AS before_cents, SUM(amount_cents * joined_rows) AS after_cents,
       SUM(CASE WHEN legacy_keys <> 1 OR canonical_keys <> 1 OR joined_rows <> 1
                THEN 1 ELSE 0 END) AS failed_lines
FROM checks
GROUP BY consumer;

CREATE OR REPLACE VIEW @.retirement_gate AS
SELECT COALESCE(s.consumer, r.consumer) AS consumer,
       COALESCE(s.owner, 'Owner unassigned') AS owner,
       r.order_lines, r.before_cents, r.after_cents, r.failed_lines,
       CASE
         WHEN s.consumer IS NULL THEN 'Assign owner'
         WHEN COALESCE(s.uses_canonical, 0) <> 1 THEN 'Pending migration'
         WHEN r.consumer IS NULL THEN 'Provide reconciliation'
         WHEN r.failed_lines > 0 OR r.before_cents <> r.after_cents
              OR r.before_units <> r.after_units THEN 'Fix reconciliation'
         WHEN COALESCE(s.signed_off, 0) <> 1 THEN 'Pending sign-off'
         ELSE 'Ready'
       END AS status
FROM @.consumer_status AS s
FULL OUTER JOIN @.migration_reconciliation AS r ON s.consumer = r.consumer;
