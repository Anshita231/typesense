"""
refresh_attributes_json.py

Query-driven replacement for etl_ingest.py's manual-xlsx workflow, so the
AttributesJSON Typesense collection can be synced on a schedule the same way
refresh.py already syncs spec/temp/vmi_tags — no more manually exporting
productSpecificationsAllN.xlsx out of Postgres by hand before each run.

Same pattern as refresh.py:
    SQL query -> df.to_json jsonl -> build one doc per material -> batch
    upsert into Typesense -> delete anything now stale.

Still imports normalize_attr_value / slugify_attr / attr_field_name from
attr_normalize.py, unchanged — this file only replaces HOW the source rows
arrive (Postgres query instead of an xlsx export) and ADDS the stale-doc
cleanup step etl_ingest.py never had (it only ever upserted, so a material
that went inactive, lost its productSpecificationJSON, or was deleted
outright would stay in AttributesJSON forever).

Keep this file colocated with attr_normalize.py (same import story as
refresh.py/attribute_matching.py — see that file's deployment note).
"""

import ast
import json
import os
import sys
import time
import traceback
from datetime import datetime

import pg8000
import pandas as pd
import typesense
from dotenv import load_dotenv

from attr_normalize import normalize_attr_value, slugify_attr, attr_field_name

load_dotenv()

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(DATA_DIR, exist_ok=True)

# True  -> dated filenames (AttributesJSON_27July.jsonl), kept for RETENTION_DAYS
# False -> fixed filename, overwritten each run
USE_DATED_FILENAMES = True
RETENTION_DAYS = 5
DATE_TAG = datetime.now().strftime("%d%B")

COLLECTION_NAME = "AttributesJSON"
BATCH_SIZE = 50

TYPESENSE_HOST    = os.environ.get("TS_HOST", "")
TYPESENSE_API_KEY = os.environ.get("TS_API_KEY", "").strip()

PG_HOST     = os.environ.get("PG_HOST", "")
PG_DATABASE = os.environ.get("PG_DATABASE", "")
PG_USER     = os.environ.get("PG_USER", "")
PG_PASSWORD = os.environ.get("PG_PASSWORD", "")
PG_PORT     = int(os.environ.get("PG_PORT", ""))


def _path_for(stem):
    name = f"{stem}_{DATE_TAG}.jsonl" if USE_DATED_FILENAMES else f"{stem}.jsonl"
    return os.path.join(DATA_DIR, name)


RAW_PATH = _path_for("AttributesJSON_raw")


def cleanup_old_files():
    if not (USE_DATED_FILENAMES and RETENTION_DAYS > 0):
        return
    cutoff = time.time() - RETENTION_DAYS * 86400
    for fname in os.listdir(DATA_DIR):
        if fname.startswith("AttributesJSON_raw") and fname.endswith(".jsonl"):
            fpath = os.path.join(DATA_DIR, fname)
            try:
                if os.path.getmtime(fpath) < cutoff:
                    os.remove(fpath)
                    print(f"Cleaned old file: {fname}")
            except OSError:
                pass


# ---------------------------------------------------------------------------
# DB connection (pg8000 — same driver/pattern as refresh.py)
# ---------------------------------------------------------------------------

def get_db_connection():
    if not PG_PASSWORD:
        raise RuntimeError(
            "PG_PASSWORD is not set. Set it as an environment variable before running."
        )
    return pg8000.connect(
        host=PG_HOST,
        database=PG_DATABASE,
        user=PG_USER,
        password=PG_PASSWORD,
        port=PG_PORT,
        timeout=30,
        tcp_keepalive=True,
    )


def _close_conn(conn, label):
    if conn is None:
        return
    try:
        conn.close()
        print(f"\n{label} DB connection closed.")
    except Exception:
        pass


def get_typesense_client():
    if not TYPESENSE_API_KEY:
        raise RuntimeError(
            "TS_API_KEY is not set. Set it as an environment variable before running."
        )
    return typesense.Client({
        'nodes': [{'host': TYPESENSE_HOST, 'port': '443', 'protocol': 'https'}],
        'api_key': TYPESENSE_API_KEY,
        'connection_timeout_seconds': 300
    })


