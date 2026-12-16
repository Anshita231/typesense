import os
import re
import sys
import json
import time
import traceback
from datetime import datetime, timedelta
import pg8000
import pandas as pd
import warnings
import typesense
import attribute_matching
warnings.filterwarnings("ignore", category=UserWarning)
from dotenv import load_dotenv

load_dotenv()
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
USE_DATED_FILENAMES = True
RETENTION_DAYS = 5
TYPESENSE_HOST    = os.environ.get("TYPESENSE_HOST", "")
TYPESENSE_API_KEY = os.environ.get("TYPESENSE_API_KEY", "").strip()

PG_HOST     = os.environ.get("PG_HOST", "")
PG_DATABASE = os.environ.get("PG_DATABASE", "")
PG_USER     = os.environ.get("PG_USER", "")
PG_PASSWORD = os.environ.get("PG_PASSWORD", "")
PG_PORT     = int(os.environ.get("PG_PORT", ""))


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

os.makedirs(DATA_DIR, exist_ok=True)

DATE_TAG = datetime.now().strftime("%d%B")

def path_for(stem: str) -> str:
    name = f"{stem}_{DATE_TAG}.jsonl" if USE_DATED_FILENAMES else f"{stem}.jsonl"
    return os.path.join(DATA_DIR, name)

MAIN_RAW      = path_for("MainData")
MAIN_GROUPED  = path_for("MainData_grouped")
TEMP_RAW      = path_for("TempData")
TEMP_GROUPED  = path_for("TempData_grouped")
VMI_RAW       = path_for("VMIData")
VMI_GROUPED   = path_for("VMIData_grouped")

def cleanup_old_files():
    if not (USE_DATED_FILENAMES and RETENTION_DAYS > 0):
        return
    cutoff = time.time() - RETENTION_DAYS * 86400
    for fname in os.listdir(DATA_DIR):
        if fname.endswith(".jsonl"):
            fpath = os.path.join(DATA_DIR, fname)
            try:
                if os.path.getmtime(fpath) < cutoff:
                    os.remove(fpath)
                    print(f"Cleaned old file: {fname}")
            except OSError:
                pass

def normalize_productSpecification(spec_text):
    if pd.isna(spec_text):
        return ""

    text = str(spec_text).lower().strip()

    text = text.replace(",", " ")
    text = re.sub(r'(\d+)traid\b', r'\1 traid', text)
    text = re.sub(r'(\d+)pair\b', r'\1 pair', text)
    text = text.replace("-", " ")
    text = text.replace("(", " ")
    text = text.replace(")", " ")
    text = text.replace("mm2", "sqmm")

    number_words = ["core", "cores", "sqmm", "sq", "mm", "inch", "pin", "amp", "kv",
                    "v", "w", "ltr", "kg", "gm", "m", "meter", "amp", "amps"]
    words_pattern = "|".join(map(re.escape, number_words))

    text = re.sub(rf'(\d+(?:\.\d+)?)(?=({words_pattern})\b)', r'\1 ', text, flags=re.IGNORECASE)
    text = re.sub(rf'\b({words_pattern})(?=\d)', r'\1 ', text, flags=re.IGNORECASE)

    text = re.sub(r'\bm(\d+)\b', r'm \1', text)
    text = re.sub(r'([a-z])(\d)', r'\1 \2', text)
    text = re.sub(r'(\d)([a-z])', r'\1 \2', text)
    text = re.sub(r'(\d+(?:\.\d+)?)\s*[x*×]\s*(\d+(?:\.\d+)?)\b', r'\1 \2', text, flags=re.IGNORECASE)
    text = text.replace('"', ' inch')
    text = re.sub(r'(\d+/\d+)\s+[x*×]\s+(\d+)', r'\1 \2', text, flags=re.IGNORECASE)
    text = text.replace("&", " and ")
    text = re.sub(r'([a-z])/([a-z])', r'\1 \2', text)
    text = text.replace("+", " ")
    text = text.replace("@", " at ")
    text = text.replace(":", " ")
    text = text.replace(";", " ")
    text = re.sub(r'\s*[x*×]\s*', ' ', text)
    text = re.sub(r'(\d+/\d+)', r' \1 ', text)

    abbreviations = {
        'sq.mm': 'sqmm', 'sqmillimeter': 'sqmm', 'watt': 'w', 'wats': 'w', 'watts': 'w',
        'amp': 'amp', 'amps': 'amp', 'ampere': 'amp', 'litre': 'ltr', 'liter': 'ltr',
        'kg': 'kg', 'gram': 'gm', 'grams': 'gm', 'metre': 'mt', 'meter': 'mt',
        'meters': 'mt', 'metres': 'mt',
    }
    for old, new in abbreviations.items():
        text = re.sub(rf'\b{old}\b', new, text)

    text = re.sub(r'\s+', ' ', text)
    text = text.strip()
    return text

