"""
Document follow-ups after 'Offer Accepted'.

When the seller accepts the offer, Diane emails the Seller Bill of Sale and asks for three documents:
the signed Bill of Sale, a copy of the driver's license and a copy of the title
(webhooks.handle_offer_accepted). This module chases the seller when they do not come back:

    48 h with no reply  -> reminder 1 to the seller (Bill of Sale attached, lists what is missing)
    48 h more           -> reminder 2 to the seller
    48 h more           -> no more seller emails; Dale and Kaitlin get one email with the seller's
                           details so they follow up by hand
    (The delays are REMINDER_1_AFTER / REMINDER_2_AFTER / TEAM_AFTER below; see the TEMPORARY note.)

Rules agreed with the client (Dec 2026):
  * The clock is 48 hours, counted from the latest of: the Bill of Sale email, the last reminder,
    the seller's last reply, or the date the seller promised to send the documents.
  * Follow-ups stop only when all three documents are in, or the lead leaves 'Offer Accepted'.
  * A partial reply (one or two documents) restarts the clock; the next reminder asks only for
    what is still missing. The reminder count does not reset.
  * "I will send them next week" is read by the LLM and stored (documents_promised_at); nothing is
    sent before that date. 48 h after it, the next reminder goes out.
  * Leads that were already 'Offer Accepted' before this shipped have no documents_requested_at
    and are never touched.
  * The Quickbase status is never changed.

Everything is driven by timestamps in the leads table, so a restart or redeploy cannot lose a
follow-up or send one twice. document_followup_loop() runs run_document_followups() every hour
(DOCUMENT_FOLLOWUP_INTERVAL_SECONDS); POST /webhooks/document-followups/run runs it on demand.
"""
import asyncio
import base64
import html
import logging
import os
import re
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Set

from app.backend.config import settings
from app.database.queries import Queries

DB_TABLE_NAME = os.environ.get("DB_TABLE_NAME")

# Key -> label used in the emails. Order is the order shown to the seller.
REQUIRED_DOCUMENTS: Dict[str, str] = {
    "bill_of_sale": "Signed Bill of Sale",
    "drivers_license": "Copy of a valid Driver's License",
    "title": "Copy of the truck title",
}
DOCUMENT_COLUMNS: Dict[str, str] = {key: f"doc_{key}_received" for key in REQUIRED_DOCUMENTS}

# Filename hints, checked before the vision model is asked.
FILENAME_HINTS: Dict[str, tuple] = {
    "bill_of_sale": ("bill", "sale", "bos", "signed", "agreement"),
    "drivers_license": ("dl", "license", "licence", "driver", "driving", "idcard", "id_card", "id card"),
    "title": ("title",),
}
VISION_LABELS = {"BILL_OF_SALE": "bill_of_sale", "DRIVERS_LICENSE": "drivers_license", "TITLE": "title"}

def _minutes(env_name: str, default_minutes: float) -> timedelta:
    try:
        return timedelta(minutes=float(os.getenv(env_name, default_minutes)))
    except ValueError:
        return timedelta(minutes=default_minutes)


# ⚠️ TEMPORARY TEST TIMINGS (set Dec 4, 2026 for testing in production; revert afterwards):
#   reminder 1 after 3 min, reminder 2 after 3 more (6 min), team email after 4 more (10 min),
#   scheduler every 60 s.
# PRODUCTION VALUES: 2880 minutes (48 h) for each step and a 3600 s scheduler, i.e.
#   REMINDER_1_AFTER = _minutes("DOCUMENT_REMINDER_1_AFTER_MINUTES", 2880)
#   REMINDER_2_AFTER = _minutes("DOCUMENT_REMINDER_2_AFTER_MINUTES", 2880)
#   TEAM_AFTER       = _minutes("DOCUMENT_TEAM_AFTER_MINUTES", 2880)
#   DEFAULT_SCHEDULER_SECONDS = 3600
# The env variables override the defaults without a code change.
REMINDER_1_AFTER = _minutes("DOCUMENT_REMINDER_1_AFTER_MINUTES", 3)    # after the Bill of Sale email
REMINDER_2_AFTER = _minutes("DOCUMENT_REMINDER_2_AFTER_MINUTES", 3)    # after reminder 1
TEAM_AFTER = _minutes("DOCUMENT_TEAM_AFTER_MINUTES", 4)                # after reminder 2
DEFAULT_SCHEDULER_SECONDS = 60
STEP_DELAYS = {0: REMINDER_1_AFTER, 1: REMINDER_2_AFTER, 2: TEAM_AFTER}  # by reminders already sent
MAX_SELLER_REMINDERS = 2
REMINDER_SUBJECTS = {1: "document_reminder_1", 2: "document_reminder_2"}  # communication_subject keys
DOCUMENT_EMAIL_SUBJECTS = {"post_acceptance_documents", *REMINDER_SUBJECTS.values()}
TEAM_ALERT_TYPE = "documents_overdue"

