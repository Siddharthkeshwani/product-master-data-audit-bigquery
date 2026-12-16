SELECT
  @@project_id AS project_id,
  @@current_job_id AS job_id,
  CURRENT_TIMESTAMP() AS executed_at_utc,
  f.product_rows AS usda_product_rows,
  f.gtins_with_leading_zero,
  r.consumer,
  r.order_lines,
  r.before_units,
  r.after_units,
  r.before_cents,
  r.after_cents,
  r.failed_lines,
  g.status AS retirement_status
FROM `product-master-data-audit.product_master_audit_pilot.migration_reconciliation` AS r
JOIN `product-master-data-audit.product_master_audit_pilot.retirement_gate` AS g
  USING (consumer)
CROSS JOIN `product-master-data-audit.product_master_audit_pilot.file_profile` AS f
ORDER BY r.consumer;