BRANDS_XLSX = os.path.join(DATA_DIR, "Brands.xlsx")
ATTRIBUTES_XLSX = os.path.join(DATA_DIR, "Attributes.xlsx")

def _load_word_set(path, label):
    try:
        df = pd.read_excel(path)
        return {str(x).strip().lower() for x in df.iloc[:, 0].dropna()}
    except Exception as e:
        print(f"WARNING: could not load {label} from {path} ({e}) — "
              f"model number extraction will run without {label} filtering.")
        return set()


KNOWN_BRANDS = _load_word_set(BRANDS_XLSX, "brands")
KNOWN_ATTRIBUTES = _load_word_set(ATTRIBUTES_XLSX, "attributes")

GENERIC_STOPWORDS = {
    "the", "a", "an", "and", "or", "for", "of", "with", "in", "on", "at", "to", "by",
    "please", "need", "want", "buy", "price", "rate", "cost", "available",
    "item", "product", "piece", "pcs", "pc", "qty", "quantity", "required",
    "urgent", "new", "old", "no", "number", "model", "part", "code", "type", "size",
}

_IDENTIFIER_KEYWORD_RE = re.compile(
    r'\b(?:'
    r'model\s*(?:no\.?|number)?|'
    r'part\s*(?:no\.?|number|code)?|'
    r'product\s*(?:no\.?|number|code)?|'
    r'p\.\s*no\.?|'
    r'pn\.?|'
    r'item\s*code|'
    r'code|'
    r'no \.?|'
    r'number'
    r')\s*[:#-]?\s*(.+)',
    re.IGNORECASE
)

def extract_model_number(spec_text):
    if not spec_text:
        return None

    query_lower = str(spec_text).strip().lower()
    identifier_match = _IDENTIFIER_KEYWORD_RE.search(query_lower)
    if not identifier_match:
        return None

    tail_tokens = identifier_match.group(1).split()

    id_tokens = []
    for i, tok in enumerate(tail_tokens):
        has_terminator = bool(re.search(r'[,;]', tok))
        clean = tok.strip(",.;:")
        if not clean:
            break

        is_blocked = clean in KNOWN_BRANDS or clean in KNOWN_ATTRIBUTES or clean in GENERIC_STOPWORDS
        fails_charset = not re.fullmatch(r'[a-z0-9\-/]+', clean)

        if not id_tokens:   
            if is_blocked or fails_charset:
                if i >= 4:
                    break
                continue
            has_digit_here = any(ch.isdigit() for ch in clean)
            next_tok = tail_tokens[i + 1].strip(",.;:") if i + 1 < len(tail_tokens) else ""
            next_has_digit = any(ch.isdigit() for ch in next_tok)
            if not has_digit_here and not next_has_digit:
                if i >= 4:
                    break
                continue
        else:
            if is_blocked or fails_charset:
                break

        if '/' in clean:
            pre, _, post = clean.partition('/')
            if not pre:
                if id_tokens:
                    break
                continue
            if not any(ch.isdigit() for ch in post):
                id_tokens.append(pre)
                break

        id_tokens.append(clean)
        if has_terminator:
            break

    return " ".join(id_tokens) if id_tokens else None

def upload_file(client, collection, filepath, batch_size=5000, max_retries=5):
    def _import(batch, start_line):
        for attempt in range(1, max_retries + 1):
            try:
                print(f"[{collection}] uploading {start_line}-{start_line + len(batch) - 1} (attempt {attempt})")
                client.collections[collection].documents.import_("".join(batch), {'action': 'upsert'})
                return True
            except Exception as e:
                print(f"  attempt {attempt} failed: {e}")
                if attempt < max_retries:
                    time.sleep(2 ** attempt)
                else:
                    print(f"  giving up on batch starting at {start_line}")
                    return False

    total, start_line, batch = 0, 1, []
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            batch.append(line)
            if len(batch) == batch_size:
                if _import(batch, start_line):
                    total += len(batch)
                start_line += len(batch)
                batch = []
        if batch:
            if _import(batch, start_line):
                total += len(batch)
    print(f"[{collection}] finished: {total}")
    return total

