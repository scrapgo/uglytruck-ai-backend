"""
Offer Accepted flow: the seller accepts → the system builds the Seller Bill of Sale from the lead's
Quickbase data → Diane emails the seller ONE email with it attached, asking for the driver's license
and title → the team is alerted with the same file. The seller's reply is forwarded to the team for
manual review. Quickbase status is not changed. Postgres, Quickbase and SendGrid are stubbed.
Run from the backend directory: venv/bin/python -m unittest tests.test_offer_accepted -v
"""
import re
import unittest
from datetime import date
from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.routers.webhooks as wh
import app.communication.conversation_repository as cr
from app.utils.bill_of_sale import BLANK, bill_of_sale_lines, build_seller_bill_of_sale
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


def pdf_text(pdf: bytes) -> str:
    """Text drawn by the PDF's Tj operators (the stream is uncompressed)."""
    stream = pdf.split(b"stream\n", 1)[1].split(b"\nendstream", 1)[0].decode("latin-1")
    return "\n".join(m.replace("\\(", "(").replace("\\)", ")").replace("\\\\", "\\")
                     for m in re.findall(r"\(((?:[^()\\]|\\.)*)\) Tj", stream))


class BillOfSalePdf(unittest.TestCase):
    def test_contains_the_lead_data(self):
        att = build_seller_bill_of_sale(lead(), buyer_name="UglyTruck.ai", sale_date=date(2026, 12, 2))
        self.assertEqual(att["filename"], f"Seller Bill of Sale - REF ID {RID}.pdf")
        self.assertEqual(att["content_type"], "application/pdf")
        text = pdf_text(att["content"])
        for expected in ("BILL OF SALE", "Nikhil Varma", "12 Main St, Austin, TX", "2019", "GMC", "C5500",
                         "1GDJ5C1G9KF000001", "182,000", "$4,500.00", "UglyTruck.ai", "December 02, 2026", "AS IS"):
            self.assertIn(expected, text)

    def test_is_a_well_formed_pdf(self):
        pdf = build_seller_bill_of_sale(lead())["content"]
        self.assertTrue(pdf.startswith(b"%PDF-1.4"))
        self.assertTrue(pdf.rstrip().endswith(b"%%EOF"))
        xref_at = int(pdf.rsplit(b"startxref\n", 1)[1].split(b"\n")[0])
        self.assertTrue(pdf[xref_at:].startswith(b"xref"))
        offsets = [int(l.split()[0]) for l in pdf[xref_at:].split(b"trailer")[0].splitlines()[3:]]
        for n, off in enumerate(offsets, start=1):
            self.assertTrue(pdf[off:].startswith(f"{n} 0 obj".encode()), n)
        length = int(re.search(rb"/Length (\d+)", pdf).group(1))
        stream = pdf.split(b"stream\n", 1)[1].split(b"\nendstream", 1)[0]
        self.assertEqual(length, len(stream))

    def test_missing_values_print_a_blank_line(self):
        text = "\n".join(t for _, t in bill_of_sale_lines(lead(vin=None, mileage=None, offer_price=None, pick_up_address=None,
                                                              location_city=None, state=None)))
        self.assertIn(f"VIN: {BLANK}", text)
        self.assertIn(f"Odometer (miles): {BLANK}", text)
        self.assertIn(f"Amount: {BLANK}", text)
        self.assertIn(f"Address: {BLANK}", text)

    def test_address_falls_back_to_city_and_state(self):
        text = "\n".join(t for _, t in bill_of_sale_lines(lead(pick_up_address=None)))
        self.assertIn("Address: Austin, TX", text)

    def test_odd_characters_do_not_break_the_pdf(self):
        pdf = build_seller_bill_of_sale(lead(first_name="Jo (JJ)", last_name="O'Brien \\ Ñ 李"))["content"]
        self.assertIn("Jo (JJ) O'Brien \\ Ñ ?", pdf_text(pdf))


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
        self.assertIn("1GDJ5C1G9KF000001", pdf_text(att["content"]))

        self.alert.assert_awaited_once()
        alert = self.alert.await_args.kwargs
        self.assertEqual(alert["alert_type"], "offer_accepted")
        self.assertIn("was sent to the seller", alert["message"])
        self.assertEqual([a["filename"] for a in alert["attachments"]], [att["filename"]])
        self.qb_status.assert_not_awaited()  # Quickbase status is left as 'Offer Accepted'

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


if __name__ == "__main__":
    unittest.main()
