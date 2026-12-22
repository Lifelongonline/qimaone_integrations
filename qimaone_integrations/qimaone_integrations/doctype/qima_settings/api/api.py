import csv
import io
import json

import frappe
import requests
from frappe import _
from frappe.query_builder import DocType
from frappe.query_builder.functions import Coalesce
from frappe.utils import cint, flt, get_datetime, getdate, now, now_datetime, nowdate
from frappe.utils.safe_exec import get_safe_globals


@frappe.whitelist()
def generate_refresh_token():
	"""Generate refresh token for QimaOne API."""
	doc = frappe.get_single("Qima Settings")
	if not doc.email_id or not doc.get_password or not doc.api_token:
		frappe.throw(
			_(
				"Email ID, Password and API Token are required to generate refresh token for QimaOne API"
			)
		)
	try:
		response = requests.post(
			doc.refresh_token_url,
			json={
				"email": doc.email_id,
				"password": doc.password,
				"apiToken": doc.api_token,
			},
		)
		create_qima_logs("Generate Refresh Token", response)
		if response.status_code == 200:
			data = response.json()
			doc.refresh_token = data.get("id_token")
			doc.save(ignore_permissions=True)
			return "Success"

		frappe.throw(
			f"Failed to generate refresh token for QimaOne API: {response.status_code} - {response.text}"
		)

	except Exception as e:
		frappe.throw(f"Failed to generate refresh token for QimaOne API: {e}")



@frappe.whitelist()
def append_draft_inspections_to_csv():
	"""Prepare CSV from draft inspections and send it to the QIMA import API."""

	qima_settings = frappe.get_single("Qima Settings")

	token = qima_settings.refresh_token
	po_import_url = qima_settings.po_import_url
	unit = qima_settings.default_qima_uom
	file_path = qima_settings.po_import_file_path

	# Normalize CSV header values for case-insensitive matching.
	def normalize(value):
		return (value or "").strip().replace("\ufeff", "").upper()

	qima_settings = frappe.get_single("Qima Settings")
	mappings = [row for row in qima_settings.qimaone_supplier_map if row.qimaone and row.erp]

	# adding unit column because there is no mapping of this field but it is required in csv for import api, so we are adding it manually in both qima_columns and erp_fields list.
	qima_columns = [row.qimaone for row in mappings] + ["UNIT"]
	erp_fields = [row.erp for row in mappings]
	supplier_mapping = [
		row.erp_supplier for row in qima_settings.qimaone_overlap if row.erp_supplier and row.qimaone_supplier
	]

	QualityInspection = DocType("Quality Inspection")
	Item = DocType("Item")

	allowed_groups = [row.item_group for row in qima_settings.qimaone_allowed_item_groups]
	query = (
		frappe.qb.from_(QualityInspection)
		.join(Item)
		.on(QualityInspection.item_code == Item.name)
		.select(*(QualityInspection[field] for field in erp_fields))
		.where(QualityInspection.docstatus == 0)
		.where(QualityInspection.custom_domestic_supplier == 1)
		.where(QualityInspection.supplier.isin(supplier_mapping))
		.where(QualityInspection.creation.between(get_datetime(qima_settings.from_date), now_datetime()))
		.where(Item.item_group.isin(allowed_groups))
	)

	query_for_unmapped_suppliers = (
		frappe.qb.from_(QualityInspection)
		.join(Item)
		.on(QualityInspection.item_code == Item.name)
		.select(QualityInspection.supplier, QualityInspection.name)
		.where(QualityInspection.docstatus == 0)
		.where(QualityInspection.custom_domestic_supplier == 1)
		.where(QualityInspection.supplier.notin(supplier_mapping))
		.where(QualityInspection.creation.between(get_datetime(qima_settings.from_date), now_datetime()))
		.where(Item.item_group.isin(allowed_groups))
	)

	unmapped_suppliers = query_for_unmapped_suppliers.run(as_dict=True)
	if unmapped_suppliers:
		message = frappe._dict(
			{
				"status_code": 404,
				"text": f" inspection not synced due to supplier not mapped: {unmapped_suppliers}",
				"headers": {},
			}
		)
		create_qima_logs("PO Imports", message)

	inspections = query.run(as_dict=True)

	if not inspections:
		frappe.throw(_("No inspection found."))

	for row in inspections:
		row["custom_actual_qc_date"] = getdate(row.get("custom_actual_qc_date"))
		row["UNIT"] = unit

	erp_fields.extend(["UNIT"])

	file_doc = frappe.get_doc("File", {"file_url": file_path})
	abs_path = file_doc.get_full_path()

	try:
		with open(abs_path, newline="", encoding="utf-8-sig") as f:
			all_rows = list(csv.reader(f))

		if not all_rows:
			frappe.throw("CSV template is empty")

		header_row = qima_columns
		col_count = len(header_row)

		# Keep only non-empty existing rows after header
		data_rows = [row for row in all_rows[1:] if any((cell or "").strip() for cell in row)]

		label_to_index = {normalize(label): idx for idx, label in enumerate(header_row)}

		overlap_map_supplier = {
			row.erp_supplier: row.qimaone_supplier
			for row in qima_settings.qimaone_overlap
			if row.erp_supplier and row.qimaone_supplier
		}
		overlap_map_address = {
			row.erp_supplier_address: row.qimaone_address
			for row in qima_settings.qimaone_overlap
			if row.erp_supplier_address and row.qimaone_address
		}

		for inspection in inspections:
			row = [""] * col_count
			has_value = False

			for qima_col, erp_field in zip(qima_columns, erp_fields, strict=False):
				col_idx = label_to_index.get(normalize(qima_col))

				if col_idx is not None:
					value = inspection.get(erp_field)
					if value in overlap_map_supplier:
						value = overlap_map_supplier[value]
					if value in overlap_map_address:
						value = overlap_map_address[value]
					if value is not None:
						row[col_idx] = str(value)
						has_value = True

			if has_value:
				data_rows.append(row)

		output = io.StringIO()
		writer = csv.writer(output)
		writer.writerow(header_row)
		writer.writerows(data_rows)
		create_po_on_qima(token, po_import_url, output.getvalue().encode("utf-8"))

	except Exception as e:
		frappe.throw(_(f"Error processing CSV file: {e}"))


