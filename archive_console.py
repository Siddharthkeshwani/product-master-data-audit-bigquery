"""Prepare verified archive inputs and comparison SQL for BigQuery Studio."""

import argparse
import csv
import json
import re

from prepare import RELEASES, ROOT, STAGING

VIEWS = {"file_profile", "product_candidates", "product_review", "product_master", "release_diff"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project_id")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", args.project_id):
        parser.error("Enter a valid Google Cloud project ID.")
    dataset = f"{args.project_id}.product_master_audit"
    evidence = ROOT / "evidence" / "archive-console"
    evidence.mkdir(parents=True, exist_ok=True)
    with (STAGING / "source_manifest.csv").open(encoding="utf-8", newline="") as source:
        provenance = list(csv.DictReader(source))
    if sorted(row["release_date"] for row in provenance) != list(RELEASES):
        raise ValueError("Prepare both historical USDA archives before deploying this comparison.")

    with (STAGING / "products.csv").open(encoding="utf-8", newline="") as source:
        reader = csv.DictReader(source)
        fields = reader.fieldnames or []
        products = []
        tally = dict.fromkeys(RELEASES, 0)
        for row in reader:
            tally[row["release_date"]] += 1
            products.append({
                name: int(value) if name == "valid_gtin" else value or None
                for name, value in row.items()
            })
    if any(tally[row["release_date"]] != int(row["rows_selected"]) for row in provenance):
        raise ValueError("The staged products do not reconcile to the USDA source manifest.")
    schema = [
        {"name": field, "type": "INTEGER" if field == "valid_gtin" else "STRING"}
        for field in fields
    ]
    (evidence / "products.schema.json").write_text(json.dumps(schema), encoding="utf-8")
    (evidence / "products.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in products),
        encoding="utf-8",
    )
    sql = (ROOT / "audit.sql").read_text(encoding="utf-8")
    statements = re.split(r"(?=^CREATE OR REPLACE VIEW @\.)", sql, flags=re.M)
    scoped = [
        re.sub(r"@\.([a-z_]+)", lambda match: f"`{dataset}.{match[1]}`", statement.strip())
        for statement in statements
        if (name := re.match(r"CREATE OR REPLACE VIEW @\.([a-z_]+)", statement)) and name[1] in VIEWS
    ]
    manifest_rows = [
        f"{', '.join(json.dumps(row[field], ensure_ascii=False) + ' AS ' + field for field in row)}"
        for row in provenance
    ]
    scoped.insert(0, f"CREATE OR REPLACE VIEW `{dataset}.source_manifest` AS\nSELECT "
                  + "\nUNION ALL\nSELECT ".join(manifest_rows) + ";")
    (evidence / "compare-views.sql").write_text("\n\n".join(scoped) + "\n", encoding="utf-8")
    print(f"Verified product counts {tally}. Load products.jsonl using products.schema.json, then run compare-views.sql.")


if __name__ == "__main__":
    main()