# ---------------------------------------------------------------------------
# Query — mirrors run_main()'s materialMaster pull in refresh.py, trimmed to
# just the columns AttributesJSON needs. categoryId comes straight off
# materialMaster (same column run_main joins against materialCategories
# with); productName falls back to the material's own name when it has no
# linked materialProduct, same COALESCE run_main uses.
#
# Filtered to productSpecificationJSON IS NOT NULL rather than
# productSpecification IS NOT NULL (what run_main filters on) — a material
# with no structured JSON has nothing for this collection regardless of
# whether it has free-text spec. Keeps the same statusId/materialId
# exclusions as run_main so this stays in step with what spec considers
# "active" permanent catalog.
# ---------------------------------------------------------------------------

QUERY = """
    SELECT mm."materialId",
           COALESCE(mp."productName", mm."productName") AS "productName",
           mb."brandName",
           COALESCE(mp."categoryId", mm."categoryId") as "categoryName",
           mm."productSpecificationJSON"
    FROM "materialMaster" mm
    LEFT JOIN "materialProduct" mp ON mp."materialProductId" = mm."materialProductId"
    LEFT JOIN "materialBrands" mb ON mb."brandId" = mm."brandId"
    WHERE mm."statusId" = '1'
      AND mm."productSpecificationJSON" IS NOT NULL
      AND mm."materialId"::text NOT ILIKE '7%';
"""

# ---------------------------------------------------------------------------
# Parsing productSpecificationJSON — same defensive multi-shape handling as
# attribute_matching.parse_product_spec_json (the catalog side used by
# refresh.py): the field can arrive as a string-repr of a list of
# JSON-encoded dict strings, a plain JSON array string, or a native list
# already (items possibly still JSON strings) — depends on driver/pandas
# round-tripping. Converges to a flat list of dicts either way.
# ---------------------------------------------------------------------------

def parse_spec_json(raw):
    if raw is None:
        return []

    items = raw
    if isinstance(items, str):
        if not items.strip():
            return []
        try:
            items = ast.literal_eval(items)
        except (ValueError, SyntaxError):
            try:
                items = json.loads(items)
            except (ValueError, TypeError) as e:
                print(f"[parse] could not parse productSpecificationJSON: {e}")
                return []

    if not isinstance(items, (list, tuple)):
        return []

    parsed = []
    for item in items:
        if isinstance(item, str):
            try:
                item = json.loads(item)
            except (ValueError, TypeError) as e:
                print(f"[parse] json.loads failed on item {item!r}: {e}")
                continue
        if isinstance(item, dict):
            parsed.append(item)
    return parsed


# ---------------------------------------------------------------------------
# Document builder — unchanged logic from etl_ingest.py's build_document,
# just reading from a plain dict (one row of the jsonl dump) instead of a
# pandas Series, so pd.isna() checks become plain `is None` checks (a JSON
# round-trip turns NaN/missing into null -> None, there's no pandas NaN to
# special-case once we're off the DataFrame).
# ---------------------------------------------------------------------------

RESERVED_FIELD_NAMES = {"id", "materialid", "materialidstr", "productname", "brandname", "categoryid"}


def build_document(row):
    material_id = row.get("materialId")
    product_name = row.get("productName")
    brand_name = row.get("brandName")
    category_id = row.get("categoryId")

    if material_id is None:
        return None
    material_id = int(material_id)

    doc = {
        "id": str(material_id),
        "materialId": material_id,
        "materialIdStr": str(material_id),
        "productName": str(product_name).strip().lower() if product_name else "",
        "brandName": str(brand_name).strip().lower() if brand_name else "",
    }
    if category_id is not None:
        try:
            doc["categoryId"] = int(category_id)
        except (ValueError, TypeError):
            pass

    for item in parse_spec_json(row.get("productSpecificationJSON")):
        attr_type = item.get("type")
        if not attr_type:
            continue
        field = slugify_attr(attr_type)
        if not field:
            continue
        if field in RESERVED_FIELD_NAMES:
            continue
        normalized = normalize_attr_value(item.get("value"), item.get("unit"))
        if normalized is None:
            continue
        doc[attr_field_name(field)] = normalized

    return doc


# ---------------------------------------------------------------------------
# Upsert (same retry logic as etl_ingest.py's _upsert_batch, unchanged)
# ---------------------------------------------------------------------------

