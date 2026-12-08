"""
Document follow-ups after 'Offer Accepted': 48 h after the Bill of Sale email with no documents the
seller gets reminder 1, 48 h later reminder 2, 48 h later Dale and Kaitlin get a manual follow-up
request. Partial replies and promised dates restart the clock. Postgres, SendGrid and OpenAI are
stubbed. Run from the backend directory: venv/bin/python -m unittest tests.test_document_followups -v
"""
import asyncio
import unittest
from datetime import datetime, timedelta
from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock, patch

import pymupdf as fitz
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.models.llm as llm
import app.routers.webhooks as wh
import app.communication.conversation_repository as cr
import app.utils.document_followups as df
from app.utils.document_followups import (
    DOCUMENT_EMAIL_SUBJECTS, FOLLOWUP_COLUMNS, REQUIRED_DOCUMENTS, followup_action, missing_documents,
    record_seller_documents_reply, run_document_followups, team_followup_html, documents_from_filename,
)
from app.utils.mailchimp_utils import generate_personalized_emails
from tests.test_inbound_reply import FakeConn, jpeg_bytes
from tests.test_offer_accepted import lead as base_lead, pdf_pages, RID

T0 = datetime(2026, 12, 1, 10, 0)  # Bill of Sale email sent
H = timedelta(hours=1)


def lead(**overrides):
    row = base_lead(status="Offer Accepted", communication_subject="post_acceptance_documents", communication_status=3)
    row.update({col: None for col in FOLLOWUP_COLUMNS})
    row.update(documents_requested_at=T0, documents_followup_count=0,
               doc_bill_of_sale_received=0, doc_drivers_license_received=0, doc_title_received=0)
    row.update(overrides)
    return row


class FollowupConn(FakeConn):
    """FakeConn whose fetch() returns the lead, as run_document_followups' SELECT does."""
    async def fetch(self, *a, **k):
        return [dict(self.row)]


class Timing(unittest.TestCase):
    """followup_action(): what is due for a lead at a given moment."""

    def test_nothing_before_48_hours(self):
        self.assertIsNone(followup_action(lead(), T0 + 47 * H))

    def test_reminders_then_team_every_48_hours(self):
        self.assertEqual(followup_action(lead(), T0 + 48 * H), "reminder_1")
        row = lead(documents_followup_count=1, documents_last_followup_at=T0 + 48 * H)
        self.assertIsNone(followup_action(row, T0 + 95 * H))
        self.assertEqual(followup_action(row, T0 + 96 * H), "reminder_2")
        row = lead(documents_followup_count=2, documents_last_followup_at=T0 + 96 * H)
        self.assertIsNone(followup_action(row, T0 + 143 * H))
        self.assertEqual(followup_action(row, T0 + 144 * H), "team")
        row = lead(documents_followup_count=3, documents_last_followup_at=T0 + 144 * H)
        self.assertIsNone(followup_action(row, T0 + 1000 * H))  # team already asked: nothing more, ever

    def test_stops_when_all_three_documents_are_in(self):
        row = lead(doc_bill_of_sale_received=1, doc_drivers_license_received=1, doc_title_received=1)
        self.assertIsNone(followup_action(row, T0 + 500 * H))
        self.assertEqual(missing_documents(row), [])

    def test_partial_documents_restart_the_clock_but_keep_counting(self):
        # Reminder 1 went out at +48 h; the seller sent only the title at +60 h.
        row = lead(documents_followup_count=1, documents_last_followup_at=T0 + 48 * H,
                   documents_last_reply_at=T0 + 60 * H, doc_title_received=1)
        self.assertIsNone(followup_action(row, T0 + 107 * H))
        self.assertEqual(followup_action(row, T0 + 108 * H), "reminder_2")
        self.assertEqual(missing_documents(row), ["Signed Bill of Sale", "Copy of a valid Driver's License"])

    def test_any_seller_reply_restarts_the_clock(self):
        row = lead(documents_last_reply_at=T0 + 40 * H)
        self.assertIsNone(followup_action(row, T0 + 80 * H))
        self.assertEqual(followup_action(row, T0 + 88 * H), "reminder_1")

    def test_promised_date_pauses_until_48_hours_after_it(self):
        promised = datetime(2026, 12, 14)  # "next week"
        row = lead(documents_last_reply_at=T0 + 10 * H, documents_promised_at=promised)
        self.assertIsNone(followup_action(row, T0 + 300 * H))              # before the promised date
        self.assertIsNone(followup_action(row, promised + 47 * H))         # grace period after it
        self.assertEqual(followup_action(row, promised + 48 * H), "reminder_1")

    def test_only_offer_accepted_leads_with_a_request_date(self):
        self.assertIsNone(followup_action(lead(status="Offer Declined"), T0 + 500 * H))
        self.assertIsNone(followup_action(lead(status="Complete"), T0 + 500 * H))
        # Accepted before this feature shipped: no documents_requested_at → never touched.
        self.assertIsNone(followup_action(lead(documents_requested_at=None), T0 + 500 * H))

    def test_each_step_has_its_own_delay(self):
        with patch.dict(df.STEP_DELAYS, {0: timedelta(minutes=3), 1: timedelta(minutes=3), 2: timedelta(minutes=4)}):
            m = timedelta(minutes=1)
            self.assertIsNone(followup_action(lead(), T0 + 2 * m))
            self.assertEqual(followup_action(lead(), T0 + 3 * m), "reminder_1")
            row = lead(documents_followup_count=1, documents_last_followup_at=T0 + 3 * m)
            self.assertEqual(followup_action(row, T0 + 6 * m), "reminder_2")
            row = lead(documents_followup_count=2, documents_last_followup_at=T0 + 6 * m)
            self.assertIsNone(followup_action(row, T0 + 9 * m))
            self.assertEqual(followup_action(row, T0 + 10 * m), "team")

    def test_string_timestamps_from_json_work_too(self):
        row = lead(documents_requested_at="2026-12-01T10:00:00", documents_followup_count="0")
        self.assertEqual(followup_action(row, T0 + 48 * H), "reminder_1")


