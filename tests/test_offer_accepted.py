"""
Offer Accepted flow: the seller accepts → the system builds the Seller Bill of Sale from the lead's
Quickbase data → Diane emails the seller ONE email with it attached, asking for the driver's license
and title → the team is alerted with the same file. The seller's reply is forwarded to the team for
manual review. Quickbase status is not changed. Postgres, Quickbase and SendGrid are stubbed.
Run from the backend directory: venv/bin/python -m unittest tests.test_offer_accepted -v
"""
import unittest
from datetime import date
from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock, patch

import pymupdf as fitz
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.routers.webhooks as wh
import app.communication.conversation_repository as cr
from app.utils.bill_of_sale import BLANK, MARKERS, bill_of_sale_values, build_seller_bill_of_sale
from app.utils.mailchimp_utils import generate_personalized_emails

from tests.test_inbound_reply import FakeConn, jpeg_bytes

RID = 5158


def lead(**overrides):
    row = {
        "record_id": RID, "id": 1, "status": "Offer Made", "first_name": "Nikhil", "last_name": "Varma",
        "seller_email": "seller@example.com", "seller_phone": "555-0100", "pick_up_address": "12 Main St, Austin, TX",
        "location_city": "Austin", "state": "TX", "year": 2019, "make": "GMC", "model": "C5500",
        "vin": "1GDJ5C1G9KF000001", "mileage": 182000, "offer_price": 4500.0, "transportation": None,
        "communication_subject": "offer_made", "communication_status": 3, "documents_received_confirmation": 0,
    }
    row.update(overrides)
    return row


def pdf_pages(pdf: bytes):
    """Text of each page of the generated PDF."""
    return [page.get_text() for page in fitz.open(stream=pdf, filetype="pdf")]