def get_existing_ids(client, collection):
    ids = set()
    try:
        export_str = client.collections[collection].documents.export()
    except Exception as e:
        print(f"[{collection}] could not export existing ids, skipping delete step: {e}")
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

def delete_stale_documents(client, collection, current_ids, batch_size=100):
    existing_ids = get_existing_ids(client, collection)
    if not existing_ids:
        return 0

    current_ids = {str(i) for i in current_ids}
    stale_ids = list(existing_ids - current_ids)
    if not stale_ids:
        print(f"[{collection}] no stale documents to delete")
        return 0

    deleted = 0
    for i in range(0, len(stale_ids), batch_size):
        batch = stale_ids[i:i + batch_size]
        filter_str = "id:[" + ",".join(batch) + "]"
        try:
            result = client.collections[collection].documents.delete({"filter_by": filter_str})
            n = result.get("num_deleted", len(batch)) if isinstance(result, dict) else len(batch)
            deleted += n
            print(f"[{collection}] deleted {n} stale docs (batch {i // batch_size + 1})")
        except Exception as e:
            print(f"[{collection}] failed to delete batch starting at {i}: {e}")

    print(f"[{collection}] total stale deleted: {deleted} / {len(stale_ids)} candidates")
    return deleted

def upsert_docs(client, collection, docs, batch_size=5000):
    total = 0
    for i in range(0, len(docs), batch_size):
        batch = docs[i:i + batch_size]
        try:
            client.collections[collection].documents.import_(batch, {"action": "upsert"})
            total += len(batch)
            print(f"[{collection}] uploaded {i}-{i + len(batch) - 1}")
        except Exception as e:
            print(f"[{collection}] batch starting at {i} failed: {e}")
    print(f"[{collection}] finished: {total}")
    return total

def run_derived_collections(client, grouped, grouped_temp):
    print("\n=== Derived: modelNos ===")

    model_no_docs = {}

    for doc in list(grouped.values()) + list(grouped_temp.values()):
        material_id = doc.get("materialId")
        if material_id is None:
            continue

        model_no = extract_model_number(doc.get("productSpecification"))
        if model_no:
            mid_str = str(material_id)
            model_no_docs[mid_str] = {
                "id": mid_str,
                "modelNo": model_no,
                "materialId": int(material_id)
            }

    print("model numbers extracted:", len(model_no_docs))

    if model_no_docs:
        upsert_docs(client, "modelNos", list(model_no_docs.values()))
    delete_stale_documents(client, "modelNos", model_no_docs.keys())

ATTRIBUTE_COLLECTION = "materialAttributes"

def build_attribute_doc(material_id, raw_product_spec_json):
    parsed = attribute_matching.parse_product_spec_json(raw_product_spec_json)
    fields = {}
    for key, entry in parsed.items():
        if key not in attribute_matching.KNOWN_ATTRIBUTE_KEYS:
            continue
        norm = entry.get("normalized")
        if not norm:
            continue
        fields[f"attr_{key}"] = norm["display"]
        if norm["numeric"] is not None:
            fields[f"attr_{key}_numeric"] = norm["numeric"]

    if not fields:
        return None

    mid_str = str(material_id)
    return {
        "id": mid_str,
        "materialId": int(material_id),
        "materialIdStr": mid_str,
        **fields
    }


def run_material_attributes(client, grouped, material_json, grouped_temp, temp_material_json):
    print(f"\n=== Derived: {ATTRIBUTE_COLLECTION} ===")

    docs = {}
    for mid, doc in grouped.items():
        raw_json = material_json.get(mid)
        attr_doc = build_attribute_doc(doc["materialId"], raw_json)
        if attr_doc:
            docs[attr_doc["id"]] = attr_doc
    for mid, doc in grouped_temp.items():
        raw_json = temp_material_json.get(mid)
        attr_doc = build_attribute_doc(doc["materialId"], raw_json)
        if attr_doc:
            docs[attr_doc["id"]] = attr_doc

    print(f"materials with at least one matched attribute: {len(docs)}")

    if docs:
        upsert_docs(client, ATTRIBUTE_COLLECTION, list(docs.values()))
    delete_stale_documents(client, ATTRIBUTE_COLLECTION, docs.keys())

