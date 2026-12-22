# Copyright (c) 2026, SWE Pioneers and contributors
# For license information, please see license.txt

import re
import uuid
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.integrations.utils import create_request_log, make_get_request, make_post_request
from frappe.model.document import Document
from frappe.utils import flt, get_url

from payments.utils import create_payment_gateway

ONEPAY_VENDOR_PREFIX = "/smartpay/api/online/vendor/onepay"

STATUS_PENDING = 0
STATUS_COMPLETED = 1
STATUS_FAILED = 2
STATUS_REFUNDED = 3
STATUS_CANCELLED = 5


class OnePaySettings(Document):
	supported_currencies = ("LYD",)

	def on_update(self):
		create_payment_gateway("OnePay")

	def validate_transaction_currency(self, currency):
		if currency not in self.supported_currencies:
			frappe.throw(
				_(
					"Please select another payment method. OnePay only supports transactions in Libyan Dinar (LYD)."
				)
			)

	def _endpoint(self, path: str) -> str:
		base = (self.base_url or "").strip().rstrip("/")
		if not base:
			frappe.throw(_("OnePay Base URL is not configured."))
		return f"{base}{ONEPAY_VENDOR_PREFIX}{path}"

	def _headers(self, request_id: str | None = None) -> dict:
		api_key = self.get_password("api_key", raise_exception=False) or ""
		if not api_key:
			frappe.throw(_("OnePay API Key is not configured."))
		headers = {
			"X-Api-Key": api_key,
			"Content-Type": "application/json",
			"Accept": "application/json",
		}
		if request_id:
			headers["X-Request-Id"] = request_id
		return headers

	def get_institutions(self) -> list[dict]:
		"""Fetch supported OnePay customer institutions from SmartPay."""
		response = make_get_request(
			url=self._endpoint("/get-institutions"),
			headers=self._headers(),
		)
		return response if isinstance(response, list) else []

	def get_payment_url(self, **kwargs):
		amount = flt(kwargs.get("amount"))
		currency = (kwargs.get("currency") or "LYD").upper()
		reference_doctype = kwargs.get("reference_doctype")
		reference_docname = kwargs.get("reference_docname")

		if amount <= 0 or not reference_doctype or not reference_docname:
			frappe.throw(_("Missing amount or reference document for OnePay payment."))

		self.validate_transaction_currency(currency)

		customer_identifier = str(
			kwargs.get("customer_identifier") or kwargs.get("mobile_no") or ""
		).strip()
		customer_institution_id = str(kwargs.get("customer_institution_id") or "").strip()
		if not customer_identifier or not customer_institution_id:
			frappe.throw(_("Customer phone/identifier and bank institution are required for OnePay payments."))

		integration_request = create_request_log(kwargs, service_name="OnePay")
		try:
			response = make_post_request(
				url=self._endpoint("/init-transfer"),
				json={
					"CustomerIdentifier": customer_identifier,
					"CustomerInstitutionId": customer_institution_id,
					"Amount": amount,
				},
				headers=self._headers(request_id=str(uuid.uuid4())),
			)
			transaction_id = (response or {}).get("transactionId")
			if not transaction_id:
				frappe.throw(_("OnePay did not return a transactionId."))

			req_data = frappe.parse_json(integration_request.data) or {}
			req_data.update(
				{
					"onepay_transaction_id": transaction_id,
					"customer_institution_name": (response or {}).get("customerInstitutionName"),
					"customer_name": (response or {}).get("customerName"),
					"reference_doctype": reference_doctype,
					"reference_docname": reference_docname,
					"redirect_to": kwargs.get("redirect_to") or self.redirect_to,
				}
			)
			integration_request.data = frappe.as_json(req_data)
			integration_request.reference_doctype = reference_doctype
			integration_request.reference_docname = reference_docname
			integration_request.save(ignore_permissions=True)

			return get_url(
				"/onepay-otp?"
				+ urlencode(
					{
						"transaction_id": transaction_id,
						"integration_request": integration_request.name,
						"reference_doctype": reference_doctype,
						"reference_docname": reference_docname,
						"amount": amount,
						"currency": currency,
					}
				)
			)
		except Exception:
			integration_request.db_set("status", "Failed", update_modified=False)
			frappe.log_error(frappe.get_traceback(), "OnePay Payment URL Error")
			raise


