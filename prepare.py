"""Download the official snapshots and prepare BigQuery input files."""

import argparse
import csv
import hashlib
import io
import json
import re
import shutil
import urllib.request
import zipfile
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "data" / "raw"
STAGING = ROOT / "data" / "staging"
RELEASES = ("2025-12-18", "2026-04-30")
BASE = "https://fdc.nal.usda.gov/fdc-datasets"
BRANDS = re.compile(r"\b(?:oreo|cadbury)\b", re.IGNORECASE)
PRODUCT_COLUMNS = (
    "release_date", "fdc_id", "gtin", "market", "brand", "owner",
    "description", "category", "ingredients", "package_weight",
    "modified_date", "discontinued_date", "valid_gtin",
)
csv.field_size_limit(10_000_000)


def write_csv(name, headers, rows):
    path = STAGING / f"{name}.csv"
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(headers)
        writer.writerows(rows)
    temporary.replace(path)


def source_for(release, download):
    name = f"FoodData_Central_branded_food_csv_{release}.zip"
    path = RAW / name
    url = f"{BASE}/{name}"
    scoped = path.with_suffix(".scoped.zip")
    if not path.exists() and scoped.exists():
        return scoped, url
    if not path.exists() and download:
        partial = path.with_suffix(".zip.part")
        with urllib.request.urlopen(url, timeout=120) as response:
            with partial.open("wb") as file:
                shutil.copyfileobj(response, file)
        partial.replace(path)
    if not path.exists():
        raise FileNotFoundError(f"Download {url} to {path} or run with --download")
    return path, url


def csv_member(archive, filename):
    matches = [name for name in archive.namelist() if Path(name).name == filename]
    if len(matches) != 1:
        raise ValueError(f"Expected one {filename} in {archive.filename}, found {matches}")
    return io.TextIOWrapper(archive.open(matches[0]), encoding="utf-8-sig", newline="")


def valid_gtin(value):
    if len(value) not in (8, 12, 13, 14) or not re.fullmatch(r"[0-9]+", value):
        return 0
    prefix = reversed(value[:-1])
    total = sum(int(digit) * (3 if index % 2 == 0 else 1) for index, digit in enumerate(prefix))
    return int(bool(int(value)) and (total + int(value[-1])) % 10 == 0)


def read_release(path, release):
    rows = []
    scanned = 0
    with zipfile.ZipFile(path) as archive:
        with csv_member(archive, "branded_food.csv") as file:
            reader = csv.DictReader(file)
            required = {"fdc_id", "gtin_upc", "brand_owner", "market_country"}
            if not required.issubset(reader.fieldnames or []):
                raise ValueError(f"{path.name}: missing branded columns {required - set(reader.fieldnames or [])}")
            candidates = []
            for branded in reader:
                scanned += 1
                brand = (branded.get("brand_name") or "").strip()
                subbrand = (branded.get("subbrand_name") or "").strip()
                owner = (branded.get("brand_owner") or "").strip()
                # Keep the broader manufacturer cohort until the description is available.
                hint = " ".join((brand, subbrand, owner))
                if BRANDS.search(hint) or re.search(r"mondel[eē]z|mondelez|nabisco", hint, re.I):
                    candidates.append(branded)
        ids = {row["fdc_id"] for row in candidates}
        with csv_member(archive, "food.csv") as file:
            descriptions = {
                row["fdc_id"]: row["description"]
                for row in csv.DictReader(file)
                if row["fdc_id"] in ids
            }
        for row in candidates:
            fdc_id = row["fdc_id"]
            description = descriptions.get(fdc_id, "")
            brand = row.get("brand_name") or ""
            owner = row["brand_owner"] or ""
            if not BRANDS.search(" ".join((brand, row.get("subbrand_name") or "", owner, description))):
                continue
            gtin = (row["gtin_upc"] or "").strip()
            rows.append((
                release, fdc_id, gtin, (row["market_country"] or "").strip().upper(),
                brand, owner, description, row.get("branded_food_category") or "",
                row.get("ingredients") or "", row.get("package_weight") or "",
                row.get("modified_date") or "", row.get("discontinued_date") or "",
                valid_gtin(gtin),
            ))
    if not rows:
        raise ValueError(f"No matching branded products in {path.name}")
    if len({row[1] for row in rows}) != len(rows):
        raise ValueError(f"Repeated fdc_id within {path.name}; check its source grain")
    return sorted(rows), scanned