def create_po_on_qima(token, url, file):
	"""Call the QIMAOne import API with the generated CSV file."""
	payload = {}
	files = {"file": ("import_purchase_order_updated.csv", file, "text/csv")}
	headers = {"Authorization": f"Bearer {token}"}
	response = requests.request("POST", url, headers=headers, data=payload, files=files)
	create_qima_logs("PO Imports", response)


def create_qima_logs(title, message):
	"""Create logs for QIMAOne API interactions."""
	log = frappe.new_doc("QIMA Logs")
	success = message.status_code in (200, 202)
	# a downloaded report's text is the PDF itself; a failed download keeps its error text
	log.response_message = "" if title == "Download Inspection Report" and success else message.text
	log.status_code = message.status_code
	log.title = title
	log.created_on = now()
	log.status = "Success" if success else "Failed"

	location = message.headers.get("location")
	if location:
		log.process_id = location.rstrip("/").split("/")[-1]
	log.insert(ignore_permissions=True)


@frappe.whitelist()
def fetch_process_status(process_id):
	"""Fetch the status of a process from QIMAOne using the process ID. This is typically used to check the status of an import process after initiating it."""
	qima_settings = frappe.get_single("Qima Settings")
	token = qima_settings.refresh_token
	url = qima_settings.process_status_url + process_id

	headers = {"Authorization": f"Bearer {token}"}
	response = requests.request("GET", url, headers=headers)
	return response.json()


