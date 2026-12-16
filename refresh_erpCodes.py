import os
import json
import hashlib
import logging
import pg8000
import typesense
from dotenv import load_dotenv

# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

load_dotenv()

COLLECTION_NAME = os.getenv(
    "TS_COLLECTION",
    "erp_code_maps_replica"
)

BATCH_SIZE = 1000

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

# --------------------------------------------------
# POSTGRESQL CONNECTION
# --------------------------------------------------

def get_postgres_connection():

    return pg8000.connect(
        host=os.getenv("PG_HOST"),
        database=os.getenv("PG_DATABASE"),
        user=os.getenv("PG_USER"),
        password=os.getenv("PG_PASSWORD"),
        port=int(os.getenv("PG_PORT", 5432))
    )

# --------------------------------------------------
# TYPESENSE CONNECTION
# --------------------------------------------------

def get_typesense_client():

    return typesense.Client({
        "nodes": [{
            "host": os.getenv("TS_HOST"),
            "port": int(os.getenv("TS_PORT", 443)),
            "protocol": os.getenv("TS_PROTOCOL", "https")
        }],
        "api_key": os.getenv("TS_API_KEY"),
        "connection_timeout_seconds": 30
    })

# --------------------------------------------------
# FETCH ERP MAPPING DATA
# --------------------------------------------------

def fetch_erp_mapping_data():

    query = """
        SELECT DISTINCT
            TRIM("companyERPCode") AS "companyERPCode",
            NULLIF(TRIM("companyProdName"), '') AS "companyProdSpec",
            "materialId"
        FROM "companyERPCodeMap"
        WHERE
            "statusId" = 1
            AND "companyERPCode" IS NOT NULL
            AND TRIM("companyERPCode") <> ''
            AND TRIM("companyERPCode") !~ '^[0."-]+$'
            AND UPPER(TRIM("companyERPCode")) <> 'NA'
            AND "materialId" IS NOT NULL;
    """

    logging.info("Fetching ERP mappings from PostgreSQL...")

    conn = get_postgres_connection()

    try:
        cursor = conn.cursor()
        cursor.execute(query)

        rows = cursor.fetchall()

        logging.info(
            "Fetched %s distinct ERP mapping records.",
            len(rows)
        )

        return rows

    finally:
        conn.close()

# --------------------------------------------------
# GENERATE NEW DOCUMENT ID
# --------------------------------------------------

def generate_document_id(
    erp_code,
    prod_spec,
    material_id
):

    key = json.dumps(
        [
            erp_code,
            prod_spec,
            int(material_id)
        ],
        ensure_ascii=False,
        separators=(",", ":")
    )

    hash_value = hashlib.sha256(
        key.encode("utf-8")
    ).hexdigest()

    return "erp_" + hash_value

# --------------------------------------------------
# PREPARE TYPESENSE DOCUMENTS
# --------------------------------------------------

def prepare_documents(rows):

    documents = []
    current_ids = set()

    for erp_code, prod_spec, material_id in rows:

        erp_code = str(erp_code).strip()

        if prod_spec is not None:
            prod_spec = str(prod_spec).strip() or None

        material_id = int(material_id)

        document_id = generate_document_id(
            erp_code,
            prod_spec,
            material_id
        )

        document = {
            "id": document_id,
            "companyERPCode": erp_code,
            "materialId": material_id
        }

        if prod_spec:
            document["companyProdSpec"] = prod_spec

        documents.append(document)
        current_ids.add(document_id)

    logging.info(
        "Prepared %s documents with new IDs.",
        len(documents)
    )

    return documents, current_ids

# --------------------------------------------------
# FETCH EXISTING TYPESENSE DOCUMENT IDS
# --------------------------------------------------

def get_existing_ids(client):

    logging.info(
        "Fetching existing document IDs from Typesense..."
    )

    response = client.collections[
        COLLECTION_NAME
    ].documents.export()

    existing_ids = set()

    for line in response.splitlines():

        if not line.strip():
            continue

        document = json.loads(line)

        if document.get("id") is not None:
            existing_ids.add(str(document["id"]))

    logging.info(
        "Found %s existing document IDs.",
        len(existing_ids)
    )

    return existing_ids

