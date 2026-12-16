"""Run the audit locally or prepare a BigQuery Cloud Shell deployment bundle."""

import argparse
import csv
import json
import re
import sqlite3
import zipfile
from html import escape
from pathlib import Path

from prepare import ROOT, STAGING

EVIDENCE = ROOT / "evidence"
INTEGER_FIELDS = {
    "valid_gtin", "units", "amount_cents", "uses_canonical", "signed_off",
    "rows_scanned", "rows_selected", "row_count", "null_count",
    "distinct_count",
}
CORE_TABLES = (
    "products", "source_manifest", "legacy_mapping", "orders", "consumer_status",
    "market_reference", "release_policy", "regional_mapping_copy",
)
CATALOGUE = (
    ("products", "External provider", "High", "Official USDA branded food snapshots", "USDA FoodData Central", "Per USDA archive release", "Data steward reviews scoped input", "Product master", "Automate"),
    ("source_manifest", "Reference", "High", "Version, source URL and SHA-256 for each file", "Demo data steward", "Every download", "Check archive identity", "Audit evidence", "Retain"),
    ("legacy_mapping", "Mapping", "High", "Links retailer SKU to GTIN and market", "Demo catalog owner", "On SKU change", "Consumer owners sign off after reconciliation", "Sales extract | Inventory export", "Decommission after all sign-offs"),
    ("regional_mapping_copy", "Mapping", "High", "Subset of the legacy mapping; compare keys before cutover", "Demo regional analyst", "Manual copy", "Catalog owner reviews missing SKUs", "Demo regional analyst", "Consolidate after comparing keys"),
    ("orders", "Transactional", "High", "One row per simulated retailer order line", "Demo retail operations", "Per order export", "Validate unique line IDs", "Migration reconciliation", "Retain"),
    ("consumer_status", "Operational parameter", "High", "Controls retirement eligibility and records sign-off state", "Demo rollout lead", "At each migration milestone", "Consumer owner approves their own cutover", "Retirement gate", "Retain"),
    ("market_reference", "Reference", "High", "Maps standard market names to country codes", "Demo data steward", "On market change", "Catalog owner approves approved markets", "Canonical mapping", "Retain"),
    ("release_policy", "Reference", "High", "Documents publication and retirement rules implemented in SQL", "Demo governance lead", "On policy change", "Governance lead approves policy updates", "Product master | Retirement gate", "Retain"),
    ("product_master", "Master", "High", "Canonical GTIN–market records built from reviewed provider snapshots", "Demo product data steward", "Per USDA archive release", "Review conflicting candidates", "Canonical mapping | Release comparison", "Retain"),
)
QUERIES = {
    "file_profile": "SELECT * FROM file_profile ORDER BY release_date",
    "release_summary": "SELECT change_type, COUNT(*) AS products FROM release_diff GROUP BY change_type ORDER BY change_type",
    "release_diff": "SELECT * FROM release_diff ORDER BY change_type, gtin14, market",
    "product_review": "SELECT * FROM product_review ORDER BY release_date, gtin14, market",
    "retailer_feed": "SELECT * FROM retailer_feed ORDER BY gtin14, market",
    "mapping_copy_diff": "SELECT * FROM mapping_copy_diff ORDER BY retailer_sku",
    "migration_reconciliation": "SELECT * FROM migration_reconciliation ORDER BY consumer",
    "retirement_gate": "SELECT * FROM retirement_gate ORDER BY consumer",
}


def read_table(table):
    with (STAGING / f"{table}.csv").open(encoding="utf-8", newline="") as file:
        reader = csv.reader(file)
        return next(reader), list(reader)


def write_table(path, headers, rows):
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(headers)
        writer.writerows(rows)


def build_catalogue():
    write_table(STAGING / "metadata_catalogue.csv", (
        "asset", "classification", "confidence", "evidence", "owner", "refresh",
        "approval", "downstream_consumers", "disposition_recommendation",
    ), CATALOGUE)
    profiles = []
    for table in CORE_TABLES:
        headers, rows = read_table(table)
        for index, field in enumerate(headers):
            values = [row[index] for row in rows]
            distinct = sorted({value for value in values if value})
            profiles.append((
                table, field, "INTEGER" if field in INTEGER_FIELDS else "STRING",
                len(rows), values.count(""), len(distinct), " | ".join(distinct[:3])[:240],
            ))
    write_table(STAGING / "column_profile.csv", (
        "asset", "column_name", "load_type", "row_count", "null_count",
        "distinct_count", "sample_values",
    ), profiles)