@frappe.whitelist()
def product_uploads():
	"""Prepare CSV from draft inspections and send it to the QIMA import API."""

	qima_settings = frappe.get_single("Qima Settings")

	token = qima_settings.refresh_token
	po_import_url = qima_settings.product_import_url
	file_path = qima_settings.product_import_file_path

	def normalize(value):
		return (value or "").strip().replace("\ufeff", "").upper()

	qima_settings = frappe.get_single("Qima Settings")
	mappings = [row for row in qima_settings.qimaone_item_map if row.qimaone_item_code and row.erp_item_code]

	# GTIN / Pack Size have no mapping row but are required in the import CSV, so add
	# them manually to both column lists (same approach as UNIT in append_draft_inspections_to_csv).
	qima_columns = [row.qimaone_item_code for row in mappings] + ["GTIN", "Pack Size"]
	erp_fields = [row.erp_item_code for row in mappings]

	fetch_fields = list(erp_fields)
	if "name" not in fetch_fields:
		fetch_fields.append("name")

	products = frappe.get_all(
		"Item",
		filters={"disabled": 0, "custom_uploaded_on_qima": 1},
		fields=fetch_fields,
	)
	if not products:
		frappe.throw(_("No products found."))

	for row in products:
		barcode = frappe.db.get_value(
			"Item Barcode", {"barcode_type": "EAN", "parent": row.name}, "barcode"
		)
		if barcode:
			row["GTIN"] = barcode

		# Pack Size = conversion factor of the "Master Carton" UOM on the Item.
		pack_size = frappe.db.get_value(
			"UOM Conversion Detail", {"parent": row.name, "uom": "Master Carton"}, "conversion_factor"
		)
		if pack_size:
			row["Pack Size"] = cint(pack_size)

	erp_fields.extend(["GTIN", "Pack Size"])

	file_doc = frappe.get_doc("File", {"file_url": file_path})
	abs_path = file_doc.get_full_path()

	try:
		with open(abs_path, newline="", encoding="utf-8-sig") as f:
			all_rows = list(csv.reader(f))

		if not all_rows:
			frappe.throw("CSV template is empty")

		header_row = [*qima_columns]
		col_count = len(header_row)

		data_rows = [row for row in all_rows[1:] if any((cell or "").strip() for cell in row)]

		label_to_index = {normalize(label): idx for idx, label in enumerate(header_row)}

		for inspection in products:
			row = [""] * col_count
			has_value = False

			for qima_col, erp_field in zip(qima_columns, erp_fields, strict=False):
				col_idx = label_to_index.get(normalize(qima_col))

				if col_idx is not None:
					value = inspection.get(erp_field)
					if value is not None:
						row[col_idx] = str(value)
						has_value = True

			if has_value:
				data_rows.append(row)

		output = io.StringIO()
		writer = csv.writer(output)
		writer.writerow(header_row)
		writer.writerows(data_rows)
		create_product_on_qima(token, po_import_url, output.getvalue().encode("utf-8"))

	except Exception as e:
		frappe.throw(_(f"Error processing CSV file: {e}"))


def create_product_on_qima(token, url, file):
	"""Call the QIMAOne import API with the generated CSV file."""
	payload = {}
	files = {"file": ("import_products.csv", file, "text/csv")}
	headers = {"Authorization": f"Bearer {token}"}
	response = requests.request("POST", url, headers=headers, data=payload, files=files)
	create_qima_logs("Product Imports", response)


@frappe.whitelist()
def fetch_inspections():
	"""Fetch inspection reports from QIMAOne and create corresponding documents in ERPNext."""
	qima_settings = frappe.get_single("Qima Settings")
	token = qima_settings.refresh_token
	url = qima_settings.fetch_inspection_url
	from_date = qima_settings.from_date_for_inspection_sync
	count = frappe.db.get_value(
		"Quality Inspection",
		{
			"docstatus": 0,
			"custom_domestic_supplier": 1,
			"creation": [
				"between",
				[get_datetime(qima_settings.from_date), now_datetime()],
			],
		},
		"count(*)",
	)
	headers = {"Authorization": f"Bearer {token}"}
	payload = {"size": str(cint(count) + 10)}
	response = requests.request("GET", url, headers=headers, params=payload)

	if response.status_code == 200:
		create_qima_logs("Quality Inspection Report", response)
		data = response.json()
		download_and_attach_inspection_report(token, from_date, data)
	else:
		frappe.throw(
			f"Failed to fetch inspection reports from QIMAOne API: {response.status_code} - {response.text}"
		)


def download_and_attach_inspection_report(token, from_date, data):
	"""Download a specific inspection report from QIMAOne and attach it to the corresponding Quality Inspection document in ERPNext."""
	from frappe.utils import getdate

	filtered_data = {}
	for item in data.get("content", []):
		inspection_date = item.get("inspectionDate")
		if (
			inspection_date
			and inspection_date >= getdate(from_date).strftime("%Y-%m-%d")
			and item.get("reportDecision") in ["ACCEPTED", "APPROVED", "REJECTED"]
		):
			filtered_data[item.get("id")] = item

	headers = {"Authorization": f"Bearer {token}"}
	for row in filtered_data.values():
		frappe.enqueue(
			download_and_attach_report_to_qc,
			row=row,
			headers=headers,
			queue="long",
			timeout=1800,
			job_name="Download Inspection Report",
			enqueue_after_commit=True,
		)
	frappe.msgprint(f"{len(filtered_data)} Inspection report download has been queued.")