# Added to the leads table at startup (ensure_followup_columns); ADD COLUMN IF NOT EXISTS.
FOLLOWUP_COLUMNS: Dict[str, str] = {
    "documents_requested_at": "TIMESTAMP WITHOUT TIME ZONE",
    "documents_last_reply_at": "TIMESTAMP WITHOUT TIME ZONE",
    "documents_promised_at": "TIMESTAMP WITHOUT TIME ZONE",
    "documents_last_followup_at": "TIMESTAMP WITHOUT TIME ZONE",
    "documents_followup_count": "INTEGER DEFAULT 0",
    **{col: "INTEGER DEFAULT 0" for col in DOCUMENT_COLUMNS.values()},
}


# ----------------------------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------------------------
def utcnow() -> datetime:
    """Naive UTC, like the rest of the leads table (TIMESTAMP WITHOUT TIME ZONE)."""
    return datetime.utcnow().replace(microsecond=0)


def _ts(value) -> Optional[datetime]:
    """Column value -> naive datetime (asyncpg gives datetimes; tests and JSON may give strings)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "")).replace(tzinfo=None)
    except ValueError:
        return None


def _flag(value) -> bool:
    try:
        return int(value or 0) == 1
    except (TypeError, ValueError):
        return str(value).strip().lower() in ("true", "t", "yes")


async def _set(conn, record_id: int, column: str, value):
    await conn.fetchrow(
        Queries.UPDATE_RECORD.format(table_name=DB_TABLE_NAME, set_clause=column, where_key="record_id"),
        value, int(record_id),
    )


async def ensure_followup_columns(conn=None):
    """Create the follow-up columns if they are missing. Called at app startup."""
    from app.database.database import get_connection
    own = conn is None
    if own:
        conn = await get_connection()
    try:
        for column, column_type in FOLLOWUP_COLUMNS.items():
            await conn.execute(Queries.ADD_COLUMN.format(table_name=DB_TABLE_NAME, column_name=column, column_type=column_type))
        logging.info(f"[DOC-FOLLOWUP] Follow-up columns present on {DB_TABLE_NAME}")
    finally:
        if own:
            await conn.close()


# ----------------------------------------------------------------------------------------------
# Which documents are in / missing
# ----------------------------------------------------------------------------------------------
def received_documents(row: dict) -> List[str]:
    return [key for key, col in DOCUMENT_COLUMNS.items() if _flag(row.get(col))]


def missing_documents(row: dict) -> List[str]:
    """Labels of the documents still missing, in the order shown to the seller."""
    return [label for key, label in REQUIRED_DOCUMENTS.items() if not _flag(row.get(DOCUMENT_COLUMNS[key]))]


def documents_from_filename(filename: str) -> Optional[str]:
    name = re.sub(r"[\s\-_.]+", " ", (filename or "").lower())
    for key, hints in FILENAME_HINTS.items():
        for hint in hints:
            # short hints ("dl", "id card") must be whole words; longer ones may be substrings
            if len(hint) <= 3 and re.search(rf"\b{re.escape(hint)}\b", name):
                return key
            if len(hint) > 3 and hint.replace("_", " ") in name:
                return key
    return None


def _image_payload(att: dict) -> Optional[tuple]:
    """(mime, base64) for the vision model; PDFs are rendered to a PNG of their first page."""
    content = att.get("content")
    if content is None:
        return None
    if isinstance(content, str):
        content = base64.b64decode(content)
    ctype = (att.get("content_type") or "").lower()
    name = (att.get("filename") or "").lower()
    if ctype == "application/pdf" or name.endswith(".pdf"):
        import pymupdf
        doc = pymupdf.open(stream=content, filetype="pdf")
        if len(doc) == 0:
            return None
        png = doc[0].get_pixmap(dpi=110).tobytes("png")
        return "image/png", base64.b64encode(png).decode("ascii")
    if ctype.startswith("image/") or name.endswith((".jpg", ".jpeg", ".png", ".webp", ".heic")):
        mime = ctype if ctype.startswith("image/") else "image/jpeg"
        return mime, base64.b64encode(content).decode("ascii")
    return None


async def classify_document_image(att: dict) -> Optional[str]:
    """
    Ask the vision model which required document a file is. Phone photos arrive as IMG_1234.jpg,
    so the filename says nothing. Returns a REQUIRED_DOCUMENTS key or None.
    """
    payload = _image_payload(att)
    if not payload:
        return None
    mime, b64 = payload
    from openai import AsyncOpenAI
    client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
    prompt = (
        "A truck seller sent this file after accepting our offer. Which document is it? "
        "Reply with exactly one word from: BILL_OF_SALE (a Bill of Sale / sale agreement, signed or not), "
        "DRIVERS_LICENSE (a driver's license or government ID card), TITLE (a vehicle title / certificate of title), "
        "OTHER (anything else, including photos of the truck)."
    )
    response = await client.chat.completions.create(
        model=settings.OPENAI_MODEL,
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}", "detail": "low"}},
            ],
        }],
        max_tokens=10,
        temperature=0.0,
    )
    answer = (response.choices[0].message.content or "").strip().upper()
    for label, key in VISION_LABELS.items():
        if label in answer:
            return key
    return None


async def detect_documents(attachments: Iterable[dict]) -> Set[str]:
    """Required-document keys found in the attachments: by filename first, then by looking at the file."""
    found: Set[str] = set()
    for att in attachments or []:
        key = documents_from_filename(att.get("filename") or "")
        if key is None:
            try:
                key = await classify_document_image(att)
            except Exception as e:
                logging.warning(f"[DOC-FOLLOWUP] Could not classify '{att.get('filename')}': {e}")
                key = None
        if key:
            found.add(key)
    return found


# ----------------------------------------------------------------------------------------------
# State changes
# ----------------------------------------------------------------------------------------------
async def mark_documents_requested(conn, record_id: int, now: Optional[datetime] = None):
    """The Bill of Sale email went out: start (or restart) the 48 h clock with no reminders sent."""
    now = now or utcnow()
    await _set(conn, record_id, "documents_requested_at", now)
    await _set(conn, record_id, "documents_followup_count", 0)
    await _set(conn, record_id, "documents_last_followup_at", None)
    await _set(conn, record_id, "documents_promised_at", None)
    logging.info(f"[DOC-FOLLOWUP] record_id={record_id}: documents requested at {now}, follow-up clock started")


async def record_seller_documents_reply(conn, record_id: int, document_attachments: list, body_text: str,
                                        now: Optional[datetime] = None) -> dict:
    """
    The seller replied while the lead is 'Offer Accepted'. Mark the documents that arrived, restart
    the 48 h clock, and read a promised date ("I'll send it next week") from the text.
    """
    now = now or utcnow()
    record_id = int(record_id)
    row = dict(await conn.fetchrow(f'SELECT * FROM "{DB_TABLE_NAME}" WHERE record_id = $1', record_id) or {})

    received = await detect_documents(document_attachments)
    for key in received:
        if not _flag(row.get(DOCUMENT_COLUMNS[key])):
            await _set(conn, record_id, DOCUMENT_COLUMNS[key], 1)
        row[DOCUMENT_COLUMNS[key]] = 1
    await _set(conn, record_id, "documents_last_reply_at", now)

    missing = missing_documents(row)
    promised = None
    if missing and (body_text or "").strip():
        try:
            from app.models.llm import extract_document_promise
            promised_str = await extract_document_promise(body_text, today=now.date())
            if promised_str:
                promised = datetime.strptime(promised_str, "%Y-%m-%d")
        except Exception as e:
            logging.warning(f"[DOC-FOLLOWUP] record_id={record_id}: promised-date extraction failed: {e}")
    # A new reply always replaces the old promise (or clears it).
    await _set(conn, record_id, "documents_promised_at", promised)

    if not missing:
        await _set(conn, record_id, "docs_received", 1)

    logging.info(
        f"[DOC-FOLLOWUP] record_id={record_id}: reply at {now}; received now={sorted(received)}; "
        f"still missing={missing}; promised={promised.date() if promised else None}"
    )
    return {"received": sorted(received), "missing": missing, "promised_at": promised}


# ----------------------------------------------------------------------------------------------
# Deciding what is due
# ----------------------------------------------------------------------------------------------
def followup_action(row: dict, now: Optional[datetime] = None) -> Optional[str]:
    """
    'reminder_1', 'reminder_2', 'team' or None for this lead right now.
    """
    now = now or utcnow()
    if (row.get("status") or "").strip().lower() != "offer accepted":
        return None
    requested = _ts(row.get("documents_requested_at"))
    if requested is None:
        return None  # accepted before this feature existed, or Bill of Sale never sent
    if not missing_documents(row):
        return None
    try:
        count = int(row.get("documents_followup_count") or 0)
    except (TypeError, ValueError):
        count = 0
    if count > MAX_SELLER_REMINDERS:
        return None  # team already asked to follow up by hand
    promised = _ts(row.get("documents_promised_at"))
    if promised and now < promised:
        return None
    anchors = [requested, _ts(row.get("documents_last_followup_at")), _ts(row.get("documents_last_reply_at")), promised]
    anchor = max(t for t in anchors if t is not None)
    if now < anchor + STEP_DELAYS[count]:
        return None
    if count < MAX_SELLER_REMINDERS:
        return f"reminder_{count + 1}"
    return "team"


# ----------------------------------------------------------------------------------------------
# Sending
# ----------------------------------------------------------------------------------------------
async def send_document_reminder(conn, row: dict, number: int, now: Optional[datetime] = None) -> bool:
    """Reminder `number` (1 or 2) to the seller through the normal agent/template pipeline."""
    from app.routers.agent import webhook_call_agent
    from app.utils.bill_of_sale import build_seller_bill_of_sale

    now = now or utcnow()
    record_id = int(row["record_id"])
    if not row.get("seller_email"):
        logging.warning(f"[DOC-FOLLOWUP] record_id={record_id}: no seller email, reminder {number} not sent")
        return False
    missing = missing_documents(row)
    bill_of_sale = build_seller_bill_of_sale(row)
    await _set(conn, record_id, "communication_subject", REMINDER_SUBJECTS[number])
    await _set(conn, record_id, "communication_status", 1)
    await webhook_call_agent(
        record_id=record_id,
        set_missing_truck_none=True,
        attachments=[dict(bill_of_sale)],
        extra_template_fields={"MISSING_DOCUMENTS": missing, "REMINDER_NUMBER": number},
    )
    await _set(conn, record_id, "documents_followup_count", number)
    await _set(conn, record_id, "documents_last_followup_at", now)
    logging.info(f"[DOC-FOLLOWUP] record_id={record_id}: reminder {number} sent to seller; missing={missing}")
    return True


def _fmt(value) -> str:
    if value is None or value == "":
        return "N/A"
    ts = _ts(value) if not isinstance(value, (int, float)) else None
    if ts:
        return ts.strftime("%b %d, %Y %H:%M UTC") if (ts.hour or ts.minute) else ts.strftime("%b %d, %Y")
    return html.escape(str(value))


def team_followup_html(row: dict, now: Optional[datetime] = None) -> str:
    """Email body for Dale and Kaitlin: everything they need to chase the seller by hand."""
    from app.utils.bill_of_sale import seller_name
    now = now or utcnow()
    record_id = row.get("record_id")
    name = seller_name(row)
    truck = " ".join(str(row.get(k)) for k in ("year", "make", "model") if row.get(k)) or "N/A"
    price = row.get("offer_price")
    price = f"${float(price):,.2f}".replace(".00", "") if price not in (None, "") else "N/A"
    received = [REQUIRED_DOCUMENTS[k] for k in received_documents(row)]
    missing = missing_documents(row)
    record_url = f"https://{settings.QB_REALM}/db/{settings.QB_TABLE_ID}?a=dr&rid={record_id}"
    count = int(row.get("documents_followup_count") or 0)

    def rows(pairs):
        return "".join(
            f'<tr><td style="padding:6px 10px;font-weight:bold;color:#555;width:190px;">{html.escape(k)}</td>'
            f'<td style="padding:6px 10px;color:#333;">{v}</td></tr>' for k, v in pairs
        )

    def ul(items, empty):
        return "<ul style='margin:4px 0 0 18px;padding:0;'>" + "".join(f"<li>{html.escape(i)}</li>" for i in items) + "</ul>" if items else empty

    return f"""
    <html><body style="font-family:Arial,sans-serif;line-height:1.5;color:#333;">
    <div style="max-width:760px;margin:0 auto;padding:20px;">
      <div style="background:#b45309;color:#fff;padding:14px 18px;border-radius:6px 6px 0 0;">
        <h2 style="margin:0;">Manual follow-up needed: seller documents</h2>
        <p style="margin:6px 0 0;"><strong>REF ID:</strong> {html.escape(str(record_id))}</p>
      </div>
      <div style="background:#f9f9f9;border:1px solid #ddd;padding:18px;">
        <div style="background:#fff3cd;border-left:4px solid #ffc107;padding:12px;margin-bottom:18px;">
          <strong>Action required:</strong> the seller accepted the offer and received the Bill of Sale,
          but has not sent all the documents after {count} automatic reminder(s). No more automatic emails
          will be sent. Please contact the seller directly.
        </div>
        <h3 style="color:#b45309;border-bottom:2px solid #b45309;padding-bottom:4px;">Seller</h3>
        <table cellpadding="0" cellspacing="0">{rows([
            ("Name", html.escape(name or "N/A")),
            ("Email", html.escape(str(row.get("seller_email") or "N/A"))),
            ("Phone", html.escape(str(row.get("seller_phone") or "N/A"))),
            ("City / State", html.escape(f"{row.get('location_city') or 'N/A'} / {row.get('state') or 'N/A'}")),
            ("Pickup address", html.escape(str(row.get("pick_up_address") or "N/A"))),
        ])}</table>
        <h3 style="color:#b45309;border-bottom:2px solid #b45309;padding-bottom:4px;">Deal</h3>
        <table cellpadding="0" cellspacing="0">{rows([
            ("Truck", html.escape(truck)),
            ("VIN", html.escape(str(row.get("vin") or "N/A"))),
            ("Offer accepted for", html.escape(price)),
            ("Bill of Sale sent on", _fmt(row.get("documents_requested_at"))),
            ("Reminders sent", f"{count} (last on {_fmt(row.get('documents_last_followup_at'))})"),
            ("Seller's last reply", _fmt(row.get("documents_last_reply_at"))),
            ("Seller promised to send by", _fmt(row.get("documents_promised_at"))),
        ])}</table>
        <h3 style="color:#b45309;border-bottom:2px solid #b45309;padding-bottom:4px;">Documents</h3>
        <table cellpadding="0" cellspacing="0">{rows([
            ("Still missing", ul(missing, "None")),
            ("Already received", ul(received, "None yet")),
        ])}</table>
        <p style="margin-top:18px;"><strong><a href="{html.escape(record_url)}" target="_blank">Open the record in Quickbase</a></strong></p>
      </div>
      <div style="background:#333;color:#fff;padding:12px;text-align:center;border-radius:0 0 6px 6px;">
        This is an automated alert from the Ugly Truck AI Automation System ({now.strftime('%b %d, %Y %H:%M UTC')})
      </div>
    </div>
    </body></html>
    """


def team_followup_extra_recipients() -> List[str]:
    """hardcodings.emails.documents_overdue_extra_to in user_config.yaml (testing aid), else []."""
    try:
        import yaml
        with open(os.getenv("USER_CONFIG_PATH"), "r") as f:
            extra = yaml.safe_load(f)["hardcodings"]["emails"].get("documents_overdue_extra_to") or []
        return [e for e in extra if isinstance(e, str) and e.strip()]
    except Exception as e:
        logging.warning(f"[DOC-FOLLOWUP] could not read documents_overdue_extra_to: {e}")
        return []


async def send_team_followup_request(conn, row: dict, now: Optional[datetime] = None) -> bool:
    """Day 6: tell Dale and Kaitlin to follow up by hand. Marks the lead so nothing else is sent."""
    from app.communication.conversation_repository import send_alert_to_dale
    now = now or utcnow()
    record_id = int(row["record_id"])
    await send_alert_to_dale(
        record_id=record_id,
        alert_type=TEAM_ALERT_TYPE,
        message=team_followup_html(row, now),
        subject=f"Manual Follow-up Needed: Seller Documents - REF ID: {record_id}",
        extra_to=team_followup_extra_recipients(),
    )
    await _set(conn, record_id, "documents_followup_count", MAX_SELLER_REMINDERS + 1)
    await _set(conn, record_id, "documents_last_followup_at", now)
    logging.info(f"[DOC-FOLLOWUP] record_id={record_id}: team asked to follow up by hand; missing={missing_documents(row)}")
    return True


# ----------------------------------------------------------------------------------------------
# The job
# ----------------------------------------------------------------------------------------------
async def run_document_followups(conn=None, now: Optional[datetime] = None) -> List[dict]:
    """One pass: send whatever is due. Returns [{record_id, action, sent}] for logging / the endpoint."""
    from app.database.database import get_connection
    now = now or utcnow()
    own = conn is None
    if own:
        conn = await get_connection()
    results = []
    try:
        rows = await conn.fetch(
            f'SELECT * FROM "{DB_TABLE_NAME}" WHERE lower(status) = $1 AND documents_requested_at IS NOT NULL',
            "offer accepted",
        )
        for raw in rows:
            row = dict(raw)
            action = followup_action(row, now)
            if not action:
                continue
            record_id = row.get("record_id")
            sent = False
            try:
                if action == "team":
                    sent = await send_team_followup_request(conn, row, now)
                else:
                    sent = await send_document_reminder(conn, row, int(action[-1]), now)
            except Exception as e:
                # Counters were not bumped, so the next pass retries.
                logging.exception(f"[DOC-FOLLOWUP] record_id={record_id}: {action} failed: {e}")
            results.append({"record_id": record_id, "action": action, "sent": sent})
    finally:
        if own:
            await conn.close()
    if results:
        logging.info(f"[DOC-FOLLOWUP] pass at {now}: {results}")
    return results


async def document_followup_loop(interval_seconds: int, initial_delay: int = 60):
    """Runs run_document_followups() forever, every `interval_seconds`. Started from app startup."""
    await asyncio.sleep(initial_delay)  # let the HTTP server come up: the agent posts to our own endpoints
    while True:
        try:
            await run_document_followups()
        except Exception as e:
            logging.exception(f"[DOC-FOLLOWUP] pass failed: {e}")
        await asyncio.sleep(interval_seconds)


def start_document_followup_loop() -> Optional[asyncio.Task]:
    """DOCUMENT_FOLLOWUP_INTERVAL_SECONDS (default DEFAULT_SCHEDULER_SECONDS); 0 disables the job."""
    try:
        seconds = int(os.getenv("DOCUMENT_FOLLOWUP_INTERVAL_SECONDS", str(DEFAULT_SCHEDULER_SECONDS)))
    except ValueError:
        seconds = DEFAULT_SCHEDULER_SECONDS
    if seconds <= 0:
        logging.info("[DOC-FOLLOWUP] disabled (DOCUMENT_FOLLOWUP_INTERVAL_SECONDS <= 0)")
        return None
    logging.info(f"[DOC-FOLLOWUP] scheduler started: every {seconds}s")
    return asyncio.create_task(document_followup_loop(seconds))