# --------------------------------------------------
# VERIFY IMPORT RESPONSE
# --------------------------------------------------

def verify_import_response(response, expected_count):

    if isinstance(response, str):

        results = [
            json.loads(line)
            for line in response.splitlines()
            if line.strip()
        ]

    elif isinstance(response, list):
        results = response

    else:
        raise RuntimeError(
            "Unexpected Typesense import response format."
        )

    if len(results) != expected_count:

        raise RuntimeError(
            f"Import response count mismatch. "
            f"Expected {expected_count}, received {len(results)}."
        )

    errors = [
        result for result in results
        if not result.get("success", False)
    ]

    if errors:

        logging.error(
            "Failed import examples: %s",
            errors[:5]
        )

        raise RuntimeError(
            f"{len(errors)} documents failed to import. "
            "Old documents will NOT be deleted."
        )

# --------------------------------------------------
# IMPORT DOCUMENTS IN BATCHES
# --------------------------------------------------

def import_documents(client, documents):

    total = len(documents)

    logging.info(
        "Starting Typesense import of %s documents...",
        total
    )

    for start in range(0, total, BATCH_SIZE):

        batch = documents[
            start:start + BATCH_SIZE
        ]

        response = client.collections[
            COLLECTION_NAME
        ].documents.import_(
            batch,
            {"action": "upsert"}
        )

        verify_import_response(
            response,
            len(batch)
        )

        logging.info(
            "Successfully imported %s / %s documents.",
            min(start + len(batch), total),
            total
        )

    logging.info("All documents imported successfully.")

# --------------------------------------------------
# DELETE OLD DOCUMENT IDS
# --------------------------------------------------

def delete_stale_documents(client, existing_ids, current_ids):

    stale_ids = list(existing_ids - current_ids)

    total_stale = len(stale_ids)

    if total_stale == 0:
        logging.info("No stale documents found.")
        return

    logging.info(
        "Found %s stale documents to delete.",
        total_stale
    )

    DELETE_BATCH_SIZE = 500
    SERVER_BATCH_SIZE = 1000

    total_deleted = 0

    for start in range(0, total_stale, DELETE_BATCH_SIZE):

        batch = stale_ids[start:start + DELETE_BATCH_SIZE]

        # Escape string IDs for Typesense filter syntax
        escaped_ids = [
            "`" + str(doc_id).replace("\\", "\\\\").replace("`", "\\`") + "`"
            for doc_id in batch
        ]

        filter_expression = "id:=[" + ",".join(escaped_ids) + "]"

        result = client.collections[
            COLLECTION_NAME
        ].documents.delete({
            "filter_by": filter_expression,
            "batch_size": SERVER_BATCH_SIZE
        })

        deleted = int(result.get("num_deleted", 0))
        total_deleted += deleted

        logging.info(
            "Deleted %s / %s stale documents.",
            total_deleted,
            total_stale
        )

    logging.info(
        "Stale deletion completed. Total deleted: %s",
        total_deleted
    )

# --------------------------------------------------
# MAIN REFRESH PROCESS
# --------------------------------------------------

def main():

    logging.info("=" * 60)
    logging.info("ERP MAPPING REFRESH STARTED")
    logging.info("=" * 60)

    client = get_typesense_client()

    # Step 1: Get existing IDs before importing
    existing_ids = get_existing_ids(client)

    # Step 2: Fetch latest PostgreSQL records
    rows = fetch_erp_mapping_data()

    if not rows:

        raise RuntimeError(
            "PostgreSQL returned zero records. "
            "Stopping to avoid deleting existing data."
        )

    # Step 3: Generate new IDs and prepare documents
    documents, current_ids = prepare_documents(rows)

    # Step 4: Import all new documents
    import_documents(client, documents)

    # Step 5: Delete old IDs only after successful import
    delete_stale_documents(
        client,
        existing_ids,
        current_ids
    )

    logging.info("=" * 60)
    logging.info("ERP MAPPING REFRESH COMPLETED")
    logging.info("PostgreSQL records: %s", len(rows))
    logging.info("New unique IDs: %s", len(current_ids))
    logging.info("=" * 60)

if __name__ == "__main__":

    try:
        main()

    except Exception:

        logging.exception(
            "ERP MAPPING REFRESH FAILED"
        )

        raise