class BillOfSalePdf(unittest.TestCase):
    """ScrapGo's 4-page Bill of Sale filled from the lead; Dale's details and signature come from the template."""

    def test_fills_the_lead_data_into_the_template(self):
        att = build_seller_bill_of_sale(lead(), sale_date=date(2026, 12, 3))
        self.assertEqual(att["filename"], f"Seller Bill of Sale - REF ID {RID}.pdf")
        self.assertEqual(att["content_type"], "application/pdf")
        p1, p2, p3, p4 = pdf_pages(att["content"])
        self.assertIn("Bill of Sale (TX)", p1)
        self.assertIn("WITNESSETH: Nikhil Varma", p1)
        self.assertIn("$ 4,500", p1)
        self.assertIn("executed on this 12/3/2026.", p1)
        self.assertEqual(p1.count("12/3/2026"), 3)  # executed-on, seller date, buyer date
        for expected in ("1GDJ5C1G9KF000001", "2019", "$4,500", "12 Main St, Austin, TX", "Nikhil Varma", "555-0100"):
            self.assertIn(expected, p2)
        self.assertEqual(p2.count("None"), 2)  # no alternate contact / phone
        self.assertIn("Nikhil Varma", p3)
        self.assertEqual(p3.count("12/3/2026"), 2)
        self.assertIn("Direct Deposit Agreement", p4)
        # Fixed buyer details stay
        for page in (p1, p3):
            self.assertIn("Dale Turken", page)
            self.assertIn("Managing Member", page)
        self.assertIn("ScrapGo LLC", p1)

    def test_no_sample_values_or_placeholders_are_left(self):
        pages = pdf_pages(build_seller_bill_of_sale(lead())["content"])
        for page in pages:
            self.assertNotIn("{{", page)
            for marker in ("Akash1", "12/1/2026", "2012", "2,000"):
                self.assertNotIn(marker, page)

    def test_signature_and_logo_images_are_kept(self):
        from app.utils.bill_of_sale import TEMPLATE_PATH
        doc = fitz.open(stream=build_seller_bill_of_sale(lead())["content"], filetype="pdf")
        template = fitz.open(str(TEMPLATE_PATH))
        self.assertEqual(len(doc), 4)
        # Every image of the template (logo, bars, Dale's signature and initials) survives the fill.
        self.assertEqual([len(p.get_images()) for p in doc], [len(p.get_images()) for p in template])
        self.assertEqual(len(template[0].get_images()), 3)

    def test_missing_values_print_a_blank_line(self):
        v = bill_of_sale_values(lead(vin=None, year=None, offer_price=None, pick_up_address=None, state=None,
                                     first_name=None, last_name=None, seller_phone=None), sale_date=date(2026, 12, 3))
        for key in ("vin", "year", "pickup_address", "state", "name", "pickup_contact", "pickup_phone", "total_price"):
            self.assertEqual(v[key], BLANK, key)
        self.assertEqual(v["price"], f"$ {BLANK}")
        pages = pdf_pages(build_seller_bill_of_sale(lead(vin=None, offer_price=None))["content"])
        self.assertIn(BLANK, pages[1])
        self.assertNotIn("{{VIN}}", pages[1])

    def test_pickup_contact_defaults_to_the_seller(self):
        v = bill_of_sale_values(lead(pickup_contact=None, pickup_phone=None))
        self.assertEqual(v["pickup_contact"], "Nikhil Varma")
        self.assertEqual(v["pickup_phone"], "555-0100")
        v = bill_of_sale_values(lead(pickup_contact="Site Manager", pickup_phone="555-0200", alternative_contact="Bob", alternative_phone="555-0300"))
        self.assertEqual((v["pickup_contact"], v["pickup_phone"]), ("Site Manager", "555-0200"))
        self.assertEqual((v["alternate_contact"], v["alternate_phone"]), ("Bob", "555-0300"))

    def test_price_formats(self):
        self.assertEqual(bill_of_sale_values(lead(offer_price=4500.0))["total_price"], "4,500")
        self.assertEqual(bill_of_sale_values(lead(offer_price=4500.5))["total_price"], "4,500.50")
        self.assertEqual(bill_of_sale_values(lead(offer_price="abc"))["total_price"], BLANK)

    def test_long_values_and_odd_characters_do_not_break_the_pdf(self):
        row = lead(first_name="Jo (JJ)", last_name="O'Brien \\ Ñ 李", pick_up_address="1234 Very Long Industrial Parkway Suite 500, San Antonio, TX 78201")
        p1, p2, _, _ = pdf_pages(build_seller_bill_of_sale(row)["content"])
        self.assertIn("Jo (JJ) O'Brien \\ Ñ ?", p1)
        self.assertIn("San Antonio, TX 78201", p2)

    def test_exhibit_a_values_stay_inside_their_cells(self):
        huge = "Building 7 Gate 3 Loading Dock North, 99999 Extremely Long Industrial Logistics Parkway Southwest, Unit 1200, Some Very Long City Name, California 90001-1234"
        for address in ("4521 W Industrial Blvd, Hyderabad, Colorado 80014", huge):
            row = lead(pick_up_address=address, pickup_contact="Yard Manager Jonathan Appleseed Esquire III")
            page = fitz.open(stream=build_seller_bill_of_sale(row)["content"], filetype="pdf")[1]
            # Exhibit A value column runs x=185..342 (the Purchase Price column starts at 342).
            cell_spans = [s for b in page.get_text("dict")["blocks"] if b["type"] == 0 for l in b["lines"] for s in l["spans"]
                          if 180 <= s["bbox"][0] < 342 and 390 <= s["bbox"][1] <= 495]
            self.assertTrue(cell_spans)
            for s in cell_spans:
                self.assertLessEqual(s["bbox"][2], 342, s["text"])
            text = page.get_text()
            self.assertIn("Industrial", text)
            if address is huge:
                self.assertIn("...", text)

    def test_template_markers_are_still_present(self):
        # If the client supplies a new template, these are the values the code looks for.
        from app.utils.bill_of_sale import TEMPLATE_PATH
        text = "".join(page.get_text() for page in fitz.open(str(TEMPLATE_PATH)))
        for marker in MARKERS.values():
            self.assertIn(marker, text, marker)