class DocumentDetection(unittest.TestCase):
    def test_filenames(self):
        self.assertEqual(documents_from_filename("Signed Bill of Sale.pdf"), "bill_of_sale")
        self.assertEqual(documents_from_filename("BOS_signed.jpg"), "bill_of_sale")
        self.assertEqual(documents_from_filename("my DL.jpg"), "drivers_license")
        self.assertEqual(documents_from_filename("drivers-license-front.png"), "drivers_license")
        self.assertEqual(documents_from_filename("Title copy.pdf"), "title")
        self.assertIsNone(documents_from_filename("IMG_1234.jpg"))
        self.assertIsNone(documents_from_filename("handle.jpg"))  # 'dl' must be a whole word

    def test_unnamed_files_go_to_the_vision_model(self):
        vision = AsyncMock(side_effect=lambda att: {"IMG_1.jpg": "drivers_license", "IMG_2.jpg": None}[att["filename"]])
        with patch.object(df, "classify_document_image", vision):
            found = asyncio.run(df.detect_documents([
                {"filename": "IMG_1.jpg", "content": jpeg_bytes(), "content_type": "image/jpeg"},
                {"filename": "IMG_2.jpg", "content": jpeg_bytes(), "content_type": "image/jpeg"},
                {"filename": "title.pdf", "content": b"%PDF", "content_type": "application/pdf"},
            ]))
        self.assertEqual(found, {"drivers_license", "title"})
        self.assertEqual(vision.await_count, 2)  # the named file skipped the model

    def test_vision_errors_are_ignored(self):
        with patch.object(df, "classify_document_image", AsyncMock(side_effect=RuntimeError("OpenAI down"))):
            found = asyncio.run(df.detect_documents([{"filename": "IMG_1.jpg", "content": jpeg_bytes(), "content_type": "image/jpeg"}]))
        self.assertEqual(found, set())

    def test_pdf_first_page_is_rendered_for_the_model(self):
        from app.utils.bill_of_sale import build_seller_bill_of_sale
        pdf = build_seller_bill_of_sale(lead())["content"]
        mime, b64 = df._image_payload({"filename": "scan.pdf", "content": pdf, "content_type": "application/pdf"})
        self.assertEqual(mime, "image/png")
        self.assertTrue(len(b64) > 1000)
        self.assertIsNone(df._image_payload({"filename": "notes.txt", "content": b"hi", "content_type": "text/plain"}))