def _finalize_completed_request(integration_request, req_data: dict, extra: dict | None = None) -> dict:
	if integration_request.status != "Completed":
		if extra:
			req_data.update(extra)
			integration_request.db_set("data", frappe.as_json(req_data), update_modified=False)
		integration_request.db_set("status", "Completed", update_modified=False)
		ref_dt = req_data.get("reference_doctype") or integration_request.reference_doctype
		ref_dn = req_data.get("reference_docname") or integration_request.reference_docname
		if ref_dt and ref_dn:
			frappe.get_doc(ref_dt, ref_dn).run_method("on_payment_authorized", "Completed")

	return {
		"status": STATUS_COMPLETED,
		"redirect_to": req_data.get("redirect_to") or get_url("/payment-success"),
	}


@frappe.whitelist(allow_guest=True)
def onepay_confirm_otp(transaction_id: str, integration_request: str, otp: str) -> dict:
	"""Confirm an initiated OnePay transfer with the customer OTP."""
	clean_otp = re.sub(r"\D+", "", str(otp or "").strip())
	if not clean_otp:
		frappe.throw(_("Please enter a valid numeric OTP."))

	ir = frappe.get_doc("Integration Request", integration_request)
	req_data = frappe.parse_json(ir.data) or {}
	if ir.status == "Completed":
		return _finalize_completed_request(ir, req_data)

	settings = frappe.get_single("OnePay Settings")
	response = make_post_request(
		url=settings._endpoint("/confirm-transfer"),
		json={"TransactionId": transaction_id, "Otp": clean_otp},
		headers=settings._headers(request_id=str(uuid.uuid4())),
	) or {}

	if response.get("isError"):
		ir.db_set("status", "Failed", update_modified=False)
		frappe.throw(response.get("errorMessage") or _("OnePay OTP confirmation failed."))

	status = int(response.get("status", STATUS_PENDING))
	if status == STATUS_COMPLETED:
		return _finalize_completed_request(ir, req_data, {"confirm_response": response})
	if status in (STATUS_FAILED, STATUS_CANCELLED):
		ir.db_set("status", "Failed", update_modified=False)
		frappe.throw(response.get("errorMessage") or _("OnePay payment failed or was cancelled."))

	return {"status": status, "pending": True, "transaction_id": transaction_id}


@frappe.whitelist(allow_guest=True)
def onepay_check_status(transaction_id: str, integration_request: str) -> dict:
	"""Poll OnePay transaction status when confirm-transfer returned Pending (0)."""
	ir = frappe.get_doc("Integration Request", integration_request)
	req_data = frappe.parse_json(ir.data) or {}
	if ir.status == "Completed":
		return _finalize_completed_request(ir, req_data)

	settings = frappe.get_single("OnePay Settings")
	response = make_get_request(
		url=settings._endpoint(f"/check-transaction-status/{transaction_id}"),
		headers=settings._headers(request_id=str(uuid.uuid4())),
	) or {}

	if response.get("isError"):
		ir.db_set("status", "Failed", update_modified=False)
		frappe.throw(_("OnePay status check returned an error."))

	status = int(response.get("status", STATUS_PENDING))
	if status == STATUS_COMPLETED:
		return _finalize_completed_request(ir, req_data, {"status_response": response})
	if status in (STATUS_FAILED, STATUS_CANCELLED):
		ir.db_set("status", "Failed", update_modified=False)
		frappe.throw(_("OnePay payment failed or was cancelled."))

	return {"status": status, "pending": True, "transaction_id": transaction_id}