class DocumentsEmailTemplate(unittest.TestCase):
    def test_asks_for_bill_of_sale_license_and_title_only(self):
        with open("app/utils/templates/request_documents_template.html", encoding="utf-8") as f:
            html = generate_personalized_emails(f.read(), {"FNAME": "Nikhil", "YEAR": "2019", "MAKE": "GMC", "MODEL": "C5500"})
        self.assertIn("Signed Bill of Sale", html)
        self.assertIn("Driver’s License", html)
        self.assertIn("truck title", html)
        self.assertNotIn("Direct Deposit", html)
        self.assertIn("Hi <strong>Nikhil</strong>", html)


class OfferAcceptedWebhook(unittest.TestCase):
    """POST /webhooks/quickbase Replace event: status Offer Made → Offer Accepted."""

    def setUp(self):
        self.app = FastAPI()
        self.app.include_router(wh.router, prefix="/webhooks")
        self.row = lead()
        self.conn = FakeConn(self.row)
        self.agent = AsyncMock(return_value={"message": "ok"})
        self.alert = AsyncMock()
        self.qb_status = AsyncMock()

        async def get_conn(*a, **k):
            return self.conn

        async def update_record(conn, table_name, where_key, record_id, values):
            self.row.update(values)

        for p in [
            patch.object(wh, "get_connection", get_conn),
            patch.object(wh, "update_record", update_record),
            patch.object(wh, "fetch_and_sync_record_photos", AsyncMock()),
            patch.object(wh, "webhook_call_agent", self.agent),
            patch.object(wh, "update_quickbase_status", self.qb_status),
            patch.object(cr, "send_alert_to_dale", self.alert),
        ]:
            p.start()
            self.addCleanup(p.stop)

    def replace(self, **values):
        with TestClient(self.app) as client:
            resp = client.post("/webhooks/quickbase", json={"event": "Replace", "record_id": RID, "values": values})
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_seller_gets_one_email_with_the_bill_of_sale(self):
        def agent_sees_subject(**kwargs):
            # The agent reads communication_subject/status from the DB: must be set before it runs.
            self.assertEqual(self.row["communication_subject"], "post_acceptance_documents")
            self.assertEqual(self.row["communication_status"], 1)
            return {"message": "ok"}
        self.agent.side_effect = agent_sees_subject

        self.replace(status="Offer Accepted")

        self.agent.assert_awaited_once()
        kwargs = self.agent.await_args.kwargs
        self.assertEqual(kwargs["record_id"], RID)
        self.assertTrue(kwargs["set_missing_truck_none"])
        [att] = kwargs["attachments"]
        self.assertEqual(att["filename"], f"Seller Bill of Sale - REF ID {RID}.pdf")
        self.assertIn("1GDJ5C1G9KF000001", pdf_pages(att["content"])[1])

        self.alert.assert_awaited_once()
        alert = self.alert.await_args.kwargs
        self.assertEqual(alert["alert_type"], "offer_accepted")
        self.assertIn("was sent to the seller", alert["message"])
        self.assertEqual([a["filename"] for a in alert["attachments"]], [att["filename"]])
        self.qb_status.assert_not_awaited()  # Quickbase status is left as 'Offer Accepted'

    def test_starts_the_document_followup_clock(self):
        self.replace(status="Offer Accepted")
        self.assertIsNotNone(self.row["documents_requested_at"])
        self.assertEqual(self.row["documents_followup_count"], 0)
        self.assertIsNone(self.row["documents_promised_at"])

    def test_no_clock_when_the_email_was_not_sent(self):
        self.row["seller_email"] = None
        self.replace(status="Offer Accepted")
        self.assertNotIn("documents_requested_at", self.row)

    def test_not_resent_when_an_accepted_lead_is_edited(self):
        self.row["status"] = "Offer Accepted"
        self.replace(status="Offer Accepted", seller_phone="555-0199")
        self.agent.assert_not_awaited()
        self.alert.assert_not_awaited()

    def test_no_seller_email_asks_the_team_to_send_it(self):
        self.row["seller_email"] = None
        self.replace(status="Offer Accepted")
        self.agent.assert_not_awaited()
        msg = self.alert.await_args.kwargs["message"]
        self.assertIn("NOT sent", msg)
        self.assertIn("no seller email", msg)
        self.assertIn("Seller Bill of Sale NEW", msg)

    def test_send_failure_asks_the_team_to_send_it(self):
        self.agent.side_effect = RuntimeError("SendGrid down")
        self.replace(status="Offer Accepted")
        msg = self.alert.await_args.kwargs["message"]
        self.assertIn("NOT sent", msg)
        self.assertIn("SendGrid down", msg)
        # The team still gets the generated file so they can forward it by hand.
        self.assertEqual(len(self.alert.await_args.kwargs["attachments"]), 1)