def _upsert_batch(client, batch, max_retries=3):
    for attempt in range(1, max_retries + 1):
        try:
            results = client.collections[COLLECTION_NAME].documents.import_(
                batch, {"action": "upsert"}
            )
            for r in results:
                if not r.get("success", False):
                    print(f"[upsert error] {r}")
            return
        except typesense.exceptions.ObjectUnprocessable as e:
            if attempt == max_retries:
                print(f"[upsert] giving up on batch of {len(batch)} after {max_retries} attempts: {e}")
                raise
            wait = 5 * attempt
            print(f"[upsert] server busy/OOM (attempt {attempt}/{max_retries}), "
                  f"retrying batch of {len(batch)} in {wait}s: {e}")
            time.sleep(wait)


# ---------------------------------------------------------------------------
# Stale cleanup — NEW. etl_ingest.py never had this: it only ever upserted,
# so a material that went inactive, lost its productSpecificationJSON, or
# was deleted outright would sit in AttributesJSON forever. Same
# export-then-diff approach as refresh.py's get_existing_ids /
# delete_stale_documents.
# ---------------------------------------------------------------------------

def get_existing_ids(client):
    ids = set()
    try:
        export_str = client.collections[COLLECTION_NAME].documents.export()
    except Exception as e:
        print(f"[{COLLECTION_NAME}] could not export existing ids, skipping delete step: {e}")
        return ids
    for line in export_str.splitlines():
        if not line.strip():
            continue
        try:
            doc = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "id" in doc:
            ids.add(str(doc["id"]))
    return ids


def delete_stale_documents(client, current_ids, batch_size=100):
    existing_ids = get_existing_ids(client)
    if not existing_ids:
        return 0

    current_ids = {str(i) for i in current_ids}
    stale_ids = list(existing_ids - current_ids)
    if not stale_ids:
        print(f"[{COLLECTION_NAME}] no stale documents to delete")
        return 0

    deleted = 0
    for i in range(0, len(stale_ids), batch_size):
        batch = stale_ids[i:i + batch_size]
        filter_str = "id:[" + ",".join(batch) + "]"
        try:
            result = client.collections[COLLECTION_NAME].documents.delete({"filter_by": filter_str})
            n = result.get("num_deleted", len(batch)) if isinstance(result, dict) else len(batch)
            deleted += n
            print(f"[{COLLECTION_NAME}] deleted {n} stale docs (batch {i // batch_size + 1})")
        except Exception as e:
            print(f"[{COLLECTION_NAME}] failed to delete batch starting at {i}: {e}")

    print(f"[{COLLECTION_NAME}] total stale deleted: {deleted} / {len(stale_ids)} candidates")
    return deleted


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run():
    print("=" * 70)
    print(f"AttributesJSON sync started: {datetime.now():%Y-%m-%d %H:%M:%S}  (date tag: {DATE_TAG})")
    print("=" * 70)

    client = get_typesense_client()

    conn = None
    try:
        conn = get_db_connection()
        df = pd.read_sql(QUERY, conn)
    finally:
        _close_conn(conn, "AttributesJSON")

    df.to_json(RAW_PATH, orient="records", lines=True)
    print("rows fetched:", len(df))

    docs_by_id = {}
    with open(RAW_PATH, "r", encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            doc = build_document(row)
            if doc is not None:
                docs_by_id[doc["id"]] = doc

    print("materials to upsert:", len(docs_by_id))

    batch, total = [], 0
    for doc in docs_by_id.values():
        batch.append(doc)
        if len(batch) >= BATCH_SIZE:
            _upsert_batch(client, batch)
            total += len(batch)
            print(f"...{total} materials upserted")
            batch = []
    if batch:
        _upsert_batch(client, batch)
        total += len(batch)

    print(f"Done. {total} materials upserted.")

    delete_stale_documents(client, docs_by_id.keys())

    cleanup_old_files()
    print(f"\nAttributesJSON sync finished OK: {datetime.now():%Y-%m-%d %H:%M:%S}")


if __name__ == "__main__":
    try:
        run()
    except Exception:
        print("\n!!! ATTRIBUTESJSON SYNC FAILED !!!")
        traceback.print_exc()
        sys.exit(1)