class SellerReplyTracking(unittest.TestCase):
    """record_seller_documents_reply(): flags, clock, promised date, docs_received."""

    def run_reply(self, row, attachments, body, promise=None):
        conn = FakeConn(row)
        with patch.object(df, "classify_document_image", AsyncMock(return_value=None)), \
             patch.object(llm, "extract_document_promise", AsyncMock(return_value=promise)) as extract:
            result = asyncio.run(record_seller_documents_reply(conn, RID, attachments, body, now=T0 + 10 * H))
        return result, extract

    def test_partial_documents_are_flagged_and_clock_restarts(self):
        row = lead()
        result, _ = self.run_reply(row, [{"filename": "title.pdf", "content": b"x", "content_type": "application/pdf"}], "Here is the title")
        self.assertEqual(row["doc_title_received"], 1)
        self.assertEqual(row["doc_bill_of_sale_received"], 0)
        self.assertEqual(row["documents_last_reply_at"], T0 + 10 * H)
        self.assertEqual(result["missing"], ["Signed Bill of Sale", "Copy of a valid Driver's License"])
        self.assertNotEqual(row.get("docs_received"), 1)

    def test_promised_date_is_saved(self):
        row = lead()
        result, extract = self.run_reply(row, [], "I will send everything next week", promise="2026-12-07")
        self.assertEqual(row["documents_promised_at"], datetime(2026, 12, 7))
        self.assertEqual(result["promised_at"], datetime(2026, 12, 7))
        self.assertEqual(extract.await_args.kwargs["today"], (T0 + 10 * H).date())

    def test_a_new_reply_clears_an_old_promise(self):
        row = lead(documents_promised_at=datetime(2026, 12, 7))
        self.run_reply(row, [{"filename": "dl.jpg", "content": jpeg_bytes(), "content_type": "image/jpeg"}], "here you go")
        self.assertIsNone(row["documents_promised_at"])
        self.assertEqual(row["doc_drivers_license_received"], 1)

    def test_all_three_documents_finish_the_flow(self):
        row = lead(doc_title_received=1)
        atts = [{"filename": "signed BOS.pdf", "content": b"x", "content_type": "application/pdf"},
                {"filename": "license.jpg", "content": jpeg_bytes(), "content_type": "image/jpeg"}]
        result, extract = self.run_reply(row, atts, "all done")
        self.assertEqual(result["missing"], [])
        self.assertEqual(row["docs_received"], 1)
        extract.assert_not_awaited()  # nothing missing: no need to look for a date
        self.assertIsNone(followup_action(row, T0 + 999 * H))


class ReminderEmails(unittest.TestCase):
    """run_document_followups(): the emails that go out and the bookkeeping around them."""

    def setUp(self):
        self.agent = AsyncMock(return_value={"message": "ok"})
        self.alert = AsyncMock()
        for p in [patch("app.routers.agent.webhook_call_agent", self.agent),
                  patch.object(cr, "send_alert_to_dale", self.alert)]:
            p.start()
            self.addCleanup(p.stop)

    def run_pass(self, row, now):
        conn = FollowupConn(row)
        return asyncio.run(run_document_followups(conn, now))

    def test_nothing_due_sends_nothing(self):
        self.assertEqual(self.run_pass(lead(), T0 + 47 * H), [])
        self.agent.assert_not_awaited()
        self.alert.assert_not_awaited()

    def test_reminder_1_goes_through_the_agent_with_the_bill_of_sale(self):
        row = lead(doc_title_received=1)

        def agent_sees_db(**kwargs):
            self.assertEqual(row["communication_subject"], "document_reminder_1")
            self.assertEqual(row["communication_status"], 1)
            return {"message": "ok"}
        self.agent.side_effect = agent_sees_db

        results = self.run_pass(row, T0 + 48 * H)
        self.assertEqual(results, [{"record_id": RID, "action": "reminder_1", "sent": True}])
        kwargs = self.agent.await_args.kwargs
        self.assertEqual(kwargs["record_id"], RID)
        self.assertEqual(kwargs["extra_template_fields"],
                         {"MISSING_DOCUMENTS": ["Signed Bill of Sale", "Copy of a valid Driver's License"], "REMINDER_NUMBER": 1})
        [att] = kwargs["attachments"]
        self.assertEqual(att["filename"], f"Seller Bill of Sale - REF ID {RID}.pdf")
        self.assertIn("1GDJ5C1G9KF000001", pdf_pages(att["content"])[1])
        self.assertEqual(row["documents_followup_count"], 1)
        self.assertEqual(row["documents_last_followup_at"], T0 + 48 * H)
        self.alert.assert_not_awaited()
        self.assertIn("document_reminder_1", DOCUMENT_EMAIL_SUBJECTS)  # the agent's Offer Accepted gate lets it through

    def test_reminder_2_then_team_email(self):
        row = lead(documents_followup_count=1, documents_last_followup_at=T0 + 48 * H)
        self.run_pass(row, T0 + 96 * H)
        self.assertEqual(self.agent.await_args.kwargs["extra_template_fields"]["REMINDER_NUMBER"], 2)
        self.assertEqual(row["documents_followup_count"], 2)

        self.run_pass(row, T0 + 144 * H)
        self.assertEqual(self.agent.await_count, 1)  # no third seller email
        self.alert.assert_awaited_once()
        alert = self.alert.await_args.kwargs
        self.assertEqual(alert["record_id"], RID)
        self.assertEqual(alert["alert_type"], "documents_overdue")
        self.assertEqual(alert["subject"], f"Manual Follow-up Needed: Seller Documents - REF ID: {RID}")
        for expected in ("Nikhil Varma", "seller@example.com", "555-0100", "2019 GMC C5500", "1GDJ5C1G9KF000001",
                         "$4,500", "Dec 01, 2026", "Signed Bill of Sale", "Copy of the truck title", "Quickbase"):
            self.assertIn(expected, alert["message"], expected)
        self.assertEqual(row["documents_followup_count"], 3)
        self.assertEqual(alert["extra_to"], df.team_followup_extra_recipients())
        self.assertEqual(self.run_pass(row, T0 + 999 * H), [])  # done


    def test_failed_send_is_retried_next_pass(self):
        self.agent.side_effect = RuntimeError("SendGrid down")
        row = lead()
        self.assertEqual(self.run_pass(row, T0 + 48 * H), [{"record_id": RID, "action": "reminder_1", "sent": False}])
        self.assertEqual(row["documents_followup_count"], 0)
        self.assertIsNone(row["documents_last_followup_at"])
        self.agent.side_effect = None
        self.assertEqual(self.run_pass(row, T0 + 49 * H)[0]["sent"], True)

    def test_team_email_escapes_seller_text(self):
        html = team_followup_html(lead(first_name="<b>Bob</b>", documents_followup_count=2), T0 + 144 * H)
        self.assertIn("&lt;b&gt;Bob&lt;/b&gt;", html)
        self.assertNotIn("<b>Bob</b>", html)


