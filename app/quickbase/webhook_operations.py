from app.database.database import get_connection
from app.database.queries import Queries
import asyncpg
import logging

import os
from dotenv import load_dotenv
load_dotenv()
DB_TABLE_NAME = os.environ.get("DB_TABLE_NAME")

from datetime import datetime

from datetime import datetime, date

def preprocess_values(values: dict):
    processed = {}

    # === FIELD TYPE GROUPS (Based on your table schema) ===
    int_fields = {
        "record_id", "year", "mileage", "num_of_notes"
    }

    numeric_fields = {
        "seller_target", "buyer_offer", "tow_price",
        "offer_price", "price_spread"
    }

    boolean_fields = {
        "runs", "title", "fedex_label_sent", "updated_form"
    }

    # These two must remain TEXT even if "yes"/"no"
    # (because schema defines TEXT)
    boolean_like_but_text_fields = {
        "buyer_bill_of_sale_sheet_cb"
    }

    timestamp_fields = {
        "date_created", "date_modified", "maximum_date_modified"
    }

    date_fields = {
        "close_date"
    }

    # Normal text fields (no conversion)
    text_fields = {
        "last_modified_by", "source", "make", "model", "vin",
        "engine", "engine_serial_no", "transmission",
        "location_city", "state", "truck_condition_notes",
        "last_name", "seller_phone", "seller_email", "seller_make",
        "status_old", "deal_notes", "buyer_notes", "photos",
        "photo_exterior_driver_side", "photo_engine_driver_side",
        "photo_cab", "photo_engine_passenger_side",
        "photo_exterior_front", "photo_exterior_passenger_side",
        "photo_exterior_rear", "copy_photo_exterior_driver_side",
        "photo_exterior_driver_side_from_website", "photo_engine_driver_side_from_website",
        "photo_cab_from_website", "photo_engine_passenger_side_from_website",
        "photo_exterior_front_from_website", "photo_exterior_passenger_side_from_website",
        "photo_exterior_rear_from_website",
        "Photo Exterior Driver Side from website", "Photo Engine Driver Side from website",
        "Photo Cab from website", "Photo Engine Passenger Side from website",
        "Photo Exterior Front from website", "Photo Exterior Passenger Side from website",
        "Photo Exterior Rear from website",
        "scrapgo_logo", "print_pdf", "add_note",
        "user_name", "status", "pick_up_address", "pickup_contact",
        "pickup_phone", "alternative_contact", "alternative_phone",
        "buyer_bill_of_sale_google_sheet",
        "alternate_contact_pipeline", "alternate_phone_pipeline"
    }

    # === STANDARD CLEANERS ===
    def to_int(v):
        try: return int(v)
        except: return None

    def to_float(v):
        try: return float(v)
        except: return None

    def to_bool(v):
        if v is None: return None
        if isinstance(v, bool): return v

        v = str(v).strip().lower()
        if v in ["yes", "true", "1"]: return True
        if v in ["no", "false", "0"]: return False
        return None

    def to_timestamp(v):
        if not v: return None
        for fmt in ("%m-%d-%Y %I:%M %p", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(v, fmt)
            except:
                pass
        return None

    def to_date(v):
        if not v: return None
        try:
            return datetime.strptime(v, "%m-%d-%Y").date()
        except:
            try:
                return datetime.strptime(v, "%Y-%m-%d").date()
            except:
                return None

    # ======================================================
    #                     MAIN LOGIC
    # ======================================================
    for key, value in values.items():

        # Normalize blank / "None"
        if value in ("", "None", None):
            processed[key] = None
            continue

        # INT
        if key in int_fields:
            processed[key] = to_int(value)
            continue

        # NUMERIC
        if key in numeric_fields:
            processed[key] = to_float(value)
            continue

        # BOOLEAN
        if key in boolean_fields:
            processed[key] = to_bool(value)
            continue

        # BOOLEAN-LIKE but TEXT fields
        if key in boolean_like_but_text_fields:
            processed[key] = str(value)
            continue

        # TIMESTAMP
        if key in timestamp_fields:
            processed[key] = to_timestamp(value)
            continue

        # DATE
        if key in date_fields:
            processed[key] = to_date(value)
            continue

        # TEXT (leave as string)
        if key in text_fields:
            processed[key] = str(value)
            continue

        # DEFAULT fallback
        processed[key] = value

    # Automatically map 'Photo ... from website' values to standard photo columns if not already populated
    website_photo_map = {
        "Photo Exterior Driver Side from website": "photo_exterior_driver_side",
        "Photo Engine Driver Side from website": "photo_engine_driver_side",
        "Photo Cab from website": "photo_cab",
        "Photo Engine Passenger Side from website": "photo_engine_passenger_side",
        "Photo Exterior Front from website": "photo_exterior_front",
        "Photo Exterior Passenger Side from website": "photo_exterior_passenger_side",
        "Photo Exterior Rear from website": "photo_exterior_rear",
        "photo_exterior_driver_side_from_website": "photo_exterior_driver_side",
        "photo_engine_driver_side_from_website": "photo_engine_driver_side",
        "photo_cab_from_website": "photo_cab",
        "photo_engine_passenger_side_from_website": "photo_engine_passenger_side",
        "photo_exterior_front_from_website": "photo_exterior_front",
        "photo_exterior_passenger_side_from_website": "photo_exterior_passenger_side",
        "photo_exterior_rear_from_website": "photo_exterior_rear",
        "163": "photo_exterior_driver_side",
        "164": "photo_engine_driver_side",
        "165": "photo_cab",
        "166": "photo_engine_passenger_side",
        "167": "photo_exterior_front",
        "168": "photo_exterior_passenger_side",
        "169": "photo_exterior_rear",
    }
    for src_key, target_col in website_photo_map.items():
        if src_key in values:
            raw = values.get(src_key)
            if isinstance(raw, dict):
                raw = raw.get("value")
            if raw and str(raw).strip() not in ("", "None", "null") and not processed.get(target_col):
                processed[target_col] = str(raw).strip()

    return processed

async def upsert_record(conn, record_id, values):
    insert_query = Queries.INSERT_RECORD.format(table_name=DB_TABLE_NAME)
    # await insert_record(conn, record_id, values)
    args = [
        int(record_id),
        values.get("date_created"),
        values.get("date_modified"),
        values.get("last_modified_by"),
        values.get("source"),
        values.get("year"),
        values.get("make"),
        values.get("model"),
        values.get("vin"),
        values.get("mileage"),
        values.get("engine"),
        values.get("engine_serial_no"),
        values.get("transmission"),
        values.get("location_city"),
        values.get("state"),
        values.get("runs"),
        values.get("truck_condition_notes"),
        values.get("title"),
        values.get("first_name"),
        values.get("last_name"),
        values.get("seller_phone"),
        values.get("seller_email"),
        values.get("seller_make"),
        values.get("seller_target"),
        values.get("buyer_offer"),
        values.get("tow_price"),
        values.get("offer_price"),
        values.get("price_spread"),
        values.get("status_old"),
        values.get("deal_notes"),
        values.get("buyer_notes"),
        values.get("close_date"),
        values.get("photos"),
        values.get("photo_exterior_driver_side"),
        values.get("photo_engine_driver_side"),
        values.get("photo_cab"),
        values.get("photo_engine_passenger_side"),
        values.get("photo_exterior_front"),
        values.get("photo_exterior_passenger_side"),
        values.get("photo_exterior_rear"),
        values.get("copy_photo_exterior_driver_side"),
        values.get("scrapgo_logo"),
        values.get("print_pdf"),
        values.get("add_note"),
        values.get("num_of_notes"),
        values.get("maximum_date_modified"),
        values.get("user_name"),
        values.get("status"),
        values.get("fedex_label_sent"),
        values.get("pick_up_address"),
        values.get("pickup_contact"),
        values.get("pickup_phone"),
        values.get("alternative_contact"),
        values.get("alternative_phone"),
        values.get("buyer_bill_of_sale_google_sheet"),
        values.get("buyer_bill_of_sale_sheet_cb"),
        values.get("alternate_contact_pipeline"),
        values.get("alternate_phone_pipeline"),
        values.get("updated_form"),
    ]

    try:
        await conn.execute(insert_query, *args)
        print(f"[upsert_record] ✅ New entry created for record_id={record_id}")
    except asyncpg.exceptions.UniqueViolationError:
        # Repeated seller: archive the old row by nullifying its record_id,
        # then insert a fresh new entry so the full email flow runs clean.
        logging.warning(
            f"[upsert_record] ⚠️ record_id={record_id} already exists in DB. "
            f"Archiving old entry (setting record_id=NULL) and inserting new entry."
        )
        await conn.execute(
            f'UPDATE "{DB_TABLE_NAME}" SET record_id = NULL WHERE record_id = $1',
            int(record_id)
        )
        logging.info(f"[upsert_record] 🗃️ Old entry for record_id={record_id} archived (record_id set to NULL).")
        # Now insert the fresh row
        await conn.execute(insert_query, *args)
        logging.info(f"[upsert_record] ✅ New fresh entry created for repeated record_id={record_id}")

async def update_record(conn, table_name=DB_TABLE_NAME, where_key=None, record_id=None, values=None):
    # values = dict of columns to update
    # where_key = "record_id"
    record_id = int(record_id)

    if not values:
        return None  # nothing to update

    # Build SET clause dynamically
    set_clauses = []
    args = []
    idx = 1

    for column, val in values.items():
        set_clauses.append(f'"{column}" = ${idx}')
        args.append(val)
        idx += 1

    set_clause_sql = ", ".join(set_clauses)

    # WHERE condition
    where_param = f"${idx}"
    args.append(record_id)

    print("Checking the query")
    print("Table Name:", table_name)
    print("SET:", set_clause_sql)
    print("WHERE key:", where_param)
    print("WHERE param:", where_param)

    sql = f'''
        UPDATE "{table_name}"
        SET {set_clause_sql}
        WHERE "{where_key}" = {where_param}
        RETURNING *;
    '''

    return await conn.fetchrow(sql, *args)

async def delete_record(conn, record_id, where_key=None):
    print("Deleting record:", record_id)
    delete_query = f"DELETE FROM {DB_TABLE_NAME} WHERE {where_key} = $1"
    await conn.execute(delete_query, int(record_id))

"""
Below are the helper functions and endpoints for sendgrid
"""
import base64
import httpx
import os
import re

QB_REALM = os.getenv("QB_REALM")
QB_USER_TOKEN = os.getenv("QB_USER_TOKEN")
QB_TABLE_ID = os.getenv("QB_TABLE_ID")  # "br5nbqyfg"
FIELD_ID_SEQUENCE = [38, 39, 46, 47, 48, 49]
QB_FILE_FIELD_ID = 38                  # Truck Photos
QB_KEY_FIELD_ID = 3                    # record_id

# Mapping for lead info fields (Quickbase field IDs)
LEAD_INFO_FIELD_IDS = {
    "first_name": 97,
    "last_name": 21,
    "email": 23,
    "phone": 22,
    "state": 17,
    "city": 16,
    "year": 8,
    "make": 9,
    "model": 10,
    "engine": 13,
    "transmission": 15,
    "vin": 11,  # optional: written only when the seller gives it
}


async def upload_file_to_quickbase(
    record_id: int,
    field_id: int,
    filename: str,
    content: bytes,
    content_type: str,
):
    # 1) Base64 encode file bytes
    encoded = base64.b64encode(content).decode("ascii")

    # 2) Build /v1/records payload
    encoded = base64.b64encode(content).decode("ascii")
    url = "https://api.quickbase.com/v1/records"

    payload = {
        "to": QB_TABLE_ID,
        "data": [
            {
                str(QB_KEY_FIELD_ID): {"value": record_id},
                str(field_id): {
                    "value": {
                        "fileName": filename,
                        "data": encoded,
                    }
                },
            }
        ],
    }

    headers = {
        "QB-Realm-Hostname": QB_REALM,
        "Authorization": f"QB-USER-TOKEN {QB_USER_TOKEN}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(url, json=payload, headers=headers)

    if resp.status_code != 200:
        raise Exception(
            f"Quickbase file upload failed: {resp.status_code} | {resp.text}"
        )


async def update_lead_info_in_quickbase(
    record_id: int,
    lead_info: dict,
) -> None:
    """
    Update Quickbase lead information fields for a given record_id
    using the LEAD_INFO_FIELD_IDS mapping.
    """
    # Build field payload only for non-empty values, with basic type casting
    fields_payload = {}
    for key, field_id in LEAD_INFO_FIELD_IDS.items():
        raw_value = lead_info.get(key)
        if raw_value in (None, "", "null"):
            continue

        value = raw_value

        # Normalize and cast by field type
        if key == "year":
            # Quickbase Year is numeric; attempt int, skip if invalid
            try:
                value = int(str(raw_value).strip())
            except Exception:
                continue  # do not send invalid year
        else:
            # For text fields, ensure it's a clean string
            if not isinstance(raw_value, str):
                value = str(raw_value)
            value = value.strip()
            if not value:
                continue

        fields_payload[str(field_id)] = {"value": value}

    if not fields_payload:
        # Nothing to update
        return

    url = "https://api.quickbase.com/v1/records"

    payload = {
        "to": QB_TABLE_ID,
        "data": [
            {
                str(QB_KEY_FIELD_ID): {"value": record_id},
                **fields_payload,
            }
        ],
    }

    headers = {
        "QB-Realm-Hostname": QB_REALM,
        "Authorization": f"QB-USER-TOKEN {QB_USER_TOKEN}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(url, json=payload, headers=headers)

    if resp.status_code != 200:
        raise Exception(
            f"Quickbase lead info update failed: {resp.status_code} | {resp.text}"
        )

# Quickbase Field IDs for photos:
# File attachment fields: 38 (driver), 39 (engine driver), 40 (cab), 46 (engine pass), 47 (front), 48 (pass), 49 (rear)
# Website URL fields: 163 (driver), 164 (engine driver), 165 (cab), 166 (engine pass), 167 (front), 168 (pass), 169 (rear)
QB_PHOTO_FIELD_MAP = {
    "photo_exterior_driver_side": {"file_id": 38, "web_id": 163},
    "photo_engine_driver_side": {"file_id": 39, "web_id": 164},
    "photo_cab": {"file_id": 40, "web_id": 165},
    "photo_engine_passenger_side": {"file_id": 46, "web_id": 166},
    "photo_exterior_front": {"file_id": 47, "web_id": 167},
    "photo_exterior_passenger_side": {"file_id": 48, "web_id": 168},
    "photo_exterior_rear": {"file_id": 49, "web_id": 169},
}

GF_UPLOAD_URL_MARKER = "/wp-content/uploads/gravity_forms/"


async def get_record_website_photo_urls_anywhere(record_id: int) -> list:
    """
    Return every Gravity Forms upload URL stored in ANY field of the Quickbase record.

    The WordPress -> Quickbase feed is known to shift the photo URLs by one slot and drop one
    (the "from website" fields 163-169 end up holding each other's photos and one photo lands
    elsewhere or nowhere). The backend labels photos by content, so validating every website
    upload URL on the record, wherever it was stored, recovers a misplaced photo.
    """
    import re as _re
    tbl = QB_TABLE_ID or "br5nbqyfg"
    headers = {
        "QB-Realm-Hostname": QB_REALM,
        "Authorization": f"QB-USER-TOKEN {QB_USER_TOKEN}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            meta = await client.get(f"https://api.quickbase.com/v1/fields?tableId={tbl}", headers=headers)
            if meta.status_code != 200:
                logging.warning(f"[website_photo_urls] Could not list Quickbase fields ({meta.status_code}) for table {tbl}")
                return []
            field_ids = [f["id"] for f in meta.json() if f.get("fieldType") != "file"]
            resp = await client.post(
                "https://api.quickbase.com/v1/records/query",
                headers=headers,
                json={"from": tbl, "select": field_ids, "where": f"{{{QB_KEY_FIELD_ID}.EX.{record_id}}}"},
            )
            if resp.status_code != 200:
                logging.warning(f"[website_photo_urls] Quickbase query failed ({resp.status_code}) for record_id={record_id}")
                return []
            data = resp.json().get("data", [])
            if not data:
                return []
            urls = []
            for cell in data[0].values():
                value = cell.get("value") if isinstance(cell, dict) else cell
                if isinstance(value, str) and GF_UPLOAD_URL_MARKER in value:
                    for found in _re.findall(r"https?://[^\s\"'<>]+", value):
                        if GF_UPLOAD_URL_MARKER in found:
                            urls.append(found.strip().rstrip(".,;)"))
            return list(dict.fromkeys(urls))
    except Exception as e:
        logging.warning(f"[website_photo_urls] Failed for record_id={record_id}: {e}")
        return []


def _extract_file_info(file_val):
    """
    (fileName, versionNumber) for a Quickbase file-attachment cell, or (None, None) when empty.
    The records/query API returns {"url": ..., "versions": [{"fileName", "versionNumber", ...}]};
    older code expected {"fileName": ...}. Both shapes are accepted.
    """
    if not isinstance(file_val, dict):
        return None, None
    versions = [v for v in (file_val.get("versions") or []) if isinstance(v, dict)]
    if versions:
        latest = max(versions, key=lambda v: int(v.get("versionNumber") or 0))
        return latest.get("fileName") or "attached", int(latest.get("versionNumber") or 1)
    if file_val.get("fileName"):
        return file_val["fileName"], int(file_val.get("versionNumber") or 1)
    if file_val.get("url"):
        m = re.search(r"/v(\d+)/?$", str(file_val["url"]))
        return "attached", int(m.group(1)) if m else 1
    return None, None


def photo_file_url(record_id: int, field_id: int, version: int = 1, table_id: str = None) -> str:
    """Relative Quickbase REST path of a file attachment; app/routers/models.py prefixes the API base URL."""
    return f"files/{table_id or QB_TABLE_ID or 'br5nbqyfg'}/{record_id}/{field_id}/{version or 1}"


async def _fetch_photo_record_data(record_id: int):
    """Query the photo fields of one record. Returns (record_cells, table_id) or (None, None)."""
    url = "https://api.quickbase.com/v1/records/query"

    select_ids = [QB_KEY_FIELD_ID]
    for m in QB_PHOTO_FIELD_MAP.values():
        select_ids.append(m["file_id"])
        select_ids.append(m["web_id"])

    tables_to_try = []
    if QB_TABLE_ID:
        tables_to_try.append(QB_TABLE_ID)
    if "br5nbqyfg" not in tables_to_try:
        tables_to_try.append("br5nbqyfg")

    headers = {
        "QB-Realm-Hostname": QB_REALM,
        "Authorization": f"QB-USER-TOKEN {QB_USER_TOKEN}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=30) as client:
        for tbl in tables_to_try:
            payload = {
                "from": tbl,
                "select": select_ids,
                "where": f"{{{QB_KEY_FIELD_ID}.EX.{record_id}}}"
            }
            try:
                resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code == 200:
                    records = resp.json().get("data", [])
                    if records:
                        return records[0], tbl
            except Exception as e:
                logging.error(f"Failed to fetch photo status from Quickbase table {tbl}: {e}")
    return None, None


async def get_record_photo_values(record_id: int) -> dict:
    """
    Per view, BOTH the file attachment (fields 38-49) and the website URL (fields 163-169):
        {col: {"file": fileName|None, "file_version": int|None, "file_url": "files/..."|None, "web": url|None}}
    Returns {} when the record is not found.
    """
    record_data, tbl = await _fetch_photo_record_data(record_id)
    if not record_data:
        logging.warning(f"No photo data found in Quickbase for record_id={record_id}")
        return {}

    result = {}
    for col_name, mapping in QB_PHOTO_FIELD_MAP.items():
        file_name, file_version = _extract_file_info(record_data.get(str(mapping["file_id"]), {}).get("value"))
        web_val = record_data.get(str(mapping["web_id"]), {}).get("value")
        web_val = web_val.strip() if isinstance(web_val, str) and web_val.strip() else None
        result[col_name] = {
            "file": file_name,
            "file_version": file_version,
            "file_url": photo_file_url(record_id, mapping["file_id"], file_version, tbl) if file_name else None,
            "web": web_val,
        }
    return result


async def get_record_photo_status(record_id: int) -> dict:
    """
    One value per view, or None when the view has no photo.
    A file uploaded to the record (a seller's emailed photo, or one Dale attached) wins over the
    website URL: it is the newer, deliberately placed photo and replaces the website one.
    """
    values = await get_record_photo_values(record_id)
    if not values:
        return {}
    return {col: (v["file_url"] or v["web"]) for col, v in values.items()}


async def fetch_and_sync_record_photos(conn, record_id: int) -> dict:
    """
    Fetch photo statuses/URLs from Quickbase (including 'from website' fields)
    and update PostgreSQL DB so that local records have the photo URLs populated.
    """
    photos = await get_record_photo_status(int(record_id))
    if photos and conn:
        update_cols = {col: val for col, val in photos.items() if val}
        if update_cols:
            try:
                await update_record(conn, table_name=DB_TABLE_NAME, where_key="record_id", record_id=int(record_id), values=update_cols)
                logging.info(f"📸 [fetch_and_sync_record_photos] Synced {len(update_cols)} photo(s) from Quickbase into DB for record_id={record_id}: {list(update_cols.keys())}")
            except Exception as e:
                logging.error(f"❌ [fetch_and_sync_record_photos] DB update failed for record_id={record_id}: {e}")
    return photos