# QIMA report decision -> Quality Inspection status
QIMA_DECISION_STATUS = {"ACCEPTED": "Accepted", "APPROVED": "Accepted", "REJECTED": "Rejected"}


def download_and_attach_report_to_qc(row, headers):
	"""Attach the downloaded inspection report to the corresponding Quality Inspection document in ERPNext."""
	from lifelong_automation.lifelong_automation.customizations.quality_inspection.doc_events.utility_functions import auto_create_ocr_reader
	def attach_report_to_qc(
		qc_id, inspection_id, file_content, product_qty, produced_qty, report_decision, inspection_date
	):
		import base64

		file_name = f"QIMA_Inspection_Report_{inspection_id}.pdf"
		encoded_file = base64.b64encode(file_content).decode("utf-8")

		# attach the report first: inserting the File does not write file_url back
		# on to attach_qi_doc, so the URL has to be set on the quality inspection
		# by hand and it is only known once the File exists
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": file_name,
				"attached_to_doctype": "Quality Inspection",
				"attached_to_name": qc_id,
				"content": encoded_file,
				"decode": True,
				"attached_to_field": "attach_qi_doc",
			}
		)
		file_doc.insert(ignore_permissions=True)

		# update quality inspection; saving with attach_qi_doc set creates the OCR Reader
		qc_doc = frappe.get_doc("Quality Inspection", qc_id)
		qc_doc.flags.ignore_permissions = True
		qc_doc.production_qty = product_qty  # Ordered qty from the report
		qc_doc.custom_offered_qty = produced_qty  # Produced qty from the report
		# qc_doc.custom_inspection_report_status = report_decision
		# QC Start Date (report_date) is the inspection date from the report
		if inspection_date:
			qc_doc.report_date = getdate(inspection_date)
		qc_doc.attach_qi_doc = file_doc.file_url

		# Status as per the QIMA report decision; any other value keeps the current status
		if report_decision in QIMA_DECISION_STATUS:
			qc_doc.status = QIMA_DECISION_STATUS[report_decision]

		# Accepted or Rejected QI is Fully Assembled; any other status takes the item's Mode of Assembly
		if qc_doc.status in ("Accepted", "Rejected"):
			qc_doc.custom_mode_of_assembly = "Fully Assembled"
		else:
			item_mode_of_assembly = frappe.db.get_value(
				"Owner", {"parent": qc_doc.item_code}, "mode_of_assembly"
			)
			qc_doc.custom_mode_of_assembly = item_mode_of_assembly

		# Offered qty goes fully to Accepted or Rejected qty as per Status
		if qc_doc.status == "Accepted":
			qc_doc.remaining_qty = produced_qty
			qc_doc.rejected_qty = 0
		elif qc_doc.status == "Rejected":
			qc_doc.remaining_qty = 0
			qc_doc.rejected_qty = produced_qty

		qc_doc.save()
		auto_create_ocr_reader(qc_doc)

		# OCR may save (and auto submit) the QI again, so load the latest copy
		qc_doc.reload()
		if qc_doc.docstatus == 0 and can_submit_as_per_ocr(qc_doc):
			qc_doc.submit()

	inspection_id = row.get("id")
	report_decision = row.get("reportDecision")
	inspection_date = row.get("inspectionDate")
	download_url = row.get("links")[0].get("href")

	# one QIMA report can cover several Quality Inspections (each QI goes to QIMA as a PO):
	# every draft domestic QI on the report is updated, each with its own product quantities
	quantities = get_report_quantities_by_reference(row)
	qc_ids = (
		frappe.get_all(
			"Quality Inspection",
			filters={"name": ["in", list(quantities)], "docstatus": 0, "custom_domestic_supplier": 1},
			pluck="name",
		)
		if quantities
		else []
	)

	if not qc_ids:
		return

	response = requests.request("GET", download_url, headers=headers)
	if response.status_code != 200:
		create_qima_logs(
			"Download Inspection Report",
			frappe._dict(
				{
					"status_code": response.status_code,
					"text": f"Inspection {inspection_id} ({', '.join(qc_ids)}): {response.text}",
					"headers": {},
				}
			),
		)
		return

	file_content = response.content
	for qc_id in qc_ids:
		# one QI failing (e.g. its validation) must not stop the others on the same report
		try:
			attach_report_to_qc(
				qc_id,
				inspection_id,
				file_content,
				quantities[qc_id]["product_qty"],
				quantities[qc_id]["produced_qty"],
				report_decision,
				inspection_date,
			)
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			create_qima_logs(
				"Download Inspection Report",
				frappe._dict(
					{
						"status_code": 417,
						"text": f"Inspection {inspection_id}: Quality Inspection {qc_id} not updated\n\n"
						+ frappe.get_traceback(),
						"headers": {},
					}
				),
			)

	create_qima_logs("Download Inspection Report", response)


