# Copyright (c) 2026, SWE Pioneers and contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.payment_gateways.doctype.onepay_settings.onepay_settings import (
	onepay_check_status,
	onepay_confirm_otp,
)


class TestOnePaySettings(FrappeTestCase):
	def test_validate_transaction_currency_only_lyd(self):
		settings = frappe.get_single("OnePay Settings")
		settings.validate_transaction_currency("LYD")
		self.assertRaises(frappe.ValidationError, settings.validate_transaction_currency, "USD")
		self.assertRaises(frappe.ValidationError, settings.validate_transaction_currency, "EUR")

	def test_init_confirm_and_poll_lifecycle(self):
		settings = frappe.get_single("OnePay Settings")
		settings.base_url = "https://sandbox.onepay.example"
		settings.api_key = "test-api-key"
		settings.redirect_to = "/lms/courses"
		settings.save(ignore_permissions=True)

		with patch(
			"payments.payment_gateways.doctype.onepay_settings.onepay_settings.make_post_request",
			return_value={
				"transactionId": "op-tx-123",
				"customerName": "Test Customer",
				"customerInstitutionName": "Jumhouria Bank",
				"amount": 1500,
			},
		):
			url = settings.get_payment_url(
				amount=1500,
				currency="LYD",
				reference_doctype="User",
				reference_docname="Administrator",
				customer_identifier="0910000000",
				customer_institution_id="000002",
				redirect_to="/lms/courses",
			)

		self.assertIn("/onepay-otp?", url)
		self.assertIn("transaction_id=op-tx-123", url)

		ir_name = frappe.db.get_value(
			"Integration Request", {"reference_doctype": "User", "reference_docname": "Administrator"}, "name"
		)
		self.assertTrue(ir_name)

		with patch(
			"payments.payment_gateways.doctype.onepay_settings.onepay_settings.make_post_request",
			return_value={"transactionId": "op-tx-123", "isError": False, "status": 0},
		):
			pending_res = onepay_confirm_otp("op-tx-123", ir_name, " 123 456 ")
		self.assertTrue(pending_res["pending"])

		with (
			patch(
				"payments.payment_gateways.doctype.onepay_settings.onepay_settings.make_get_request",
				return_value={"transactionId": "op-tx-123", "isError": False, "status": 1},
			),
			patch("frappe.model.document.Document.run_method") as mock_run,
		):
			done_res = onepay_check_status("op-tx-123", ir_name)

		self.assertEqual(done_res["status"], 1)
		self.assertEqual(done_res["redirect_to"], "/lms/courses")
		mock_run.assert_any_call("on_payment_authorized", "Completed")