class SellerSendsDocuments(unittest.TestCase):
    """The seller replies to the Bill of Sale email with phone photos of the documents."""

    def test_every_attachment_is_forwarded_to_the_team_as_a_document(self):
        app = FastAPI()
        app.include_router(wh.router, prefix="/webhooks")
        row = lead(status="Offer Accepted", communication_subject="post_acceptance_documents", communication_status=3)
        conn = FakeConn(row)
        send = MagicMock()
        classifier = MagicMock()
        upload = AsyncMock()

        async def get_conn(*a, **k):
            return conn

        msg = EmailMessage()
        msg["Subject"] = f"Re: Truck Inquiry - REF ID:{RID}"
        msg["From"] = "seller@example.com"
        msg["To"] = "reply@parse.scrapgo.com"
        msg.set_content("Here are my documents")
        for name in ("IMG_1234.jpg", "IMG_1235.jpg", "signed bill of sale.jpg"):
            msg.add_attachment(jpeg_bytes(), maintype="image", subtype="jpeg", filename=name)

        patches = [
            patch.object(wh, "get_connection", get_conn),
            patch.object(cr, "fetch_latest_outbound_bodies", AsyncMock(return_value=[])),
            patch("app.quickbase.webhook_operations.get_record_photo_values", AsyncMock(return_value={})),
            patch.object(wh, "SmartImageClassifier", classifier),
            patch.object(wh, "upload_file_to_quickbase", upload),
            patch.object(wh, "store_conversation_message", AsyncMock()),
            patch.object(wh, "build_conversation", AsyncMock(return_value="conversation")),
            patch.object(wh, "analyse_conversation", AsyncMock(return_value=None)),
            patch.object(wh, "generate_email_reply", AsyncMock(return_value="stub reply")),
            patch.object(wh, "fetch_current_status", AsyncMock(return_value="Offer Accepted")),
            patch.object(wh, "fetch_record_by_id", AsyncMock(return_value=dict(row))),
            patch.object(wh, "update_quickbase_status", AsyncMock()),
            patch.object(wh, "extract_lead_info_from_email", AsyncMock(return_value={})),
            patch.object(wh, "send_outbound_reply", AsyncMock()),
            patch.object(wh, "webhook_call_agent", AsyncMock()),
            patch.object(wh, "SendGridService", MagicMock()),
            patch.object(wh, "send_sendgrid_email", send),
            patch("app.utils.document_followups.classify_document_image", AsyncMock(return_value=None)),
            patch("app.models.llm.extract_document_promise", AsyncMock(return_value=None)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        with TestClient(app) as client:
            resp = client.post("/webhooks/sendgrid/inbound", data={
                "email": msg.as_string(), "from": "seller@example.com",
                "to": "reply@parse.scrapgo.com", "subject": f"Re: Truck Inquiry - REF ID:{RID}",
            })
        self.assertEqual(resp.status_code, 200, resp.text)

        classifier.assert_not_called()  # not treated as truck photos
        upload.assert_not_awaited()     # nothing replaces a truck photo in Quickbase
        forwarded = [c.kwargs for c in send.call_args_list if c.kwargs.get("subject", "").startswith("Documents received")]
        self.assertEqual(len(forwarded), 1)
        self.assertEqual(sorted(a["filename"] for a in forwarded[0]["attachments"]),
                         ["IMG_1234.jpg", "IMG_1235.jpg", "signed bill of sale.jpg"])
        wh.update_quickbase_status.assert_not_awaited()  # status stays 'Offer Accepted'
        # The document follow-up clock restarted and the named file was recognised.
        self.assertIsNotNone(row["documents_last_reply_at"])
        self.assertEqual(row["doc_bill_of_sale_received"], 1)


if __name__ == "__main__":
    unittest.main()