def write_demo_inputs(products, releases=RELEASES):
    eligible = {}
    for release in releases:
        keyed = defaultdict(list)
        for row in products:
            if row[0] == release and row[3] == "UNITED STATES" and row[12]:
                keyed[(row[2].zfill(14), row[3])].append(row)
        eligible[release] = {
            key for key, versions in keyed.items()
            if len(versions) == 1 and versions[0][6] and not versions[0][11]
        }
    common = sorted(set.intersection(*eligible.values()))[:12]
    if len(common) < 3:
        raise ValueError("Need at least three stable US products to populate the simulated retailer scenario")
    mapping = [(f"DEMO-{index:03}", gtin, market) for index, (gtin, market) in enumerate(common, 1)]
    write_csv("legacy_mapping", ("retailer_sku", "gtin14", "market"), mapping)
    write_csv("regional_mapping_copy", ("retailer_sku", "gtin14", "market"), mapping[:-1])
    orders = [
        (f"LINE-{index:03}", consumer, sku, index % 5 + 1, index * 325)
        for index, (consumer, sku) in enumerate(
            ((consumer, row[0]) for consumer in ("Sales extract", "Inventory export") for row in mapping), 1
        )
    ]
    write_csv("orders", ("line_id", "consumer", "retailer_sku", "units", "amount_cents"), orders)
    write_csv("consumer_status", ("consumer", "owner", "uses_canonical", "signed_off"), [
        ("Sales extract", "Demo sales reporting owner", 1, 1),
        ("Inventory export", "Demo inventory reporting owner", 0, 0),
    ])
    write_csv("market_reference", ("market", "country_code"), sorted(
        (market, code) for market, code in {"UNITED STATES": "US", "NEW ZEALAND": "NZ"}.items()
    ))
    write_csv("release_policy", ("policy_key", "policy_value"), [
        ("retirement", "Every consumer must migrate, pass reconciliation and sign off."),
        ("publish", "Use valid active GTINs and route conflicting candidates for review."),
    ])


def prepare_api_pilot(paths):
    captured = date.today().isoformat()
    products, provenance = {}, []
    for path in paths:
        raw = path.read_bytes()
        payload = json.loads(raw)
        foods = payload.get("foods") or []
        selected = 0
        for food in foods:
            description = food.get("description") or ""
            brand = food.get("brandName") or ""
            owner = food.get("brandOwner") or ""
            if not BRANDS.search(" ".join((description, brand, owner))):
                continue
            fdc_id = str(food["fdcId"])
            gtin = str(food.get("gtinUpc") or "")
            products[fdc_id] = (
                captured, fdc_id, gtin, (food.get("marketCountry") or "").strip().upper(),
                brand, owner, description, food.get("foodCategory") or "",
                food.get("ingredients") or "", food.get("packageWeight") or "",
                food.get("modifiedDate") or food.get("publishedDate") or "",
                food.get("discontinuedDate") or "", valid_gtin(gtin),
            )
            selected += 1
        provenance.append((
            captured, "https://api.nal.usda.gov/fdc/v1/foods/search", path.name,
            hashlib.sha256(raw).hexdigest(), len(foods), selected,
        ))
    rows = sorted(products.values())
    write_csv("products", PRODUCT_COLUMNS, rows)
    write_csv("source_manifest", ("release_date", "source_url", "local_container", "local_container_sha256", "rows_scanned", "rows_selected"), provenance)
    write_demo_inputs(rows, (captured,))
    print(f"USDA API pilot: {len(rows):,} distinct scoped records captured {captured}.")


def main():
    global STAGING
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", help="Fetch missing USDA archives")
    parser.add_argument("--api-pilot", nargs="+", type=Path, metavar="JSON", help="Load one current USDA API sample for the pilot")
    args = parser.parse_args()
    RAW.mkdir(parents=True, exist_ok=True)
    if args.api_pilot:
        STAGING = STAGING / "pilot"
        STAGING.mkdir(parents=True, exist_ok=True)
        prepare_api_pilot(args.api_pilot)
        return
    STAGING.mkdir(parents=True, exist_ok=True)
    products, provenance = [], []
    for release in RELEASES:
        path, url = source_for(release, args.download)
        with path.open("rb") as file:
            checksum = hashlib.file_digest(file, "sha256").hexdigest()
        rows, scanned = read_release(path, release)
        products.extend(rows)
        provenance.append((release, url, path.name, checksum, scanned, len(rows)))
        print(f"{release}: {len(rows):,} scoped USDA rows from {scanned:,} source rows.", flush=True)
    write_csv("products", PRODUCT_COLUMNS, products)
    write_csv("source_manifest", ("release_date", "source_url", "local_container", "local_container_sha256", "rows_scanned", "rows_selected"), provenance)
    write_demo_inputs(products)
    print(f"Prepared inputs in {STAGING}")


if __name__ == "__main__":
    main()