def local_audit():
    with sqlite3.connect(":memory:") as connection:
        for table in (*CORE_TABLES, "metadata_catalogue", "column_profile"):
            headers, rows = read_table(table)
            definitions = ", ".join(
                f'{field} {"INTEGER" if field in INTEGER_FIELDS else "TEXT"}' for field in headers
            )
            connection.execute(f"CREATE TABLE {table} ({definitions})")
            placeholders = ", ".join("?" for _ in headers)
            connection.executemany(
                f"INSERT INTO {table} VALUES ({placeholders})",
                ([value if value else None for value in row] for row in rows),
            )
        sql = (ROOT / "audit.sql").read_text(encoding="utf-8")
        connection.executescript(sql.replace("@.", "").replace("CREATE OR REPLACE VIEW", "CREATE VIEW"))
        evidence = {}
        for name, query in QUERIES.items():
            cursor = connection.execute(query)
            headers = [field[0] for field in cursor.description]
            rows = cursor.fetchall()
            write_table(EVIDENCE / f"{name}.csv", headers, rows)
            evidence[name] = (headers, rows)
        connection.execute(
            "UPDATE consumer_status SET uses_canonical = 1, signed_off = 1 WHERE consumer = ?",
            ("Inventory export",),
        )
        cursor = connection.execute(QUERIES["retirement_gate"])
        headers = [field[0] for field in cursor.description]
        rows = cursor.fetchall()
        write_table(EVIDENCE / "retirement_after_signoff.csv", headers, rows)
        evidence["retirement_after_signoff"] = (headers, rows)
        return evidence


def write_demo(evidence):
    gate = evidence["retirement_gate"][1]
    status = "Ready for retirement" if gate and all(row[-1] == "Ready" for row in gate) else "Retirement blocked"
    titles = {
        "retirement_gate": "Consumer sign-off",
        "migration_reconciliation": "Order reconciliation",
        "retirement_after_signoff": "What if Inventory migrates and signs off?",
        "release_summary": "Changes between USDA releases",
        "file_profile": "Source quality checks",
        "mapping_copy_diff": "Regional mapping copy exceptions",
        "release_diff": "Product changes by GTIN and market",
    }
    sections = []
    profile_rows = evidence["file_profile"][1]
    if len(profile_rows) == 1:
        subtitle = f"USDA Branded Foods API pilot · {profile_rows[0][0]} · Local SQL evidence"
        sections.append("<section><h2>Release comparison</h2><p>Requires both historical archives. This pilot uses one current USDA API capture.</p></section>")
    else:
        dates = " and ".join(row[0] for row in profile_rows)
        subtitle = f"USDA Branded Foods archives · {dates} · Local SQL evidence"
    for name, title in titles.items():
        if name in {"release_summary", "release_diff"} and len(profile_rows) < 2:
            continue
        headers, rows = evidence[name]
        if name == "release_diff":
            rows = [row for row in rows if row[-1] == "attributes_changed"][:12]
        header_html = "".join(f"<th>{escape(field.replace('_', ' ').title())}</th>" for field in headers)
        body_html = "".join(
            "<tr>" + "".join(f"<td>{escape(str(value) if value is not None else '—')}</td>" for value in row) + "</tr>"
            for row in rows
        )
        sections.append(
            f'<section><h2>{title}</h2><div class="scroll"><table><thead><tr>{header_html}</tr></thead>'
            f'<tbody>{body_html}</tbody></table></div><a href="{name}.csv">Download full CSV</a></section>'
        )
    sections_html = "\n".join(sections)
    page = f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Product Master Data Audit</title>