class TeamEmailRecipients(unittest.TestCase):
    def test_team_email_recipients(self):
        """send_alert_to_dale: Dale + Kaitlin always; extra_to entries are added once, never duplicated."""
        send = MagicMock()
        with patch.object(cr, "SendGridService", MagicMock()), patch.object(cr, "send_sendgrid_email", send):
            asyncio.run(cr.send_alert_to_dale(RID, "documents_overdue", "<html></html>", subject="x",
                                              extra_to=["extra@example.com", "kaitlin@scrapgo.com"]))
            asyncio.run(cr.send_alert_to_dale(RID, "offer_rejected", "declined"))
        first, second = [c.kwargs["to_email"] for c in send.call_args_list]
        self.assertEqual(first, ["dale@scrapgo.com", "kaitlin@scrapgo.com", "extra@example.com"])
        self.assertEqual(second, ["dale@scrapgo.com", "kaitlin@scrapgo.com"])  # other alerts unchanged

    def test_production_team_email_goes_to_dale_and_kaitlin_only(self):
        """user_config.yaml ships with no extra recipients, so the day-6 email reaches only the team."""
        self.assertEqual(df.team_followup_extra_recipients(), [])

    def test_production_timings(self):
        """48 h per step, scheduler once an hour."""
        self.assertEqual(df.STEP_DELAYS, {0: 48 * H, 1: 48 * H, 2: 48 * H})
        self.assertEqual(df.DEFAULT_SCHEDULER_SECONDS, 3600)


class ReminderTemplate(unittest.TestCase):
    def render(self, number, missing):
        with open("app/utils/templates/document_reminder_template.html", encoding="utf-8") as f:
            template = f.read()
        return generate_personalized_emails(template, {
            "FNAME": "Nikhil", "YEAR": "2019", "MAKE": "GMC", "MODEL": "C5500", "TRANSPORTATION": None,
            "MISSING_DOCUMENTS": missing, "REMINDER_NUMBER": number,
        })

    def test_lists_only_the_missing_documents(self):
        html = self.render(1, ["Copy of a valid Driver's License"])
        self.assertIn("Reminder: Documents Needed", html)
        self.assertNotIn("Final Reminder", html)
        self.assertIn("Hi <strong>Nikhil</strong>", html)
        self.assertIn("2019 GMC C5500", html)
        self.assertIn("<li>Copy of a valid Driver's License</li>", html)
        self.assertNotIn("<li>Signed Bill of Sale</li>", html)
        self.assertIn("Bill of Sale</strong> is attached again", html)
        self.assertIn("let us know when you expect to send them", html)
        self.assertNotIn("*|", html)
        self.assertNotIn("{{", html)

    def test_second_reminder_is_the_final_one(self):
        html = self.render(2, list(REQUIRED_DOCUMENTS.values()))
        self.assertIn("Final Reminder: Documents Needed", html)
        self.assertIn("final reminder", html)
        for label in REQUIRED_DOCUMENTS.values():
            self.assertIn(f"<li>{label}</li>", html)

    def test_both_config_keys_point_at_the_template(self):
        import yaml
        with open("app/utils/user_config.yaml") as f:
            templates = yaml.safe_load(f)["templates"]
        self.assertEqual(templates["document_reminder_1"], templates["document_reminder_2"])
        self.assertTrue(templates["document_reminder_1"].endswith("document_reminder_template.html"))