def get_report_quantities_by_reference(row):
	"""
	Quality Inspection name -> {product_qty, produced_qty} for a QIMA inspection report.

	The top-level purchaseOrderReference and quantities are only the first PO's; a report
	covering several POs lists each one, with its own quantities, in products[]. Rows of the
	same reference are added up.
	"""
	quantities = {}
	for product in row.get("products") or []:
		ref = product.get("purchaseOrderReference")
		if not ref:
			continue
		qty = quantities.setdefault(ref, {"product_qty": 0, "produced_qty": 0})
		qty["product_qty"] += flt(product.get("productQuantity"))
		qty["produced_qty"] += flt(product.get("producedQuantity"))

	ref = row.get("purchaseOrderReference")
	if ref and ref not in quantities:
		quantities[ref] = {
			"product_qty": flt(row.get("productQuantity")),
			"produced_qty": flt(row.get("producedQuantity")),
		}
	return quantities


def can_submit_as_per_ocr(qc_doc):
	"""
	Decide whether the QIMA job may submit the Quality Inspection, as per Lifelong OCR Setting.

	- OCR disabled, or no OCR Allowed Types row (Extraction) matches the QI: submit as before.
	- OCR Reader map_status is Success: submit only when Allow Auto Submit is ticked on the row.
	- Otherwise: submit only when the user has the row's Override Role; else keep it in draft
	  and add a comment with the reason.
	"""
	allowed_type = get_ocr_allowed_type(qc_doc)
	if not allowed_type:
		return True

	reader = frappe.db.get_value(
		"LIfelong OCR Reader",
		{"reference_doctype": qc_doc.doctype, "reference_docname": qc_doc.name, "ocr_type": "Extraction"},
		["name", "map_status"],
		order_by="modified desc",
		as_dict=True,
	)

	if reader and reader.map_status == "Success":
		return bool(allowed_type.allow_auto_submit)

	override_role = allowed_type.get("custom_override_role")
	if override_role and override_role in frappe.get_roles():
		return True

	reason = (
		_("OCR Reader {0} status is {1}").format(
			frappe.get_desk_link("LIfelong OCR Reader", reader.name), frappe.bold(reader.map_status or _("Failure"))
		)
		if reader
		else _("OCR Reader not found")
	)
	qc_doc.add_comment("Comment", text=_("Not submitted from QIMA: {0}.").format(reason))
	return False


def get_ocr_allowed_type(qc_doc):
	"""
	Return the Lifelong OCR Setting row (Extraction) that applies to this Quality Inspection.

	None when OCR is disabled, or when no row matches the doctype and its condition.
	The condition is a single boolean expression, evaluated against the QI.
	"""
	settings = frappe.get_cached_doc("Lifelong OCR Setting")
	if not settings.ocr_enabled:
		return None

	for row in settings.ocr_allowed_types:
		if row.document_type != qc_doc.doctype or row.ocr_type != "Extraction":
			continue
		if row.condition and not is_ocr_condition_matched(row.condition, qc_doc):
			continue
		return row

	return None


def is_ocr_condition_matched(condition, qc_doc):
	"""Evaluate an OCR Allowed Types condition; a condition that can't be evaluated counts as not matched."""
	try:
		return bool(
			frappe.safe_eval(condition, eval_globals=get_safe_globals(), eval_locals={"doc": qc_doc})
		)
	except Exception:
		frappe.log_error(
			title="OCR Allowed Types condition error",
			message=f"Quality Inspection {qc_doc.name}\nCondition: {condition}\n{frappe.get_traceback()}",
		)
		return False
