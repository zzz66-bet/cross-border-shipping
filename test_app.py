import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from app import app

client = TestClient(app)
payload = {
    "sender_name": "Demo Sender", "sender_phone": "+12025550123",
    "sender_province": "广东省", "sender_city": "示例市",
    "sender_district": "示例区", "sender_address": "Example Address",
    "receiver_name": "Demo Receiver", "receiver_phone": "+12025550124",
    "receiver_country": "中国香港", "country_code": "HK",
    "receiver_address": "Example Address", "item_name": "Documents",
    "item_weight": 1, "declared_value": 5, "declared_value_code": "CNY",
    "shipping_reason": "Demo shipment", "cost_type": "department",
}

class ShippingTest(unittest.TestCase):
    @patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network call"))
    def test_submission_paths(self, mocked_request):
        for code, expected in (("demo-normal", "submitted"), ("demo-insufficient", "rejected"),
                               ("demo-missing", "rejected")):
            with self.subTest(code=code):
                response = client.post("/api/cross-border", json={**payload, "dept_code": code})
                self.assertEqual(response.status_code, 200, response.json())
                result = response.json()
                self.assertEqual(result["status"], expected)
                self.assertIs(result["mock"], True)
                if expected == "submitted":
                    self.assertTrue(result["waybill"])
        mocked_request.assert_not_called()

    def test_missing_currency_and_invalid_phone(self):
        body = {**payload, "dept_code": "demo-normal"}
        body.pop("declared_value_code")
        body["sender_phone"] = "invalid"
        response = client.post("/api/cross-border", json=body)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"][0]["loc"], ["body", "declared_value_code"])
        body["declared_value_code"] = "CNY"
        invalid = client.post("/api/cross-border", json=body)
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["detail"][0]["loc"], ["body", "sender_phone"])
        self.assertNotIn('"invalid"', invalid.text)

    def test_quote(self):
        response = client.post("/api/cross-border/quotes", json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["mock"])
        self.assertTrue(response.json()["items"])

if __name__ == "__main__":
    unittest.main()
