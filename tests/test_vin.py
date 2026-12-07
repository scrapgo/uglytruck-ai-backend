"""
VIN is an optional lead field. When the seller gives it (on the form or in a reply) it is stored in
Quickbase field 11 and shown in the offer emails; when it is blank the emails simply leave it out.
Run from the backend directory: venv/bin/python -m unittest tests.test_vin -v
"""
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app.models.llm as llm
from app.quickbase.webhook_operations import LEAD_INFO_FIELD_IDS
from app.utils.mailchimp_utils import generate_personalized_emails

TEMPLATES = Path(__file__).resolve().parents[1] / "app" / "utils" / "templates"


def render(name, **data):
    return generate_personalized_emails((TEMPLATES / name).read_text(encoding="utf-8"), data)


class VinExtractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_vin_in_reply_is_extracted(self):
        fake = {"analysis": {"first_name": "Mouli", "vin": "1HTMMAAL57H123456"}}
        with patch.object(llm, "call_llm", AsyncMock(return_value=fake)):
            info = await llm.extract_lead_info_from_email("My VIN is 1HTMMAAL57H123456", provider="openai")
        self.assertEqual(info["vin"], "1HTMMAAL57H123456")
        self.assertEqual(info["first_name"], "Mouli")

    async def test_missing_vin_is_blank_not_error(self):
        with patch.object(llm, "call_llm", AsyncMock(return_value={"analysis": {"make": "GMC"}})):
            info = await llm.extract_lead_info_from_email("It is a GMC", provider="openai")
        self.assertEqual(info["vin"], "")

    def test_prompt_asks_for_vin(self):
        prompt = llm.build_lead_info_extraction_prompt("hello")
        self.assertIn("VIN", prompt)
        self.assertIn('"vin": ""', prompt)


class VinQuickbaseTests(unittest.TestCase):
    def test_vin_maps_to_quickbase_field_11(self):
        self.assertEqual(LEAD_INFO_FIELD_IDS["vin"], 11)


class VinEmailTests(unittest.TestCase):
    def test_offer_made_shows_vin_when_present(self):
        html = render("offer_made_template.html", first_name="Mouli", year=2025, make="International",
                      model="Lonestar", vin="1HTMMAAL57H123456", offer_price="4,500")
        self.assertIn("VIN: 1HTMMAAL57H123456", html)

    def test_offer_made_hides_vin_when_blank(self):
        for blank in (None, ""):
            html = render("offer_made_template.html", first_name="Mouli", year=2025, make="International",
                          model="Lonestar", vin=blank, offer_price="4,500")
            self.assertNotIn("VIN", html)
            self.assertNotIn("None", html)
            self.assertIn("2025 International Lonestar", html)

    def test_missing_info_email_asks_for_vin_only_when_blank(self):
        asked = render("missing_lead_info_template.html", seller_name="Mouli",
                       MISSING_LEAD_FIELDS_TEXT="Truck Year", vin="")
        self.assertIn("VIN", asked)
        self.assertIn("optional", asked)
        not_asked = render("missing_lead_info_template.html", seller_name="Mouli",
                           MISSING_LEAD_FIELDS_TEXT="Truck Year", vin="1HTMMAAL57H123456")
        self.assertNotIn("VIN", not_asked)


if __name__ == "__main__":
    unittest.main()