class PromisedDate(unittest.TestCase):
    def extract(self, answer, body="I'll send next week"):
        with patch.object(llm, "call_llm", AsyncMock(return_value={"provider": "openai", "analysis": answer})):
            return asyncio.run(llm.extract_document_promise(body, today=T0.date()))

    def test_date_from_the_llm(self):
        self.assertEqual(self.extract({"promised_date": "2026-12-07"}), "2026-12-07")

    def test_null_past_or_junk_dates_are_ignored(self):
        self.assertIsNone(self.extract({"promised_date": None}))
        self.assertIsNone(self.extract({"promised_date": "null"}))
        self.assertIsNone(self.extract({"promised_date": "2026-11-20"}))  # "I sent it last week" is not a promise
        self.assertIsNone(self.extract({"promised_date": "next week"}))
        self.assertIsNone(self.extract({"promised_date": "2026-12-07"}, body="   "))

    def test_prompt_tells_the_model_the_date(self):
        prompt = llm.build_document_promise_prompt("next week", T0.date())
        self.assertIn("Tuesday, 2026-12-01", prompt)
        self.assertIn("YYYY-MM-DD", prompt)


class InboundReplyThroughTheWebhook(unittest.TestCase):
    """POST /webhooks/sendgrid/inbound while 'Offer Accepted': the flags and clock are updated."""

    def test_title_photo_and_promise_are_recorded(self):
        app = FastAPI()
        app.include_router(wh.router, prefix="/webhooks")
        row = lead()
        conn = FakeConn(row)

        async def get_conn(*a, **k):
            return conn

        msg = EmailMessage()
        msg["Subject"] = f"Re: Truck Inquiry - REF ID:{RID}"
        msg["From"] = "seller@example.com"
        msg["To"] = "reply@parse.scrapgo.com"
        msg.set_content("Title attached, I will send the rest on Friday")
        msg.add_attachment(jpeg_bytes(), maintype="image", subtype="jpeg", filename="IMG_7001.jpg")

        patches = [
            patch.object(wh, "get_connection", get_conn),
            patch.object(cr, "fetch_latest_outbound_bodies", AsyncMock(return_value=[])),
            patch("app.quickbase.webhook_operations.get_record_photo_values", AsyncMock(return_value={})),
            patch.object(wh, "SmartImageClassifier", MagicMock()),
            patch.object(wh, "upload_file_to_quickbase", AsyncMock()),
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
            patch.object(wh, "send_sendgrid_email", MagicMock()),
            patch.object(df, "classify_document_image", AsyncMock(return_value="title")),
            patch.object(llm, "extract_document_promise", AsyncMock(return_value="2026-12-04")),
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

        self.assertEqual(row["doc_title_received"], 1)
        self.assertEqual(row["doc_drivers_license_received"], 0)
        self.assertIsNotNone(row["documents_last_reply_at"])
        self.assertEqual(row["documents_promised_at"], datetime(2026, 12, 4))
        self.assertNotEqual(row.get("docs_received"), 1)
        body = llm.extract_document_promise.await_args.args[0]
        self.assertIn("send the rest on Friday", body)
        wh.update_quickbase_status.assert_not_awaited()
        wh.webhook_call_agent.assert_not_awaited()  # replies never trigger an email of their own here

    def test_run_endpoint_reports_what_was_sent(self):
        app = FastAPI()
        app.include_router(wh.router, prefix="/webhooks")
        with patch.object(wh, "run_document_followups", AsyncMock(return_value=[{"record_id": RID, "action": "reminder_1", "sent": True}])):
            with TestClient(app) as client:
                resp = client.post("/webhooks/document-followups/run")
        self.assertEqual(resp.json(), {"status": "ok", "sent": [{"record_id": RID, "action": "reminder_1", "sent": True}]})


if __name__ == "__main__":
    unittest.main()