def run_main(conn, client):
    print("\n=== MAIN (spec) ===")
    query = """
            WITH cte AS (
            SELECT cerp."materialId", c."companyName", cb."branchName", brc."unitPrice", brc."validityPeriod", brc."leadTime",
                cerp."companyERPCode"
            FROM "buyerRateContracts" brc
            JOIN "companyERPCodeMap" cerp ON brc."companyERPCodeMapId" = cerp."companyERPCodeMapId"
            JOIN "companies" c ON c."companyId" = brc."companyId" AND c."statusId" = '1'
            LEFT JOIN "companyBranches" cb ON cb."branchId" = brc."branchId" AND cb."statusId" = '1'
            WHERE brc."statusId" = '1' AND cerp."statusId" = '1'
        )

        SELECT mm."materialId", mb."brandName",
            COALESCE(mc."categoryName", mc_original."categoryName") AS "categoryName",
            COALESCE(mp."productName", mm."productName") AS "productName",
            mm."variantName",
            mm."productSpecification",
            mm."productSpecificationJSON",
            mm."productDescription",
            mm."shortDescription",
            mm."listPrice",
            CONCAT(mm."UOMValue", ' ', mm."UOM") AS "UOM",
            CASE WHEN vrci."materialId" IS NOT NULL THEN 'VRC' END AS "VRC",
            c."companyName",
            vrc."geoMapType",
            s."stateName",
            c."city",
            c."pinCode"::text AS "pinCode",
            vrci."listPrice" AS "vrcListPrice",
            vrci."discount",
            vrci."contractPrice",
            vrci."leadTime",
            CASE WHEN cte."materialId" IS NOT NULL THEN 'ARC' END AS "ARC",
            cte."companyName" AS "arcCompanyName",
            cte."branchName",
            cte."unitPrice",
            cte."validityPeriod",
            cte."companyERPCode",
            cte."leadTime" AS "arcLeadTime"

        FROM "materialMaster" mm
        LEFT JOIN "materialProduct" mp ON mp."materialProductId" = mm."materialProductId"
        LEFT JOIN "materialCategories" mc ON mc."categoryId" = mp."categoryId"
        LEFT JOIN "materialCategories" mc_original ON mc_original."categoryId" = mm."categoryId"
        LEFT JOIN "vendorRateContractItem" vrci ON vrci."materialId" = mm."materialId" AND vrci."statusId" = '1'
        LEFT JOIN "vendorRateContract" vrc ON vrc."vendorRateContractId" = vrci."vendorRateContractId" AND vrc."statusId" = '1'
        LEFT JOIN cte ON cte."materialId" = mm."materialId"
        LEFT JOIN "materialBrands" mb ON mb."brandId" = mm."brandId"
        LEFT JOIN "companies" c ON c."companyId" = vrc."companyId" AND c."statusId" = '1'
        LEFT JOIN "states" s ON s."stateId" = c."stateId"
        WHERE mm."statusId" = '1'
        AND mm."productSpecification" IS NOT NULL
        AND mm."materialId"::text NOT ILIKE '7%';
    """
    df = pd.read_sql(query, conn)
    df.to_json(MAIN_RAW, orient="records", lines=True)

    grouped = {}
    material_json = {}
    with open(MAIN_RAW, "r", encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            mid = str(row["materialId"])
            if mid not in grouped:
                grouped[mid] = {
                    "id": mid, "materialId": row["materialId"],
                    "brandName": row.get("brandName"), "categoryName": row.get("categoryName"),
                    "productName": row.get("productName"), "variantName": row.get("variantName"),
                    "productSpecification": row.get("productSpecification"),
                    "productDescription": row.get("productDescription"),
                    "productSpecification_normalized": normalize_productSpecification(row.get("productSpecification", "")),
                    "shortDescription": row.get("shortDescription"), "listPrice": row.get("listPrice"),
                    "UOM": row.get("UOM"),
                    "companyERPCodes": [], "vendors": [], "ARCvendors": []
                }
                material_json[mid] = row.get("productSpecificationJSON")
            if row.get("VRC"):
                vendor = {
                    "VRC": row.get("VRC"), "companyName": row.get("companyName"),
                    "geoMapType": row.get("geoMapType"), "stateName": row.get("stateName"),
                    "city": row.get("city"),
                    "pincode": str(row["pinCode"]) if row.get("pinCode") is not None else None,
                    "vrcListPrice": row.get("vrcListPrice"), "discount": row.get("discount"),
                    "contractPrice": row.get("contractPrice"), "leadTime": row.get("leadTime")
                }
                if vendor not in grouped[mid]["vendors"]:
                    grouped[mid]["vendors"].append(vendor)
            if row.get("ARC"):
                arcVendor = {
                    "ARC": row.get("ARC"), "companyName": row.get("arcCompanyName"),
                    "branchName": row.get("branchName"), "UnitPrice": row.get("unitPrice"),
                    "validityPeriod": row.get("validityPeriod"), "companyERPCode": row.get("companyERPCode"),
                    "arcLeadTime": row.get("arcLeadTime")
                }
                if arcVendor not in grouped[mid]["ARCvendors"]:
                    grouped[mid]["ARCvendors"].append(arcVendor)
            if row.get("companyERPCode"):
                code = row["companyERPCode"]
                if code not in grouped[mid]["companyERPCodes"]:
                    grouped[mid]["companyERPCodes"].append(code)

    with open(MAIN_GROUPED, "w", encoding="utf-8") as f:
        for doc in grouped.values():
            f.write(json.dumps(doc, ensure_ascii=False) + "\n")
    print("grouped materials:", len(grouped))

    upload_file(client, "spec", MAIN_GROUPED, batch_size=5000)
    delete_stale_documents(client, "spec", grouped.keys())
    return grouped, material_json

def run_temp(conn, client):
    print("\n=== TEMP (temp) ===")
    query = """
    with cte as(
      select cerp."materialId", c."companyName", cb."branchName", brc."unitPrice", brc."validityPeriod",
             brc."leadTime",cerp."companyERPCode"
      from "buyerRateContracts" brc
      join "companyERPCodeMap" cerp on brc."companyERPCodeMapId" = cerp."companyERPCodeMapId"
      join "companies" c on c."companyId" = brc."companyId" and c."statusId" = '1'
      left join "companyBranches" cb on cb."branchId" = brc."branchId" and cb."statusId" = '1'
      where brc."statusId" = '1' and cerp."statusId" = '1'
    )
    select mmt."materialId", mb."brandName", mc."categoryName", mmt."productName", mmt."variantName",
    mmt."productSpecification", mmt."productSpecificationJSON", mmt."productDescription", mmt."shortDescription",mmt."listPrice",
    concat(mmt."UOMValue", ' ', mmt."UOM") as "UOM",
    case when cte."materialId" is not null then 'ARC' end as "ARC", cte."companyName" as "arcCompanyName",
    cte."branchName", cte."unitPrice", cte."validityPeriod", cte."companyERPCode", cte."leadTime" as "arcLeadTime"
    from "materialMasterTemp" mmt
    left join cte on cte."materialId" = mmt."materialId"
    left join "materialBrands" mb on mb."brandId" = mmt."brandId"
    left join "materialCategories" mc on mc."categoryId" = mmt."categoryId"
    where mmt."statusId" = '1' and mmt."productSpecification" is not null;
    """
    df = pd.read_sql(query, conn)
    df.to_json(TEMP_RAW, orient="records", lines=True)

    grouped_temp = {}
    temp_material_json = {}
    with open(TEMP_RAW, "r", encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            mid = str(row["materialId"])
            if mid not in grouped_temp:
                grouped_temp[mid] = {
                    "id": mid, "materialId": row["materialId"],
                    "brandName": row.get("brandName"), "categoryName": row.get("categoryName"),
                    "productName": row.get("productName"), "variantName": row.get("variantName"),
                    "productSpecification": row.get("productSpecification"),
                    "productSpecification_normalized": normalize_productSpecification(row.get("productSpecification", "")),
                    "productDescription": row.get("productDescription"),
                    "shortDescription": row.get("shortDescription"), "listPrice": row.get("listPrice"),
                    "UOM": row.get("UOM"), "isTemporary": "true",
                    "companyERPCodes": [], "ARCvendors": []
                }
                temp_material_json[mid] = row.get("productSpecificationJSON")
            if row.get("ARC"):
                arcVendor = {
                    "ARC": row.get("ARC"), "companyName": row.get("arcCompanyName"),
                    "branchName": row.get("branchName"), "UnitPrice": row.get("unitPrice"),
                    "validityPeriod": row.get("validityPeriod"), "companyERPCode": row.get("companyERPCode"),
                    "arcLeadTime": row.get("arcLeadTime")
                }
                if arcVendor not in grouped_temp[mid]["ARCvendors"]:
                    grouped_temp[mid]["ARCvendors"].append(arcVendor)
            if row.get("companyERPCode"):
                code = row["companyERPCode"]
                if code not in grouped_temp[mid]["companyERPCodes"]:
                    grouped_temp[mid]["companyERPCodes"].append(code)

    with open(TEMP_GROUPED, "w", encoding="utf-8") as f:
        for doc in grouped_temp.values():
            f.write(json.dumps(doc, ensure_ascii=False) + "\n")
    print("grouped temp materials:", len(grouped_temp))

    upload_file(client, "temp", TEMP_GROUPED, batch_size=5000)
    delete_stale_documents(client, "temp", grouped_temp.keys())
    return grouped_temp, temp_material_json


def run_vmi(conn, client):
    print("\n=== VMI (vmi_tags) ===")
    query = """
    SELECT
        mm."materialId",
        CASE WHEN "vmiPerm"."permMaterialId" IS NOT NULL THEN 'VMI' END AS "VMI_perm",
        "vmiPerm"."materialId" AS "vmiPerm_linkedMaterialId"
    FROM "materialMaster" mm
    LEFT JOIN "VMIContractItems" "vmiPerm"
        ON "vmiPerm"."permMaterialId" = mm."materialId"
        AND "vmiPerm"."statusId" = 1
    WHERE mm."statusId" = '1'
    AND "vmiPerm"."permMaterialId" IS NOT NULL;
    """
    df = pd.read_sql(query, conn)
    df.to_json(VMI_RAW, orient="records", lines=True)

    def to_int(val):
        return None if val is None else int(val)

    vmi_docs = {}
    with open(VMI_RAW, "r", encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            mid = to_int(row.get("materialId"))
            if row.get("VMI_perm"):
                linked = to_int(row.get("vmiPerm_linkedMaterialId"))
                if mid is not None and linked is not None:
                    key = f"{mid}_perm"
                    vmi_docs[key] = {"id": key, "materialId": mid, "linkedMaterialId": linked}
            if row.get("VMI_direct"):
                linked = to_int(row.get("vmiDirect_linkedMaterialId"))
                if mid is not None and linked is not None:
                    key = f"{mid}_direct"
                    vmi_docs[key] = {"id": key, "materialId": mid, "linkedMaterialId": linked}

    with open(VMI_GROUPED, "w", encoding="utf-8") as f:
        for doc in vmi_docs.values():
            f.write(json.dumps(doc, ensure_ascii=False) + "\n")
    print("vmi docs:", len(vmi_docs))

    upload_file(client, "vmi_tags", VMI_GROUPED, batch_size=500)
    delete_stale_documents(client, "vmi_tags", vmi_docs.keys())

def main():
    print("=" * 70)
    print(f"Typesense sync started: {datetime.now():%Y-%m-%d %H:%M:%S}  (date tag: {DATE_TAG})")
    print("=" * 70)

    if not TYPESENSE_API_KEY:
        raise RuntimeError(
            "TS_API_KEY is not set. Set it as an environment variable before running."
        )

    client = typesense.Client({
        'nodes': [{'host': TYPESENSE_HOST, 'port': '443', 'protocol': 'https'}],
        'api_key': TYPESENSE_API_KEY,
        'connection_timeout_seconds': 300
    })

    conn = None
    try:
        conn = get_db_connection()
        grouped, material_json = run_main(conn, client)
    finally:
        _close_conn(conn, "Main")

    conn = None
    try:
        conn = get_db_connection()
        grouped_temp, temp_material_json = run_temp(conn, client)
    finally:
        _close_conn(conn, "Temp")

    conn = None
    try:
        conn = get_db_connection()
        run_vmi(conn, client)
    finally:
        _close_conn(conn, "VMI")

    run_derived_collections(client, grouped, grouped_temp)
    run_material_attributes(
        client, grouped, material_json, grouped_temp, temp_material_json
    )

    cleanup_old_files()
    print(f"\nSync finished OK: {datetime.now():%Y-%m-%d %H:%M:%S}")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("\n!!! SYNC FAILED !!!")
        traceback.print_exc()
        sys.exit(1)