<style>
*{{box-sizing:border-box}} body{{margin:0;background:#f5f6f3;color:#162923;font:15px/1.55 "Segoe UI",sans-serif}}
main{{max-width:1120px;margin:auto;padding:36px 20px}} header,section{{padding:24px 28px;border:1px solid #d8e0d9;border-radius:12px;margin-bottom:20px;background:#fff}}
header{{background:#133a32;color:#fff}} h1,h2,p{{margin:0 0 12px}} h1{{font-size:clamp(28px,5vw,44px);line-height:1.1}} h2{{font-size:22px}}
strong{{display:inline-block;padding:5px 12px;border-radius:6px;background:#fce4ad;color:#35250b}} .scroll{{overflow:auto}}
table{{border-collapse:collapse;width:100%;margin:5px 0 14px}} th,td{{border-bottom:1px solid #d8e0d9;padding:9px;text-align:left;vertical-align:top}}
th{{background:#eff5ef}} a{{color:#0b6250}} header p{{color:#e0eee7}}
</style>
<main><header><h1>Product Master Data Audit &amp; Excel Migration</h1>
<p>{escape(subtitle)}</p>
<p>Product records come from USDA. Retailer orders, ownership and sign-offs are simulated.</p>
<strong>{escape(status)}</strong></header>
{sections_html}
</main></html>"""
    (EVIDENCE / "demo.html").write_text(page, encoding="utf-8")


def write_bigquery_bundle(dataset):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", dataset):
        raise ValueError("Use a BigQuery dataset name containing letters, numbers and underscores.")
    tables = (*CORE_TABLES, "metadata_catalogue", "column_profile")
    sql = (ROOT / "audit.sql").read_text(encoding="utf-8")
    sql = re.sub(r"@\.([a-z_]+)", rf"`PROJECT_ID.{dataset}.\1`", sql)
    setup = f"""#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
project="${{1:?Usage: bash deploy.sh YOUR_PROJECT_ID}}"
if [[ ! "$project" =~ ^[a-z][a-z0-9-]{{4,28}}[a-z0-9]$ ]]; then
  echo "Use your Google Cloud project ID." >&2
  exit 1
fi
bq --project_id="$project" --location=US query --nouse_legacy_sql 'CREATE SCHEMA IF NOT EXISTS `'"${{project}}.{dataset}"'` OPTIONS(location="US")'
for file in inputs/*.csv; do
  table="$(basename "$file" .csv)"
  bq --project_id="$project" --location=US load --replace --source_format=CSV \\
    --skip_leading_rows=1 --allow_quoted_newlines "${{project}}:{dataset}.$table" "$file" "schemas/$table.json"
done
sed "s/PROJECT_ID/$project/g" audit.sql | bq --project_id="$project" --location=US query --nouse_legacy_sql
bq --project_id="$project" --location=US query --nouse_legacy_sql \\
  'SELECT * FROM `'"${{project}}.{dataset}.retirement_gate"'` ORDER BY consumer'
"""
    with zipfile.ZipFile(EVIDENCE / "bigquery-demo.zip", "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("deploy.sh", setup)
        bundle.writestr("audit.sql", sql)
        for table in tables:
            headers, _ = read_table(table)
            schema = [
                {"name": field, "type": "INTEGER" if field in INTEGER_FIELDS else "STRING"}
                for field in headers
            ]
            bundle.writestr(f"schemas/{table}.json", json.dumps(schema, indent=2))
            bundle.write(STAGING / f"{table}.csv", f"inputs/{table}.csv")


def main():
    global STAGING, EVIDENCE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", default="product_master_audit", help="Use a demo dataset you control")
    parser.add_argument("--pilot", action="store_true", help="Use the separate USDA API staging folder")
    args = parser.parse_args()
    if args.pilot:
        STAGING = STAGING / "pilot"
        EVIDENCE = EVIDENCE / "pilot"
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    build_catalogue()
    evidence = local_audit()
    write_demo(evidence)
    write_bigquery_bundle(args.dataset)
    for row in evidence["retirement_gate"][1]:
        print(f"{row[0]}: {row[-1]}")
    print(f"Open {EVIDENCE / 'demo.html'} and use bigquery-demo.zip for the Cloud Shell run.")


if __name__ == "__main__":
    main()
