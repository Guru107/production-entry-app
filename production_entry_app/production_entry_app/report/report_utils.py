from __future__ import annotations

import datetime
import time
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from typing import Any, NamedTuple

import frappe
from frappe import _
from frappe.desk.query_report import get_filtered_data
from frappe.model.base_document import BaseDocument
from frappe.query_builder import Case, DocType
from frappe.query_builder.functions import Sum
from frappe.utils import cint, flt, get_datetime, getdate
from pypika import Table
from pypika.terms import Criterion, ExistsCriterion

from production_entry_app.production_entry_app.joint_production import (
	JOINT_PRODUCTION_LINES_FIELD,
	MAX_JOINT_PRODUCTION_BOM_SIDES,
	joint_production_line_side,
)
from production_entry_app.production_entry_app.utils.loss_time import (
	SETUP_TIME_REASON,
	get_loss_duration_minutes,
)
from production_entry_app.production_entry_app.utils.stock_entry_type_flags import (
	is_joint_lh_rh_stock_entry_type,
	is_joint_production_stock_entry_type,
)
from production_entry_app.production_entry_app.utils.system_precision import (
	get_system_float_precision,
)

PERCENT_SCALE: int = 100
PPM_MULTIPLIER: int = 1_000_000
MINUTES_PER_HOUR: int = 60
_MAX_FG_ITEM_PARENT_MATCHES: int = 5000
_MAX_BOM_PARENT_MATCHES: int = 5000
_DEFAULT_REPORT_CHUNK_SIZE: int = 1000
_DEFAULT_MAX_STOCK_ENTRY_ROWS: int = 100000
_DEFAULT_INTERACTIVE_REPORT_TIMEOUT_SEC: float = 5.0
_NO_MATCHING_SHIFT: str = "__no_matching_completed_shift__"
_OPERATION_REPORT_FILTER_KEY: str = "__pea_report_operation_filter"
_SUPPORTED_STOCK_ENTRY_ORDER_BY: frozenset[str] = frozenset({"name asc", "posting_date asc, name asc"})
_PRODUCTION_STOCK_ENTRY_OR_FILTERS: tuple[tuple[str, str, Any], ...] = (
	("purpose", "=", "Manufacture"),
	("purpose", "=", "Repack"),
)


class OutputSlot(NamedTuple):
	side: str
	bom_field: str
	gross_field: str
	rejection_field: str


_PAIRED_SLOT_FIELDS: tuple[tuple[str, str, str], ...] = (
	("custom_pea_lh_bom", "custom_pea_lh_gross_qty", "custom_pea_lh_rejection_qty"),
	("custom_pea_rh_bom", "custom_pea_rh_gross_qty", "custom_pea_rh_rejection_qty"),
)


def _output_slots(sides: tuple[str, str]) -> tuple[OutputSlot, ...]:
	return tuple(OutputSlot(side, *fields) for side, fields in zip(sides, _PAIRED_SLOT_FIELDS, strict=True))


_LH_RH_OUTPUT_SLOTS: tuple[OutputSlot, ...] = _output_slots(("LH", "RH"))
_LEGACY_SAME_ITEM_JOINT_OUTPUT_SLOTS: tuple[OutputSlot, ...] = _output_slots(
	(joint_production_line_side(0), joint_production_line_side(1))
)
_JOINT_OUTPUT_SIDES: frozenset[str] = frozenset(
	{
		"LH",
		"RH",
		*(joint_production_line_side(index) for index in range(MAX_JOINT_PRODUCTION_BOM_SIDES)),
	}
)


class EntryOutputQuantities(NamedTuple):
	total_qty: float
	ok_qty: float
	rejection_qty: float


def get_report_rows(doctype: str, **kwargs: Any) -> list[dict]:
	"""Read internal report data after Frappe's native Shift report permission check.

	PEA reports use Shift as their reference DocType. Frappe intentionally allows
	Report permission without granting direct read access to every source DocType,
	so report internals must not apply a second, conflicting DocType read check.
	"""
	if not frappe.has_permission("Shift", "report"):
		frappe.throw(
			_("You do not have permission to access Production Entry reports."),
			frappe.PermissionError,
		)
	return frappe.get_all(doctype, **kwargs)


def build_stock_entry_filters(filters: dict, filter_keys: tuple[str, ...]) -> dict:
	db_filters: dict = {"docstatus": 1, "purpose": ["in", ["Manufacture", "Repack"]]}

	for key in filter_keys:
		if key == "custom_pea_operation" and filters.get(key):
			db_filters[_OPERATION_REPORT_FILTER_KEY] = filters.get(key)
			continue
		if key != "bom_no" and filters.get(key):
			db_filters[key] = filters.get(key)

	shift_filters = completed_shift_filters(filters.get("from_date"), filters.get("to_date"))
	shift_names = get_report_rows("Shift", filters=shift_filters, pluck="name")
	requested_shift = filters.get("custom_pea_shift")
	if requested_shift:
		shift_names = [shift_name for shift_name in shift_names if shift_name == requested_shift]
	db_filters["custom_pea_shift"] = ["in", shift_names or [_NO_MATCHING_SHIFT]]

	fg_item = filters.get("fg_item")
	if fg_item:
		_restrict_stock_entry_names(db_filters, get_stock_entries_for_fg_item(fg_item, shift_names))

	bom_no = filters.get("bom_no")
	if bom_no and "bom_no" in filter_keys:
		# The operation sentinel is not a Stock Entry column; the BOM lookup queries the table directly.
		bom_filters = {k: v for k, v in db_filters.items() if k != _OPERATION_REPORT_FILTER_KEY}
		_restrict_stock_entry_names(db_filters, get_stock_entries_for_bom(bom_no, filters=bom_filters))

	return db_filters


def require_date_range(from_date: str | None, to_date: str | None) -> None:
	# The JS filters are reqd, but API callers bypass them; an open range would scan all history.
	if not (from_date and to_date):
		frappe.throw(_("From Date and To Date are required."), frappe.MandatoryError)


def completed_shift_filters(from_date: str | None, to_date: str | None) -> dict:
	"""Completed Shifts within the report Production Date Range, which is mandatory."""
	require_date_range(from_date, to_date)
	return {"status": "Completed", "shift_date": ["between", [from_date, to_date]]}


def get_shift_production_dates(shift_names: list[str] | set[str]) -> dict[str, Any]:
	names = sorted({shift_name for shift_name in shift_names if shift_name})
	if not names:
		return {}
	rows = get_report_rows(
		"Shift",
		filters={"name": ["in", names], "status": "Completed"},
		fields=["name", "shift_date"],
		limit_page_length=0,
	)
	return {row.get("name"): row.get("shift_date") for row in rows if row.get("name")}


def is_production_stock_entry(entry: dict) -> bool:
	if (
		entry.get("purpose") is None
		and entry.get("custom_pea_joint_lh_rh_production") is None
		and entry.get("custom_pea_joint_production") is None
	):
		return True
	return entry.get("purpose") == "Manufacture" or is_paired_production_entry(entry)


def is_joint_lh_rh_entry(entry: dict) -> bool:
	joint_flag = entry.get("custom_pea_joint_lh_rh_production")
	if joint_flag is not None:
		return bool(joint_flag)
	if isinstance(entry, BaseDocument):
		return is_joint_lh_rh_stock_entry_type(entry)
	return False


def is_joint_production_entry(entry: dict | BaseDocument) -> bool:
	joint_flag = entry.get("custom_pea_joint_production")
	if joint_flag is not None:
		return bool(joint_flag)
	if isinstance(entry, BaseDocument):
		return is_joint_production_stock_entry_type(entry)
	return False


def is_paired_production_entry(entry: dict | BaseDocument) -> bool:
	return is_joint_lh_rh_entry(entry) or is_joint_production_entry(entry)


def get_entry_report_operation(entry: dict | BaseDocument) -> str:
	"""Operation for reports: joint production uses the link; Manufacture uses Stock Entry Type."""
	if is_paired_production_entry(entry):
		return (entry.get("custom_pea_operation") or "").strip()
	if entry.get("purpose") == "Manufacture":
		return (entry.get("stock_entry_type") or "").strip()
	return ""


def _joint_production_line_slot_field(index: int, suffix: str) -> str:
	return f"__pea_jpl_{index}_{suffix}"


def _materialize_joint_production_line_slot_fields(entry: dict) -> None:
	lines = entry.get(JOINT_PRODUCTION_LINES_FIELD) or []
	if not lines:
		return
	for index, line in enumerate(lines):
		entry[_joint_production_line_slot_field(index, "bom")] = line.get("bom_no")
		entry[_joint_production_line_slot_field(index, "gross")] = line.get("gross_qty")
		entry[_joint_production_line_slot_field(index, "rejection")] = line.get("rejection_qty")


def _joint_production_line_output_slots(entry: dict) -> tuple[OutputSlot, ...] | None:
	lines = entry.get(JOINT_PRODUCTION_LINES_FIELD) or []
	if not lines:
		return None
	return tuple(
		OutputSlot(
			joint_production_line_side(index),
			_joint_production_line_slot_field(index, "bom"),
			_joint_production_line_slot_field(index, "gross"),
			_joint_production_line_slot_field(index, "rejection"),
		)
		for index in range(len(lines))
	)


def attach_joint_production_lines_to_entries(entries: list[dict]) -> None:
	joint_names = [
		entry.get("name") for entry in entries if entry.get("name") and is_joint_production_entry(entry)
	]
	if not joint_names:
		return
	child = DocType("Joint Production Line")
	rows = (
		frappe.qb.from_(child)
		.select(child.parent, child.bom_no, child.gross_qty, child.rejection_qty, child.idx)
		.where(child.parent.isin(joint_names))
		.orderby(child.parent, child.idx)
	).run(as_dict=True)
	lines_by_parent: dict[str, list[dict]] = defaultdict(list)
	for row in rows:
		parent = row.get("parent")
		if parent:
			lines_by_parent[parent].append(row)
	for entry in entries:
		parent = entry.get("name")
		if not parent or parent not in lines_by_parent:
			continue
		entry[JOINT_PRODUCTION_LINES_FIELD] = lines_by_parent[parent]
		_materialize_joint_production_line_slot_fields(entry)


def joint_production_output_slots(entry: dict | BaseDocument) -> tuple[OutputSlot, ...] | None:
	"""Return quantity slots for Joint Production (child lines or legacy LH/RH header)."""
	if not is_joint_production_entry(entry):
		return None
	entry_dict = entry if isinstance(entry, dict) else entry.as_dict()
	line_slots = _joint_production_line_output_slots(entry_dict)
	if line_slots:
		return line_slots
	return _LEGACY_SAME_ITEM_JOINT_OUTPUT_SLOTS


def paired_output_slots(entry: dict | BaseDocument) -> tuple[OutputSlot, ...] | None:
	if is_joint_production_entry(entry):
		return joint_production_output_slots(entry)
	if is_joint_lh_rh_entry(entry):
		return _LH_RH_OUTPUT_SLOTS
	return None


def paired_repack_type_criterion(stock_entry_type: Table) -> Criterion:
	return (stock_entry_type.custom_pea_joint_lh_rh_production == 1) | (
		stock_entry_type.custom_pea_joint_production == 1
	)


def add_stock_entry_type_flags(entries: list[dict]) -> list[dict]:
	stock_entry_types = sorted(
		{entry.get("stock_entry_type") for entry in entries if entry.get("stock_entry_type")}
	)
	if not stock_entry_types:
		return entries
	rows = frappe.get_all(
		"Stock Entry Type",
		filters={"name": ["in", stock_entry_types]},
		fields=["name", "custom_pea_joint_lh_rh_production", "custom_pea_joint_production"],
		limit_page_length=0,
	)
	lh_rh_flags = {row.get("name"): bool(row.get("custom_pea_joint_lh_rh_production")) for row in rows}
	same_item_flags = {row.get("name"): bool(row.get("custom_pea_joint_production")) for row in rows}
	for entry in entries:
		stock_entry_type = entry.get("stock_entry_type")
		entry["custom_pea_joint_lh_rh_production"] = int(bool(lh_rh_flags.get(stock_entry_type)))
		entry["custom_pea_joint_production"] = int(bool(same_item_flags.get(stock_entry_type)))
	return entries


def get_entry_output_quantities(
	entry: dict,
	*,
	normal_metrics: dict | None = None,
) -> EntryOutputQuantities:
	"""Return gross, OK, and rejected part quantities with one cross-mode meaning.

	Reports should pass their batched child-row metrics for normal Manufacture
	entries. Document hooks can use the header fields directly.
	"""
	entry_dict = entry if isinstance(entry, dict) else entry.as_dict()
	joint_slots = joint_production_output_slots(entry_dict)
	if joint_slots:
		if entry_dict.get(JOINT_PRODUCTION_LINES_FIELD):
			_materialize_joint_production_line_slot_fields(entry_dict)
		total_qty = sum(flt(entry_dict.get(slot.gross_field)) for slot in joint_slots)
		rejection_qty = sum(flt(entry_dict.get(slot.rejection_field)) for slot in joint_slots)
	elif slots := paired_output_slots(entry):
		total_qty = sum(flt(entry_dict.get(slot.gross_field)) for slot in slots)
		rejection_qty = sum(flt(entry_dict.get(slot.rejection_field)) for slot in slots)
	elif normal_metrics is not None and (
		flt(normal_metrics.get("good_qty") or 0) > 0
		or flt(normal_metrics.get("total_rejected_qty") or 0) > 0
		or flt(entry.get("fg_completed_qty") or 0) <= 0
	):
		rejection_qty = flt(normal_metrics.get("total_rejected_qty") or 0)
		total_qty = flt(normal_metrics.get("good_qty") or 0) + rejection_qty
	else:
		total_qty = flt(entry.get("fg_completed_qty") or 0)
		rejection_qty = flt(entry.get("custom_pea_rejection_qty") or 0)
	return EntryOutputQuantities(total_qty, max(total_qty - rejection_qty, 0), rejection_qty)


def new_interactive_report_timeout_guard(
	report_label: str,
	timeout_sec: float = _DEFAULT_INTERACTIVE_REPORT_TIMEOUT_SEC,
):
	if not _should_enforce_interactive_report_timeout():
		return lambda: None

	effective_timeout_sec = max(float(timeout_sec or 0), 0)
	start = time.perf_counter()

	def guard() -> None:
		if effective_timeout_sec <= 0:
			return
		elapsed_sec = time.perf_counter() - start
		if elapsed_sec <= effective_timeout_sec:
			return
		frappe.throw(
			_(
				"{0} exceeded the interactive execution budget of {1} seconds. Narrow filters by date, shift, workstation, operator, or BOM and retry."
			).format(report_label, f"{effective_timeout_sec:.1f}")
		)

	return guard


def _should_enforce_interactive_report_timeout() -> bool:
	if not getattr(frappe.local, "request", None):
		return False
	return bool(cint(frappe.form_dict.get("ignore_prepared_report")))


def get_stock_entries_for_fg_item(item_code: str, shift_names: list[str]) -> list[str]:
	stock_entry_detail = DocType("Stock Entry Detail")
	stock_entry = DocType("Stock Entry")
	stock_entry_type = DocType("Stock Entry Type")
	query = (
		frappe.qb.from_(stock_entry_detail)
		.inner_join(stock_entry)
		.on(stock_entry.name == stock_entry_detail.parent)
		.left_join(stock_entry_type)
		.on(stock_entry_type.name == stock_entry.stock_entry_type)
		.select(stock_entry_detail.parent)
		.distinct()
		.where(
			# Keep parent-level constraints here because this helper is reused independently
			# from report filter builders.
			(stock_entry_detail.item_code == item_code)
			& _get_good_output_criterion(stock_entry_detail)
			& (stock_entry.docstatus == 1)
			& (
				(stock_entry.purpose == "Manufacture")
				| ((stock_entry.purpose == "Repack") & paired_repack_type_criterion(stock_entry_type))
			)
		)
	)
	# Apply the report's shift scope before the cap so old history cannot trip it.
	query = query.where(stock_entry.custom_pea_shift.isin(shift_names or [_NO_MATCHING_SHIFT]))
	rows = query.limit(_MAX_FG_ITEM_PARENT_MATCHES + 1).run(as_dict=True)
	if len(rows) > _MAX_FG_ITEM_PARENT_MATCHES:
		frappe.throw(
			_(
				"FG Item filter matches more than {0} Stock Entries. Narrow filters by date, shift, workstation, or operator."
			).format(_MAX_FG_ITEM_PARENT_MATCHES)
		)
	return [row.get("parent") for row in rows if row.get("parent")]


def stock_entry_qb_criteria(stock_entry: Table, filters: dict) -> list[Criterion]:
	criteria: list[Criterion] = []
	for fieldname, value in filters.items():
		column = stock_entry[fieldname]
		if isinstance(value, list | tuple) and len(value) == 2:
			operator, operand = value[0], value[1]
			if operator == "in":
				criteria.append(column.isin(list(operand)))
			elif operator == "between" and isinstance(operand, list | tuple) and len(operand) == 2:
				criteria.append(column.between(operand[0], operand[1]))
			elif operator == "=":
				criteria.append(column == operand)
			elif operator == ">=":
				criteria.append(column >= operand)
			elif operator == "<=":
				criteria.append(column <= operand)
			elif operator == ">":
				criteria.append(column > operand)
			elif operator == "<":
				criteria.append(column < operand)
			elif operator == "!=":
				criteria.append(column != operand)
			else:
				frappe.throw(_("Unsupported Stock Entry filter operator: {0}").format(operator))
			continue
		criteria.append(column == value)
	return criteria


def get_stock_entries_for_bom(bom_no: str, *, filters: dict | None = None) -> list[str]:
	"""Return permitted normal or joint Stock Entries linked to a BOM."""
	base_filters = dict(filters or {"docstatus": 1})
	stock_entry = DocType("Stock Entry")
	stock_entry_type = DocType("Stock Entry Type")
	joint_line = DocType("Joint Production Line")
	has_joint_lines = ExistsCriterion(
		frappe.qb.from_(joint_line)
		.select(joint_line.name)
		.where((joint_line.parent == stock_entry.name) & (joint_line.parenttype == "Stock Entry"))
	)
	# Read only the BOM fields of the entry's own mode: leftover other-mode fields must not match.
	# LH/RH BOM belongs to Joint LH/RH entries and to legacy Joint Production entries without lines.
	header_query = (
		frappe.qb.from_(stock_entry)
		.left_join(stock_entry_type)
		.on(stock_entry_type.name == stock_entry.stock_entry_type)
		.select(stock_entry.name)
		.where(
			((stock_entry.purpose == "Manufacture") & (stock_entry.bom_no == bom_no))
			| (
				(stock_entry.purpose == "Repack")
				& (
					(stock_entry_type.custom_pea_joint_lh_rh_production == 1)
					| ((stock_entry_type.custom_pea_joint_production == 1) & ~has_joint_lines)
				)
				& ((stock_entry.custom_pea_lh_bom == bom_no) | (stock_entry.custom_pea_rh_bom == bom_no))
			)
		)
	)
	for criterion in stock_entry_qb_criteria(stock_entry, base_filters):
		header_query = header_query.where(criterion)
	header_rows = header_query.limit(_MAX_BOM_PARENT_MATCHES + 1).run(as_dict=True)
	matched_names = {row.get("name") for row in header_rows if row.get("name")}
	line_query = (
		frappe.qb.from_(joint_line)
		.inner_join(stock_entry)
		.on(stock_entry.name == joint_line.parent)
		.inner_join(stock_entry_type)
		.on(stock_entry_type.name == stock_entry.stock_entry_type)
		.select(joint_line.parent)
		.distinct()
		.where(joint_line.bom_no == bom_no)
		.where(joint_line.parenttype == "Stock Entry")
		.where(stock_entry_type.custom_pea_joint_production == 1)
	)
	for criterion in stock_entry_qb_criteria(stock_entry, base_filters):
		line_query = line_query.where(criterion)
	line_rows = line_query.limit(_MAX_BOM_PARENT_MATCHES + 1).run(as_dict=True)
	for row in line_rows:
		parent = row.get("parent")
		if parent:
			matched_names.add(parent)
	if len(matched_names) <= _MAX_BOM_PARENT_MATCHES:
		stock_entry_detail = DocType("Stock Entry Detail")
		detail_query = (
			frappe.qb.from_(stock_entry_detail)
			.inner_join(stock_entry)
			.on(stock_entry.name == stock_entry_detail.parent)
			.select(stock_entry_detail.parent)
			.distinct()
			.where(stock_entry_detail.bom_no == bom_no)
			.where(stock_entry_detail.parenttype == "Stock Entry")
			.where(stock_entry.purpose == "Manufacture")
		)
		for criterion in stock_entry_qb_criteria(stock_entry, base_filters):
			detail_query = detail_query.where(criterion)
		detail_rows = detail_query.limit(_MAX_BOM_PARENT_MATCHES + 1).run(as_dict=True)
		for row in detail_rows:
			parent = row.get("parent")
			if parent:
				matched_names.add(parent)
	if not matched_names:
		return []
	restricted_rows = get_report_rows(
		"Stock Entry",
		filters={**base_filters, "name": ["in", sorted(matched_names)]},
		fields=["name"],
		limit_page_length=_MAX_BOM_PARENT_MATCHES + 1,
	)
	if len(restricted_rows) > _MAX_BOM_PARENT_MATCHES:
		frappe.throw(
			_("BOM filter matches more than {0} Stock Entries. Add a date or shift filter and retry.").format(
				_MAX_BOM_PARENT_MATCHES
			)
		)
	return [row.get("name") for row in restricted_rows if row.get("name")]


def _restrict_stock_entry_names(db_filters: dict, parent_names: list[str]) -> None:
	matched_names = set(parent_names)
	existing = db_filters.get("name")
	if isinstance(existing, list | tuple) and len(existing) == 2 and existing[0] == "in":
		matched_names.intersection_update(existing[1])
	db_filters["name"] = ["in", sorted(matched_names) or [""]]


def iter_stock_entries_in_chunks(
	filters: dict,
	fields: list[str],
	order_by: str = "name asc",
	chunk_size: int = _DEFAULT_REPORT_CHUNK_SIZE,
	max_rows: int = _DEFAULT_MAX_STOCK_ENTRY_ROWS,
) -> Iterator[list[dict]]:
	"""Yield Stock Entry rows in deterministic chunks to avoid blanket reads."""
	operation_report_filter = filters.pop(_OPERATION_REPORT_FILTER_KEY, None)
	normalized_order_by = _normalize_stock_entry_order_by(order_by)
	_validate_stock_entry_chunk_fields(fields, normalized_order_by)
	query_fields = list(fields)
	for fieldname in (
		"purpose",
		"stock_entry_type",
		"custom_pea_shift",
		"custom_pea_total_strokes",
		"custom_pea_lh_bom",
		"custom_pea_rh_bom",
		"custom_pea_lh_gross_qty",
		"custom_pea_lh_rejection_qty",
		"custom_pea_rh_gross_qty",
		"custom_pea_rh_rejection_qty",
	):
		if fieldname not in query_fields:
			query_fields.append(fieldname)
	effective_chunk_size = max(int(chunk_size or _DEFAULT_REPORT_CHUNK_SIZE), 1)
	processed_rows = 0
	last_row: dict | None = None
	while True:
		raw_rows = _fetch_stock_entry_chunk(
			filters=filters,
			fields=query_fields,
			order_by=normalized_order_by,
			chunk_size=effective_chunk_size,
			last_row=last_row,
		)
		if not raw_rows:
			break
		processed_rows += len(raw_rows)
		if max_rows > 0 and processed_rows > max_rows:
			frappe.throw(
				_(
					"Report scope exceeds {0} Stock Entries. Narrow filters by date, shift, workstation, operator, or BOM."
				).format(max_rows)
			)
		add_stock_entry_type_flags(raw_rows)
		attach_joint_production_lines_to_entries(raw_rows)
		rows = [row for row in raw_rows if is_production_stock_entry(row)]
		production_dates = get_shift_production_dates(
			{row.get("custom_pea_shift") for row in rows if row.get("custom_pea_shift")}
		)
		for row in rows:
			production_date = production_dates.get(row.get("custom_pea_shift"))
			if production_date:
				row["production_date"] = production_date
		if operation_report_filter:
			rows = [row for row in rows if get_entry_report_operation(row) == operation_report_filter]
		if rows:
			yield rows
		if len(raw_rows) < effective_chunk_size:
			break
		last_row = raw_rows[-1]


def _normalize_stock_entry_order_by(order_by: str) -> str:
	normalized_order_by = ", ".join(
		part.strip().lower() for part in str(order_by or "name asc").split(",") if part.strip()
	)
	if normalized_order_by not in _SUPPORTED_STOCK_ENTRY_ORDER_BY:
		frappe.throw(_("Unsupported Stock Entry report ordering: {0}").format(order_by or "name asc"))
	return normalized_order_by


def _validate_stock_entry_chunk_fields(fields: list[str], order_by: str) -> None:
	required_fields = ("name",) if order_by == "name asc" else ("posting_date", "name")
	missing_fields = [field for field in required_fields if field not in fields]
	if missing_fields:
		frappe.throw(
			_("Stock Entry chunking requires order fields in selected columns: {0}").format(
				", ".join(missing_fields)
			)
		)


def _fetch_stock_entry_chunk(
	filters: dict,
	fields: list[str],
	order_by: str,
	chunk_size: int,
	last_row: dict | None = None,
) -> list[dict]:
	query_filters = _as_list_filters(filters)

	if order_by == "name asc":
		if last_row:
			last_name = last_row.get("name")
			if not last_name:
				frappe.throw(_("Missing Stock Entry name for keyset pagination."))
			query_filters.append(["name", ">", last_name])
		return get_report_rows(
			"Stock Entry",
			filters=query_filters,
			or_filters=_PRODUCTION_STOCK_ENTRY_OR_FILTERS,
			fields=fields,
			order_by=order_by,
			limit_page_length=chunk_size,
		)

	if last_row:
		last_posting_date = last_row.get("posting_date")
		last_name = last_row.get("name")
		if last_posting_date is None or not last_name:
			frappe.throw(_("Missing Stock Entry posting date or name for keyset pagination."))
		same_day_rows = get_report_rows(
			"Stock Entry",
			filters=[
				*query_filters,
				["posting_date", "=", last_posting_date],
				["name", ">", last_name],
			],
			or_filters=_PRODUCTION_STOCK_ENTRY_OR_FILTERS,
			fields=fields,
			order_by=order_by,
			limit_page_length=chunk_size,
		)
		remaining = chunk_size - len(same_day_rows)
		if remaining <= 0:
			return same_day_rows
		later_rows = get_report_rows(
			"Stock Entry",
			filters=[*query_filters, ["posting_date", ">", last_posting_date]],
			or_filters=_PRODUCTION_STOCK_ENTRY_OR_FILTERS,
			fields=fields,
			order_by=order_by,
			limit_page_length=remaining,
		)
		return [*same_day_rows, *later_rows]

	return get_report_rows(
		"Stock Entry",
		filters=query_filters,
		or_filters=_PRODUCTION_STOCK_ENTRY_OR_FILTERS,
		fields=fields,
		order_by=order_by,
		limit_page_length=chunk_size,
	)


def _as_list_filters(filters: dict) -> list[list]:
	result = []
	for fieldname, value in filters.items():
		if fieldname == _OPERATION_REPORT_FILTER_KEY:
			continue
		if isinstance(value, list | tuple) and len(value) == 2:
			result.append([fieldname, value[0], value[1]])
		else:
			result.append([fieldname, "=", value])
	return result


def get_entry_qty_maps(
	stock_entry_names: list[str],
) -> tuple[dict[str, float], dict[str, float]]:
	if not stock_entry_names:
		return {}, {}

	parent_metrics = get_parent_quantity_metrics(stock_entry_names)

	good_qty_map: dict[str, float] = {}
	for parent, metrics in parent_metrics.items():
		good_qty_map[parent] = flt(metrics.get("good_qty") or 0)

	rejection_qty_map: dict[str, float] = {}
	for parent, metrics in parent_metrics.items():
		rejection_qty_map[parent] = flt(metrics.get("rejection_qty") or 0)

	return good_qty_map, rejection_qty_map


def get_parent_quantity_metrics(
	stock_entry_names: list[str],
	*,
	include_rework: bool = False,
) -> dict[str, dict[str, float]]:
	if not stock_entry_names:
		return {}

	stock_entry_detail = DocType("Stock Entry Detail")
	good_qty_case = (
		Case()
		.when(
			_get_good_output_criterion(stock_entry_detail),
			stock_entry_detail.qty * stock_entry_detail.conversion_factor,
		)
		.else_(0)
	)
	qty_rows = (
		frappe.qb.from_(stock_entry_detail)
		.select(
			stock_entry_detail.parent,
			Sum(good_qty_case).as_("good_qty"),
		)
		.where(stock_entry_detail.parent.isin(stock_entry_names))
		.groupby(stock_entry_detail.parent)
	).run(as_dict=True)

	parent_metrics: dict[str, dict[str, float]] = {
		name: {
			"good_qty": 0.0,
			"rejection_qty": 0.0,
			"rework_qty": 0.0,
			"total_rejected_qty": 0.0,
		}
		for name in stock_entry_names
	}
	for row in qty_rows:
		parent = row.get("parent")
		if not parent:
			continue
		parent_metrics.setdefault(
			parent,
			{"good_qty": 0.0, "rejection_qty": 0.0, "rework_qty": 0.0, "total_rejected_qty": 0.0},
		)
		parent_metrics[parent]["good_qty"] = flt(row.get("good_qty") or 0)

	rejection_breakup = DocType("Rejection Breakup")
	rejection_rows = (
		frappe.qb.from_(rejection_breakup)
		.select(
			rejection_breakup.parent,
			rejection_breakup.is_rework,
			Sum(rejection_breakup.qty).as_("qty"),
		)
		.where(rejection_breakup.parenttype == "Stock Entry")
		.where(rejection_breakup.parent.isin(stock_entry_names))
		.groupby(rejection_breakup.parent, rejection_breakup.is_rework)
	).run(as_dict=True)
	for row in rejection_rows:
		parent = row.get("parent")
		if not parent:
			continue
		parent_metrics.setdefault(
			parent,
			{"good_qty": 0.0, "rejection_qty": 0.0, "rework_qty": 0.0, "total_rejected_qty": 0.0},
		)
		qty = flt(row.get("qty") or 0)
		parent_metrics[parent]["total_rejected_qty"] = (
			flt(parent_metrics[parent].get("total_rejected_qty") or 0) + qty
		)
		if row.get("is_rework"):
			parent_metrics[parent]["rework_qty"] = qty
		else:
			parent_metrics[parent]["rejection_qty"] = qty

	if not include_rework:
		for metrics in parent_metrics.values():
			metrics["rework_qty"] = 0.0

	return parent_metrics


def get_parent_breakup_reason_rows(
	stock_entry_names: list[str],
	*,
	is_rework: bool | None = None,
) -> list[dict]:
	if not stock_entry_names:
		return []

	rejection_breakup = DocType("Rejection Breakup")
	query = (
		frappe.qb.from_(rejection_breakup)
		.select(
			rejection_breakup.parent,
			rejection_breakup.rejection_reason,
			rejection_breakup.output_side,
			rejection_breakup.custom_pea_rb_item_code,
			Sum(rejection_breakup.qty).as_("qty"),
		)
		.where(rejection_breakup.parenttype == "Stock Entry")
		.where(rejection_breakup.parent.isin(stock_entry_names))
		.groupby(
			rejection_breakup.parent,
			rejection_breakup.rejection_reason,
			rejection_breakup.output_side,
			rejection_breakup.custom_pea_rb_item_code,
		)
	)
	if is_rework is True:
		query = query.where(rejection_breakup.is_rework == 1)
	elif is_rework is False:
		query = query.where(rejection_breakup.is_rework.isnull() | (rejection_breakup.is_rework == 0))
	return query.run(as_dict=True)


def get_finished_item_maps(stock_entry_names: list[str]) -> tuple[dict[str, str], dict[str, str]]:
	if not stock_entry_names:
		return {}, {}

	stock_entry_detail = DocType("Stock Entry Detail")
	rows = (
		frappe.qb.from_(stock_entry_detail)
		.select(stock_entry_detail.parent, stock_entry_detail.item_code)
		.where(stock_entry_detail.parent.isin(stock_entry_names))
		.where(_get_good_output_criterion(stock_entry_detail))
		.orderby(stock_entry_detail.parent, stock_entry_detail.idx)
	).run(as_dict=True)
	items_by_parent: dict[str, list[str]] = defaultdict(list)
	for row in rows:
		parent = row.get("parent")
		item_code = row.get("item_code")
		if parent and item_code and item_code not in items_by_parent[parent]:
			items_by_parent[parent].append(item_code)
	return (
		{parent: item_codes[0] for parent, item_codes in items_by_parent.items()},
		{parent: " + ".join(item_codes) for parent, item_codes in items_by_parent.items()},
	)


def get_item_bom_quality_facts(entries: list[dict], *, is_rework: bool) -> list[dict]:
	"""Return normal or joint output facts for item/BOM quality reports."""
	entry_names = [entry.get("name") for entry in entries if entry.get("name")]
	if not entry_names:
		return []

	parent_metrics = get_parent_quantity_metrics(entry_names, include_rework=is_rework)
	item_by_entry, _item_labels = get_finished_item_maps(entry_names)
	breakup_rows = get_parent_breakup_reason_rows(entry_names, is_rework=is_rework)
	joint_items = _get_joint_output_item_map(entry_names)
	quality_by_output: dict[tuple[str, str], float] = defaultdict(float)
	reasons_by_output: dict[tuple[str, str], dict[str, float]] = defaultdict(dict)
	breakup_items: dict[tuple[str, str], str] = {}
	allowed_sides = {
		entry.get("name"): {slot.side for slot in slots}
		for entry in entries
		if entry.get("name")
		and (
			slots := (
				joint_production_output_slots(entry)
				if is_joint_production_entry(entry)
				else paired_output_slots(entry)
			)
		)
	}

	for breakup in breakup_rows:
		parent = breakup.get("parent")
		if not parent:
			continue
		side = breakup.get("output_side") if parent in allowed_sides else ""
		if parent in allowed_sides and side not in allowed_sides[parent]:
			continue
		key = (parent, side or "")
		qty = flt(breakup.get("qty") or 0)
		quality_by_output[key] += qty
		if breakup.get("custom_pea_rb_item_code"):
			breakup_items[key] = breakup.get("custom_pea_rb_item_code")
		reason = breakup.get("rejection_reason")
		if reason and qty > 0:
			reasons = reasons_by_output[key]
			reasons[reason] = flt(reasons.get(reason) or 0) + qty

	facts: list[dict] = []
	for entry in entries:
		parent = entry.get("name")
		if not parent:
			continue
		if is_joint_production_entry(entry):
			entry_dict = entry if isinstance(entry, dict) else entry.as_dict()
			if entry_dict.get(JOINT_PRODUCTION_LINES_FIELD):
				_materialize_joint_production_line_slot_fields(entry_dict)
			slots = joint_production_output_slots(entry_dict)
		else:
			slots = paired_output_slots(entry)
		if slots:
			for slot in slots:
				entry_dict = entry if isinstance(entry, dict) else entry.as_dict()
				key = (parent, slot.side)
				facts.append(
					{
						"parent": parent,
						"item_code": joint_items.get(key) or breakup_items.get(key),
						"bom_no": entry_dict.get(slot.bom_field),
						"total_qty": flt(entry_dict.get(slot.gross_field) or 0),
						"quality_qty": flt(quality_by_output.get(key) or 0),
						"reason_totals": reasons_by_output.get(key) or {},
					}
				)
			continue

		metrics = parent_metrics.get(parent, {})
		total_qty = get_total_produced_qty(entry, metrics)
		facts.append(
			{
				"parent": parent,
				"item_code": item_by_entry.get(parent),
				"bom_no": entry.get("bom_no"),
				"total_qty": total_qty,
				"quality_qty": flt(quality_by_output.get((parent, "")) or 0),
				"reason_totals": reasons_by_output.get((parent, "")) or {},
			}
		)
	return facts


def select_filtered_output_lines(
	entries: list[dict], filters: dict, *, is_rework: bool
) -> tuple[list[dict], dict[str, dict]]:
	"""Apply the BOM / FG Item filter per output line of joint entries.

	Returns the entries to report and, per joint entry, the totals of only its matching lines
	(`total_qty`, `quality_qty`, `reason_totals` from get_item_bom_quality_facts). Without a BOM /
	FG Item filter nothing changes; plain Manufacture entries have one line, matched at entry level.
	"""
	bom_no, fg_item = filters.get("bom_no"), filters.get("fg_item")
	if not (bom_no or fg_item):
		return entries, {}
	joint_entries = [entry for entry in entries if is_paired_production_entry(entry)]
	line_totals: dict[str, dict] = {}
	for fact in get_item_bom_quality_facts(joint_entries, is_rework=is_rework):
		if (bom_no and fact.get("bom_no") != bom_no) or (fg_item and fact.get("item_code") != fg_item):
			continue
		line = {
			"total_qty": flt(fact.get("total_qty")),
			"quality_qty": flt(fact.get("quality_qty")),
			"reason_totals": fact.get("reason_totals") or {},
		}
		line_totals[fact["parent"]] = merge_aggregates([line_totals.get(fact["parent"], {}), line])
	kept = [
		entry
		for entry in entries
		if entry.get("name") in line_totals or not is_paired_production_entry(entry)
	]
	return kept, line_totals


def limit_breakup_rows_to_lines(breakup_rows: list[dict], line_totals: dict[str, dict]) -> list[dict]:
	"""Replace each `line_totals` joint entry's breakup reason rows with its matching lines' reasons."""
	rows = [row for row in breakup_rows if row.get("parent") not in line_totals]
	rows.extend(
		{"parent": parent, "rejection_reason": reason, "qty": qty}
		for parent, line in line_totals.items()
		for reason, qty in line["reason_totals"].items()
	)
	return rows


def get_item_bom_quality_hotspot_rows(
	filters: dict,
	*,
	is_rework: bool,
	quantity_field: str,
	rate_field: str,
	timeout_guard: Any,
) -> list[dict]:
	"""Aggregate item/BOM quality facts for the rejection and rework hotspot reports."""
	stock_entry_filters = build_stock_entry_filters(
		filters,
		filter_keys=(
			"custom_pea_workstation",
			"custom_pea_shift",
			"custom_pea_operator",
			"custom_pea_operation",
			"bom_no",
		),
	)
	requested_bom = filters.get("bom_no")
	agg: dict[tuple[str, str], dict] = {}
	for entries in iter_stock_entries_in_chunks(
		stock_entry_filters,
		[
			"name",
			"fg_completed_qty",
			"custom_pea_rejection_qty",
			"custom_pea_rework_qty",
			"bom_no",
			"custom_pea_lh_bom",
			"custom_pea_lh_gross_qty",
			"custom_pea_rh_bom",
			"custom_pea_rh_gross_qty",
		],
	):
		timeout_guard()
		for fact in get_item_bom_quality_facts(entries, is_rework=is_rework):
			if requested_bom and fact.get("bom_no") != requested_bom:
				continue
			group = (fact.get("item_code") or _("Unknown"), fact.get("bom_no") or "")
			row = agg.setdefault(
				group,
				{"entries": set(), "total_qty": 0.0, "quality_qty": 0.0, "reason_totals": {}},
			)
			row["entries"].add(fact.get("parent"))
			row["total_qty"] += flt(fact.get("total_qty") or 0)
			row["quality_qty"] += flt(fact.get("quality_qty") or 0)
			for reason, qty in (fact.get("reason_totals") or {}).items():
				row["reason_totals"][reason] = flt(row["reason_totals"].get(reason) or 0) + flt(qty)

	if not agg:
		return []

	def _hotspot_metrics(values: dict) -> dict:
		total_qty = flt(values["total_qty"])
		quality_qty = flt(values["quality_qty"])
		reasons = values.get("reason_totals") or {}
		dominant_reason = ""
		if reasons:
			reason, qty = sorted(reasons.items(), key=lambda item: (-flt(item[1]), item[0]))[0]
			dominant_reason = f"{reason} ({format_numeric_summary(qty)})"
		return {
			"entries": len(values["entries"]),
			"total_qty": total_qty,
			quantity_field: quality_qty,
			rate_field: safe_ratio(quality_qty, total_qty, PERCENT_SCALE),
			"dominant_reason": dominant_reason,
		}

	rows = [
		{"item_code": item_code, "bom_no": bom_no, **_hotspot_metrics(values)}
		for (item_code, bom_no), values in agg.items()
	]
	rows.sort(key=lambda row: (-flt(row[quantity_field]), row["item_code"], row["bom_no"] or ""))
	# One Stock Entry can sit in several rows (joint outputs), so the Overall counts the union of entries.
	return [
		*rows,
		build_overall_row("item_code", bom_no="", **_hotspot_metrics(merge_aggregates(agg.values()))),
	]


QUALITY_REPORT_FILTER_KEYS: tuple[str, ...] = (
	"custom_pea_workstation",
	"custom_pea_shift",
	"custom_pea_operator",
	"bom_no",
)
_TIME_GRAINS: frozenset[str] = frozenset({"Daily", "Weekly", "Monthly"})
_DEFAULT_TOP_N_REASONS: int = 10
_MAX_TOP_N_REASONS: int = 20
# Bars that fit before Frappe truncates the labels, on v16 at a 1280px screen: full periods, then
# the last two parts ("11-01", or "26-11" for a month).
_MAX_FULL_PERIOD_LABELS: int = 7
_MAX_TWO_PART_PERIOD_LABELS: int = 15
# Bars whose names stay recognisable on a chart; the tables list everything.
_MAX_CHART_WORKSTATIONS: int = 8
_MAX_CHART_ITEMS: int = 5
_MAX_CHART_REASONS: int = 5
# v16 gives each long name its own row; v15 ignores these keys and draws upright bars.
_LONG_NAME_BAR_OPTIONS: dict[str, int] = {"horizontal": 1, "labelWidth": 240}


def get_total_produced_qty(entry: dict, entry_metrics: dict) -> float:
	"""Header `fg_completed_qty`, else the child-row good plus rejected quantity."""
	total_qty = flt(entry.get("fg_completed_qty") or 0)
	if total_qty <= 0:
		total_qty = flt(entry_metrics.get("good_qty") or 0) + flt(
			entry_metrics.get("total_rejected_qty") or 0
		)
	return total_qty


def get_entry_total_and_quality_qty(
	entry: dict,
	entry_metrics: dict,
	line_totals: dict[str, dict],
	*,
	is_rework: bool,
	header_fallback: bool = False,
) -> tuple[float, float]:
	"""Return (total_qty, rejection or rework qty) for one entry, narrowed to matching joint lines.

	`header_fallback` (rejection PPM only) reads the header rejection qty when no breakup rows exist.
	"""
	if line := line_totals.get(entry.get("name")):
		return line["total_qty"], line["quality_qty"]
	total_qty = get_total_produced_qty(entry, entry_metrics)
	if is_rework:
		quality_qty = flt(entry.get("custom_pea_rework_qty") or entry_metrics.get("rework_qty") or 0)
	elif header_fallback and flt(entry_metrics.get("total_rejected_qty") or 0) <= 0:
		header_qty = entry.get("custom_pea_rejection_qty")
		quality_qty = flt(
			header_qty if header_qty not in (None, "") else entry_metrics.get("rejection_qty") or 0
		)
	else:
		quality_qty = flt(entry_metrics.get("rejection_qty") or 0)
	return total_qty, quality_qty


def normalize_time_grain(value: str | None) -> str:
	time_grain = (value or "Daily").title()
	return time_grain if time_grain in _TIME_GRAINS else "Daily"


def get_period_key(production_date: datetime.date, time_grain: str) -> tuple[datetime.date, str]:
	if time_grain == "Weekly":
		period_start = production_date - datetime.timedelta(days=production_date.weekday())
		period_end = period_start + datetime.timedelta(days=6)
		return period_start, _("{0} to {1}").format(period_start.isoformat(), period_end.isoformat())
	if time_grain == "Monthly":
		period_start = production_date.replace(day=1)
		return period_start, period_start.strftime("%Y-%m")
	return production_date, production_date.isoformat()


def normalize_top_n_reasons(value: Any) -> int:
	try:
		top_n = int(value) if value is not None else _DEFAULT_TOP_N_REASONS
	except (TypeError, ValueError):
		return _DEFAULT_TOP_N_REASONS
	return min(max(top_n, 1), _MAX_TOP_N_REASONS)


def get_period_labels(periods: list[str]) -> list[str]:
	"""Shorten ISO dates, months and "start to end" weeks (shown by start date) to fit their bars."""
	starts = [period.split(" ")[0] for period in periods]
	if len(starts) <= _MAX_FULL_PERIOD_LABELS:
		return starts
	if len(starts) <= _MAX_TWO_PART_PERIOD_LABELS:
		return [start[-5:] for start in starts]
	# shortcut: two digits fit about 36 bars; for longer daily ranges use the Trend reports' Weekly or Monthly grain.
	return [start[-2:] for start in starts]


def get_visible_rows(columns: list[dict], rows: list[dict]) -> list[dict]:
	"""Rows to chart when a report has Link columns: Frappe hides table rows by User Permission, not chart data."""
	return get_filtered_data("Shift", columns, rows, frappe.session.user)


def build_chart(labels: list[str], series: list[tuple[str, list[float]]], **options: Any) -> dict:
	"""Bar chart of (name, values) series; `options` add or replace chart keys."""
	return {
		"data": {
			"labels": labels,
			"datasets": [{"name": name, "values": values} for name, values in series],
		},
		"type": "bar",
		"fieldtype": "Float",
		"height": 280,
		"axisOptions": {"xAxisMode": "tick", "xIsSeries": 1},
		**options,
	}


def get_top_items_chart(rows: list[dict], quantity_field: str, title: str) -> dict | None:
	"""Items with the most quantity, each added up over its rows (BOMs or rework pools)."""
	totals: defaultdict[str, float] = defaultdict(float)
	for row in rows:
		if not row.get("is_overall"):
			totals[row["item_code"]] += flt(row.get(quantity_field))
	top = sorted(
		((item, qty) for item, qty in totals.items() if qty > 0), key=lambda total: (-total[1], total[0])
	)[:_MAX_CHART_ITEMS]
	if not top:
		return None
	return build_chart(
		[item for item, _qty in top],
		[(title, [qty for _item, qty in top])],
		title=title,
		barOptions=_LONG_NAME_BAR_OPTIONS,
	)


def get_lowest_workstations_chart(
	rows: list[dict], rate_field: str, standard_spm_field: str, title: str
) -> dict | None:
	"""Workstations with the lowest rate. Without a Standard SPM the rate reads 0 but means unknown, so skip."""
	lowest = sorted(
		(row for row in rows if not row.get("is_overall") and flt(row[standard_spm_field]) > 0),
		key=lambda row: (flt(row[rate_field]), row["workstation"]),
	)[:_MAX_CHART_WORKSTATIONS]
	if not lowest:
		return None
	return build_chart(
		[row["workstation"] for row in lowest],
		[(title, [flt(row[rate_field]) for row in lowest])],
		title=title,
		fieldtype="Percent",
		barOptions=_LONG_NAME_BAR_OPTIONS,
	)


def get_ppm_bar_chart(rows: list[dict], label_field: str, quantity_field: str, title: str) -> dict | None:
	"""PPM bars per period; PPM because Frappe rounds axis numbers, so a 0.03 % rate would read 0."""
	if not rows:
		return None
	return build_chart(
		get_period_labels([row[label_field] for row in rows]),
		[(title, [safe_ratio(row[quantity_field], row["total_qty"], PPM_MULTIPLIER) for row in rows])],
		title=title,
	)


def get_bar_line_chart(
	rows: list[dict],
	label_field: str,
	bar: tuple[str, str],
	line: tuple[str, str],
) -> dict | None:
	"""Mixed bar+line chart of percentages; `bar` and `line` are (fieldname, label) pairs on one y-axis."""
	if not rows:
		return None
	return {
		"data": {
			"labels": [row[label_field] for row in rows],
			"datasets": [
				{"name": label, "values": [flt(row[field]) for row in rows], "chartType": chart_type}
				for (field, label), chart_type in ((bar, "bar"), (line, "line"))
			],
		},
		"type": "axis-mixed",
		"fieldtype": "Percent",
		"height": 280,
		"axisOptions": {"xAxisMode": "tick", "xIsSeries": 1},
	}


def get_quality_ppm_rows(filters: dict, *, is_rework: bool, quantity_field: str) -> list[dict]:
	"""Daily PPM rows for the rejection and rework PPM reports."""
	aggregates: dict = {}
	has_entries = False
	for entries in iter_stock_entries_in_chunks(
		build_stock_entry_filters(filters, filter_keys=QUALITY_REPORT_FILTER_KEYS),
		[
			"name",
			"posting_date",
			"fg_completed_qty",
			"custom_pea_rejection_qty",
			*(["custom_pea_rework_qty"] if is_rework else []),
		],
		order_by="posting_date asc, name asc",
	):
		entries, line_totals = select_filtered_output_lines(entries, filters, is_rework=is_rework)
		has_entries = True
		entry_names = [entry.get("name") for entry in entries if entry.get("name")]
		parent_quantity_metrics = get_parent_quantity_metrics(entry_names, include_rework=is_rework)
		for entry in entries:
			if not entry.get("production_date"):
				continue
			production_date = getdate(entry.get("production_date"))
			total_qty, quality_qty = get_entry_total_and_quality_qty(
				entry,
				parent_quantity_metrics.get(entry.get("name") or "", {}),
				line_totals,
				is_rework=is_rework,
				header_fallback=not is_rework,
			)
			aggregate = aggregates.setdefault(
				production_date,
				{"date": production_date.isoformat(), "entries": 0, "total_qty": 0.0, quantity_field: 0.0},
			)
			aggregate["entries"] += 1
			aggregate["total_qty"] += total_qty
			aggregate[quantity_field] += quality_qty

	if not has_entries:
		return []

	rows = []
	for key_date in sorted(aggregates):
		aggregate = aggregates[key_date]
		total_qty = flt(aggregate["total_qty"])
		quality_qty = flt(aggregate[quantity_field])
		rows.append(
			{
				"date": aggregate["date"],
				"entries": aggregate["entries"],
				"total_qty": total_qty,
				quantity_field: quality_qty,
				"ppm": safe_ratio(quality_qty, total_qty, PPM_MULTIPLIER),
			}
		)
	return rows


def get_quality_trend_rows(
	filters: dict,
	*,
	is_rework: bool,
	quantity_field: str,
	rate_field: str,
) -> list[dict]:
	"""Period rows for the rejection and rework trend reports.

	Rejection adds `ok_qty`; rework adds the non-rework rejection qty beside it.
	"""
	time_grain = normalize_time_grain(filters.get("time_grain"))
	aggregates: dict[datetime.date, dict] = {}
	has_entries = False
	for entries in iter_stock_entries_in_chunks(
		build_stock_entry_filters(filters, filter_keys=QUALITY_REPORT_FILTER_KEYS),
		["name", "posting_date", "fg_completed_qty", *(["custom_pea_rework_qty"] if is_rework else [])],
		order_by="posting_date asc, name asc",
	):
		entries, line_totals = select_filtered_output_lines(entries, filters, is_rework=is_rework)
		rejection_line_totals = (
			select_filtered_output_lines(entries, filters, is_rework=False)[1] if is_rework else {}
		)
		has_entries = True
		entry_names = [entry.get("name") for entry in entries if entry.get("name")]
		parent_quantity_metrics = get_parent_quantity_metrics(entry_names, include_rework=is_rework)
		for entry in entries:
			if not entry.get("production_date"):
				continue
			entry_name = entry.get("name")
			entry_metrics = parent_quantity_metrics.get(entry_name or "", {})
			total_qty, quality_qty = get_entry_total_and_quality_qty(
				entry, entry_metrics, line_totals, is_rework=is_rework
			)
			non_rework_rejection_qty = 0.0
			if is_rework:
				non_rework_rejection_qty = flt(entry_metrics.get("rejection_qty") or 0)
				if entry_name in line_totals:
					non_rework_rejection_qty = rejection_line_totals.get(entry_name, {}).get("quality_qty", 0)
			key_date, period_label = get_period_key(getdate(entry.get("production_date")), time_grain)
			aggregate = aggregates.setdefault(
				key_date,
				{
					"period": period_label,
					"entries": 0,
					"total_qty": 0.0,
					quantity_field: 0.0,
					**({"non_rework_rejection_qty": 0.0} if is_rework else {}),
				},
			)
			aggregate["entries"] += 1
			aggregate["total_qty"] += total_qty
			aggregate[quantity_field] += quality_qty
			if is_rework:
				aggregate["non_rework_rejection_qty"] += non_rework_rejection_qty

	if not has_entries:
		return []

	rows = []
	for key_date in sorted(aggregates):
		aggregate = aggregates[key_date]
		total_qty = flt(aggregate["total_qty"])
		quality_qty = flt(aggregate[quantity_field])
		row = {
			"period": aggregate["period"],
			"entries": aggregate["entries"],
			"total_qty": total_qty,
			quantity_field: quality_qty,
		}
		if is_rework:
			row["non_rework_rejection_qty"] = flt(aggregate["non_rework_rejection_qty"])
		else:
			row["ok_qty"] = flt(total_qty - quality_qty)
		row[rate_field] = safe_ratio(quality_qty, total_qty, PERCENT_SCALE)
		rows.append(row)
	return rows


def get_reason_pareto_rows(
	filters: dict,
	*,
	is_rework: bool,
	quantity_field: str,
	pct_field: str,
) -> list[dict]:
	"""Ranked reason rows with cumulative % for the rejection and rework Pareto reports."""
	has_entries = False
	reason_totals: dict[str, float] = {}
	entry_sets: dict[str, set[str]] = {}
	shift_sets: dict[str, set[str]] = {}
	total_qty = 0.0

	for entry_rows in iter_stock_entries_in_chunks(
		build_stock_entry_filters(filters, filter_keys=QUALITY_REPORT_FILTER_KEYS),
		["name", "custom_pea_shift"],
	):
		entry_rows, line_totals = select_filtered_output_lines(entry_rows, filters, is_rework=is_rework)
		has_entries = True
		entry_names = [row.get("name") for row in entry_rows if row.get("name")]
		if not entry_names:
			continue
		shift_by_entry = {
			row.get("name"): row.get("custom_pea_shift") for row in entry_rows if row.get("name")
		}
		breakup_rows = limit_breakup_rows_to_lines(
			get_parent_breakup_reason_rows(entry_names, is_rework=is_rework), line_totals
		)
		for row in breakup_rows:
			reason = row.get("rejection_reason")
			qty = flt(row.get("qty") or 0)
			parent = row.get("parent")
			if not reason or qty <= 0 or not parent:
				continue
			total_qty += qty
			reason_totals[reason] = flt(reason_totals.get(reason) or 0) + qty
			entry_sets.setdefault(reason, set()).add(parent)
			shift_name = shift_by_entry.get(parent)
			if shift_name:
				shift_sets.setdefault(reason, set()).add(shift_name)

	if not has_entries or total_qty <= 0:
		return []

	sorted_reasons = sorted(reason_totals.items(), key=lambda row: (-flt(row[1]), row[0]))
	rows = []
	cumulative = 0.0
	for index, (reason, qty) in enumerate(sorted_reasons, start=1):
		reason_pct = flt((qty / total_qty) * 100)
		cumulative = flt(cumulative + reason_pct)
		if index == len(sorted_reasons):
			cumulative = 100.0
		rows.append(
			{
				"rank": index,
				"rejection_reason": reason,
				quantity_field: flt(qty),
				pct_field: reason_pct,
				"cumulative_pct": cumulative,
				"entries": len(entry_sets.get(reason, set())),
				"shifts": len(shift_sets.get(reason, set())),
			}
		)
	return rows


def reason_matrix_fieldname(index: int) -> str:
	# Positional, not derived from the reason text: distinct reasons can slug to the same name.
	return f"reason_{index + 1}"


def get_reason_matrix_columns(reason_order: list[str], total_field: str, total_label: str) -> list[dict]:
	columns = [
		{"label": _("Workstation"), "fieldname": "workstation", "fieldtype": "Data", "width": 220},
		{"label": _("Entries"), "fieldname": "entries", "fieldtype": "Int", "width": 90},
		{"label": total_label, "fieldname": total_field, "fieldtype": "Float", "width": 150},
	]
	columns.extend(
		{"label": _(reason), "fieldname": reason_matrix_fieldname(index), "fieldtype": "Float", "width": 130}
		for index, reason in enumerate(reason_order)
	)
	return apply_system_precision(columns)


def get_reason_matrix_rows(
	filters: dict,
	top_n: int,
	*,
	is_rework: bool,
	total_field: str,
) -> tuple[list[dict], list[str]]:
	reason_totals: dict[str, float] = {}
	matrix: dict[str, dict[str, float]] = {}
	entry_sets: dict[str, set[str]] = {}
	has_entries = False
	for entry_rows in iter_stock_entries_in_chunks(
		build_stock_entry_filters(filters, filter_keys=QUALITY_REPORT_FILTER_KEYS),
		["name", "custom_pea_workstation"],
	):
		entry_rows, line_totals = select_filtered_output_lines(entry_rows, filters, is_rework=is_rework)
		has_entries = True
		entry_names = [row.get("name") for row in entry_rows if row.get("name")]
		if not entry_names:
			continue
		workstation_by_entry = {
			row.get("name"): row.get("custom_pea_workstation") or _("Unassigned")
			for row in entry_rows
			if row.get("name")
		}
		breakup_rows = limit_breakup_rows_to_lines(
			get_parent_breakup_reason_rows(entry_names, is_rework=is_rework), line_totals
		)
		for row in breakup_rows:
			parent = row.get("parent")
			reason = row.get("rejection_reason")
			qty = flt(row.get("qty") or 0)
			if not parent or not reason or qty <= 0:
				continue
			workstation = workstation_by_entry.get(parent, _("Unassigned"))
			reason_totals[reason] = flt(reason_totals.get(reason) or 0) + qty
			matrix.setdefault(workstation, {})
			matrix[workstation][reason] = flt(matrix[workstation].get(reason) or 0) + qty
			entry_sets.setdefault(workstation, set()).add(parent)

	if not has_entries or not reason_totals:
		return [], []

	reason_order = [
		reason
		for reason, _qty in sorted(reason_totals.items(), key=lambda item: (-flt(item[1]), item[0]))[:top_n]
	]
	rows: list[dict] = []
	for workstation in sorted(matrix.keys()):
		reason_map = matrix[workstation]
		row = {
			"workstation": workstation,
			"entries": len(entry_sets.get(workstation, set())),
			total_field: flt(sum(reason_map.values())),
		}
		for index, reason in enumerate(reason_order):
			row[reason_matrix_fieldname(index)] = flt(reason_map.get(reason) or 0)
		rows.append(row)
	return rows, reason_order


def _get_reason_matrix_chart(
	rows: list[dict], reason_order: list[str], total_field: str, total_label: str
) -> dict | None:
	"""Workstations with the most quantity, each split into its top reasons and the rest."""
	if not rows:
		return None
	top = sorted(rows, key=lambda row: (-flt(row[total_field]), row["workstation"]))[:_MAX_CHART_WORKSTATIONS]
	series = [
		(_(reason), [flt(row[reason_matrix_fieldname(index)]) for row in top])
		for index, reason in enumerate(reason_order[:_MAX_CHART_REASONS])
	]
	precision = get_report_float_precision()
	other = [
		flt(flt(row[total_field]) - sum(values[index] for _reason, values in series), precision)
		for index, row in enumerate(top)
	]
	if any(other):
		series.append((_("Other Reasons"), other))
	return build_chart(
		[row["workstation"] for row in top],
		series,
		title=total_label,
		barOptions={**_LONG_NAME_BAR_OPTIONS, "stacked": 1},
	)


def get_reason_matrix_report(
	filters: dict,
	*,
	is_rework: bool,
	total_field: str,
	total_label: str,
) -> tuple[list[dict], list[dict], None, dict | None]:
	"""Columns, rows (with the summed Overall row) and chart for the workstation reason matrices."""
	rows, reason_order = get_reason_matrix_rows(
		filters,
		normalize_top_n_reasons(filters.get("top_n_reasons")),
		is_rework=is_rework,
		total_field=total_field,
	)
	columns = get_reason_matrix_columns(reason_order, total_field, total_label)
	chart = _get_reason_matrix_chart(rows, reason_order, total_field, total_label)
	if rows:
		sum_fields = ("entries", total_field, *[reason_matrix_fieldname(i) for i in range(len(reason_order))])
		rows = [*rows, build_summed_overall_row(rows, "workstation", sum_fields)]
	return columns, rows, None, chart


def get_operator_quality_rows(
	filters: dict,
	*,
	is_rework: bool,
	quantity_field: str,
	rate_field: str,
) -> list[dict]:
	"""Per-operator rows for the rejection and rework operator performance reports."""

	def _empty_agg() -> dict:
		return {
			"entries": 0,
			"total_qty": 0.0,
			quantity_field: 0.0,
			"total_strokes": 0.0,
			"production_mins": 0.0,
			"reason_totals": {},
		}

	def _build_row(operator: str, agg: dict) -> dict:
		total_qty = flt(agg["total_qty"])
		quality_qty = flt(agg[quantity_field])
		top_reasons = sorted(agg["reason_totals"].items(), key=lambda item: (-flt(item[1]), item[0]))[:3]
		return {
			"operator": operator,
			"entries": int(agg["entries"]),
			"total_qty": total_qty,
			quantity_field: quality_qty,
			rate_field: safe_ratio(quality_qty, total_qty, PERCENT_SCALE),
			"top_3_reasons": ", ".join(
				f"{reason} ({format_numeric_summary(qty)})" for reason, qty in top_reasons
			),
			# Effective SPM: total strokes over total production time (ADR 0010).
			"actual_spm": safe_ratio(agg["total_strokes"], agg["production_mins"]),
		}

	agg_by_operator: dict[str, dict] = {}
	has_entries = False
	for entries in iter_stock_entries_in_chunks(
		build_stock_entry_filters(filters, filter_keys=(*QUALITY_REPORT_FILTER_KEYS, "custom_pea_operation")),
		[
			"name",
			"custom_pea_operator",
			"fg_completed_qty",
			"custom_pea_rejection_qty",
			"custom_pea_rework_qty",
			"custom_pea_total_strokes",
			"custom_pea_production_time_mins",
			"custom_pea_actual_duration_mins",
			"custom_pea_actual_start_date",
			"custom_pea_actual_end_date",
		],
	):
		entries, line_totals = select_filtered_output_lines(entries, filters, is_rework=is_rework)
		entry_names = [entry.get("name") for entry in entries if entry.get("name")]
		if not entry_names:
			continue
		has_entries = True
		parent_quantity_metrics = get_parent_quantity_metrics(entry_names, include_rework=is_rework)
		breakup_rows = limit_breakup_rows_to_lines(
			get_parent_breakup_reason_rows(entry_names, is_rework=is_rework), line_totals
		)
		for entry in entries:
			total_qty, quality_qty = get_entry_total_and_quality_qty(
				entry,
				parent_quantity_metrics.get(entry.get("name") or "", {}),
				line_totals,
				is_rework=is_rework,
			)
			agg = agg_by_operator.setdefault(
				entry.get("custom_pea_operator") or _("Unassigned"), _empty_agg()
			)
			agg["entries"] += 1
			agg["total_qty"] += total_qty
			agg[quantity_field] += quality_qty
			agg["total_strokes"] += get_entry_total_strokes(entry)[0]
			agg["production_mins"] += get_entry_production_minutes(entry)

		operator_by_entry = {
			entry.get("name"): (entry.get("custom_pea_operator") or _("Unassigned"))
			for entry in entries
			if entry.get("name")
		}
		for row in breakup_rows:
			parent = row.get("parent")
			reason = row.get("rejection_reason")
			qty = flt(row.get("qty") or 0)
			if not parent or not reason or qty <= 0:
				continue
			operator = operator_by_entry.get(parent, _("Unassigned"))
			reason_totals = agg_by_operator.setdefault(operator, _empty_agg())["reason_totals"]
			reason_totals[reason] = flt(reason_totals.get(reason) or 0) + qty

	if not has_entries:
		return []

	rows = [_build_row(operator, agg_by_operator[operator]) for operator in sorted(agg_by_operator)]
	overall = _build_row("", merge_aggregates(agg_by_operator.values()))
	overall.pop("operator")
	return [*rows, build_overall_row("operator", **overall)]


def _get_joint_output_item_map(stock_entry_names: list[str]) -> dict[tuple[str, str], str]:
	if not stock_entry_names:
		return {}
	stock_entry_detail = DocType("Stock Entry Detail")
	rows = (
		frappe.qb.from_(stock_entry_detail)
		.select(
			stock_entry_detail.parent,
			stock_entry_detail.custom_pea_joint_output_side,
			stock_entry_detail.item_code,
		)
		.where(stock_entry_detail.parent.isin(stock_entry_names))
		.where(stock_entry_detail.custom_pea_joint_output_side.isin(tuple(_JOINT_OUTPUT_SIDES)))
		.where(_get_non_scrap_item_criterion(stock_entry_detail))
	).run(as_dict=True)
	return {
		(row.get("parent"), row.get("custom_pea_joint_output_side")): row.get("item_code")
		for row in rows
		if row.get("parent") and row.get("custom_pea_joint_output_side") and row.get("item_code")
	}


def _get_good_output_criterion(stock_entry_detail: Table) -> Criterion:
	return (
		(stock_entry_detail.is_finished_item == 1)
		& (
			stock_entry_detail.custom_pea_is_rejection_item.isnull()
			| (stock_entry_detail.custom_pea_is_rejection_item == 0)
		)
		& _get_non_scrap_item_criterion(stock_entry_detail)
	)


def is_good_output_row(row: Any) -> bool:
	"""Return whether a Stock Entry Detail row represents finished good output."""
	# Keep this in-memory predicate aligned with _get_good_output_criterion().
	return (
		bool(row.get("is_finished_item"))
		and not row.get("custom_pea_is_rejection_item")
		and _is_non_scrap_row(row)
	)


def _is_non_scrap_row(row: Any) -> bool:
	return (
		not row.get("is_scrap_item")
		and not row.get("is_legacy_scrap_item")
		and row.get("type") != "Scrap"
		and row.get("secondary_item_type") != "Scrap"
	)


def _get_non_scrap_item_criterion(stock_entry_detail: Table) -> Criterion:
	meta = frappe.get_meta("Stock Entry Detail", cached=True)
	criterion = stock_entry_detail.name.isnotnull()
	if meta.has_field("is_scrap_item"):
		criterion &= stock_entry_detail.is_scrap_item.isnull() | (stock_entry_detail.is_scrap_item == 0)
	if meta.has_field("type"):
		criterion &= stock_entry_detail.type.isnull() | (stock_entry_detail.type != "Scrap")
	if meta.has_field("secondary_item_type"):
		criterion &= stock_entry_detail.secondary_item_type.isnull() | (
			stock_entry_detail.secondary_item_type != "Scrap"
		)
	if meta.has_field("is_legacy_scrap_item"):
		criterion &= stock_entry_detail.is_legacy_scrap_item.isnull() | (
			stock_entry_detail.is_legacy_scrap_item == 0
		)
	return criterion


def get_parent_loss_metrics(stock_entry_names: list[str]) -> dict[str, dict[str, float]]:
	"""Return setup and non-setup loss minutes keyed by Stock Entry name."""
	if not stock_entry_names:
		return {}

	parent_metrics: dict[str, dict[str, float]] = {
		name: {"setup_mins": 0.0, "loss_mins": 0.0} for name in stock_entry_names
	}
	loss_rows = get_report_rows(
		"Loss Entry",
		filters={"parenttype": "Stock Entry", "parent": ["in", stock_entry_names]},
		fields=["parent", "downtime_reason", "start_time", "end_time"],
	)
	for row in loss_rows:
		parent = row.get("parent")
		if not parent:
			continue
		duration_mins = get_loss_duration_minutes(row.get("start_time"), row.get("end_time"))
		if duration_mins <= 0:
			continue
		parent_metrics.setdefault(parent, {"setup_mins": 0.0, "loss_mins": 0.0})
		if row.get("downtime_reason") == SETUP_TIME_REASON:
			parent_metrics[parent]["setup_mins"] = parent_metrics[parent]["setup_mins"] + duration_mins
		else:
			parent_metrics[parent]["loss_mins"] = parent_metrics[parent]["loss_mins"] + duration_mins
	return parent_metrics


def get_duration_minutes(start_value, end_value) -> float:
	if not start_value or not end_value:
		return 0
	start_dt = get_datetime(start_value)
	end_dt = get_datetime(end_value)
	if not isinstance(start_dt, datetime.datetime) or not isinstance(end_dt, datetime.datetime):
		return 0
	duration = (end_dt - start_dt).total_seconds() / 60
	return flt(duration if duration > 0 else 0)


def get_entry_total_strokes(
	entry: dict,
	rejection_qty_map: dict[str, float] | None = None,
) -> tuple[float, float]:
	"""Return (total_strokes, rejection_qty) for one stock entry row."""
	entry_name = entry.get("name")
	rejection_qty = 0.0
	if entry_name and rejection_qty_map is not None:
		rejection_qty = flt(rejection_qty_map.get(entry_name) or 0)

	return flt(entry.get("custom_pea_total_strokes") or 0), rejection_qty


def get_entry_production_minutes(entry: dict) -> float:
	"""Return the stored custom_pea_production_time_mins (Frappe stores an unset Float as 0)."""
	return flt(max(flt(entry.get("custom_pea_production_time_mins")), 0))


def get_entry_raw_duration_minutes(entry: dict) -> float:
	"""Return wall-clock duration minutes from stored field or start/end fallback."""
	duration_mins = flt(entry.get("custom_pea_actual_duration_mins") or 0)
	if duration_mins > 0:
		return duration_mins
	return get_duration_minutes(
		entry.get("custom_pea_actual_start_date"),
		entry.get("custom_pea_actual_end_date"),
	)


def format_numeric_summary(value: float) -> str:
	"""Format a number for human-readable inline display in report text (e.g. dominant reason qty)."""
	return frappe.format_value(
		value,
		df={"fieldtype": "Float", "precision": get_report_float_precision()},
	)


def sum_rows(rows: list[dict], fieldnames: Sequence[str]) -> dict[str, float]:
	"""Per-field sums over report rows; the bases an Overall Row recomputes its ratios from.
	Integer columns (Entries, counts) stay integers."""
	return {
		fieldname: sum(
			value if isinstance(value, int) else flt(value) for value in (row.get(fieldname) for row in rows)
		)
		for fieldname in fieldnames
	}


def safe_ratio(numerator: float, denominator: float, scale: float = 1) -> float:
	return flt(numerator / denominator * scale) if denominator > 0 else 0


def merge_aggregates(aggregates: Iterable[dict]) -> dict:
	"""Combine group aggregates for an Overall Row: numbers add, {key: number} maps add per key,
	sets union."""
	merged: dict = {}
	for agg in aggregates:
		for key, value in agg.items():
			if isinstance(value, set):
				merged[key] = merged.get(key, set()) | value
			elif isinstance(value, dict):
				target = merged.setdefault(key, {})
				for inner_key, inner_value in value.items():
					target[inner_key] = flt(target.get(inner_key)) + flt(inner_value)
			else:
				merged[key] = merged.get(key, 0) + value
	return merged


def build_summed_overall_row(
	rows: list[dict], label_field: str, sum_fields: Sequence[str], **extra: Any
) -> dict:
	"""Overall Row for reports whose columns are all additive (or recomputed via `extra`)."""
	return build_overall_row(label_field, **sum_rows(rows, sum_fields), **extra)


def build_rate_overall_row(
	rows: list[dict],
	label_field: str,
	sum_fields: Sequence[str],
	*,
	rate_field: str,
	numerator_field: str,
	scale: float,
) -> dict:
	"""Overall Row for quality reports: sum the bases, recompute one rate as numerator ÷ total_qty."""
	totals = sum_rows(rows, sum_fields)
	rate = safe_ratio(totals[numerator_field], totals["total_qty"], scale)
	return build_overall_row(label_field, **totals, **{rate_field: rate})


def build_overall_row(label_field: str, **values: Any) -> dict:
	"""The bold, translatable "Overall" row that closes a report (ADR 0010, CONTEXT.md: Overall Row)."""
	return {
		label_field: _("Overall"),
		"bold": 1,
		"is_overall": 1,
		"overall_label_field": label_field,
		**values,
	}


def apply_system_precision(columns: list[dict]) -> list[dict]:
	precision = get_report_float_precision()
	for column in columns:
		if column.get("fieldtype") in {"Float", "Percent"}:
			column["precision"] = precision
	return columns


@frappe.request_cache
def get_report_float_precision() -> int:
	return get_system_float_precision()


def new_efficiency_aggregates() -> defaultdict:
	return defaultdict(
		lambda: {
			"entries": 0,
			"good_qty": 0.0,
			"rejection_qty": 0.0,
			"rework_qty": 0.0,
			"total_units": 0.0,
			"total_strokes": 0.0,
			"duration_mins": 0.0,
			"standard_spm_weighted_sum": 0.0,
			"standard_spm_weight_mins": 0.0,
			"actual_spm_sum": 0.0,
		}
	)


def accumulate_efficiency_aggregate(
	aggregates: defaultdict,
	entry: dict,
	group_field: str,
	group_label_default: str | None = None,
) -> None:
	group_value = entry.get(group_field) or group_label_default or _("Unassigned")
	good_qty = flt(entry.get("_good_qty") or 0)
	rejection_qty = flt(entry.get("_rejection_qty") or 0)
	rework_qty = flt(entry.get("_rework_qty") or 0)
	total_units = good_qty + rejection_qty + rework_qty  # = fg_completed_qty
	total_strokes = flt(entry.get("_total_strokes") or 0)
	production_time_mins = entry.get("_production_time_mins")
	duration_mins = flt(
		production_time_mins if production_time_mins is not None else (entry.get("_duration_mins") or 0),
	)
	standard_spm = flt(entry.get("custom_pea_standard_spm") or 0)

	agg = aggregates[group_value]
	agg["entries"] += 1
	agg["good_qty"] += good_qty
	agg["rejection_qty"] += rejection_qty
	agg["rework_qty"] += rework_qty
	agg["total_units"] += total_units
	agg["total_strokes"] += total_strokes
	agg["duration_mins"] += duration_mins
	agg["actual_spm_sum"] += flt(entry.get("custom_pea_actual_spm") or 0)
	if standard_spm > 0 and duration_mins > 0:
		agg["standard_spm_weighted_sum"] += standard_spm * duration_mins
		agg["standard_spm_weight_mins"] += duration_mins


def aggregate_efficiency_by_field(
	entries: list[dict],
	group_field: str,
	group_label_default: str | None = None,
) -> dict[str, dict]:
	aggregates = new_efficiency_aggregates()
	for entry in entries:
		accumulate_efficiency_aggregate(aggregates, entry, group_field, group_label_default)
	return aggregates


def build_efficiency_rows(
	aggregates: dict[str, dict],
	group_result_field: str,
	efficiency_result_field: str,
) -> list[dict]:
	rows = []
	for group_value, agg in sorted(aggregates.items()):
		entry_count = int(agg["entries"])
		duration_mins = flt(agg["duration_mins"])
		actual_spm = (agg["total_strokes"] / duration_mins) if duration_mins > 0 else 0
		standard_spm_weight_mins = flt(agg["standard_spm_weight_mins"])
		standard_spm = (
			flt(agg["standard_spm_weighted_sum"] / standard_spm_weight_mins)
			if standard_spm_weight_mins > 0
			else 0
		)
		if duration_mins <= 0 and entry_count:
			actual_spm = agg["actual_spm_sum"] / entry_count
		efficiency_pct = ((actual_spm / standard_spm) * 100) if standard_spm > 0 else 0
		rows.append(
			{
				group_result_field: group_value,
				"entries": entry_count,
				"good_qty": flt(agg["good_qty"]),
				"rejection_qty": flt(agg["rejection_qty"]),
				"rework_qty": flt(agg["rework_qty"]),
				"total_units": flt(agg["total_units"]),
				"actual_spm": actual_spm,
				"standard_spm": standard_spm,
				efficiency_result_field: efficiency_pct,
			}
		)
	return rows


def build_efficiency_rows_with_overall(
	aggregates: dict[str, dict],
	group_result_field: str,
	efficiency_result_field: str,
) -> list[dict]:
	"""Group rows plus an Overall Row built from the merged bases (ADR 0010).

	Actual SPM, weighted Standard SPM and efficiency % are recomputed from the summed strokes,
	production minutes and weighted-SPM bases, never averaged across rows.
	"""
	rows = build_efficiency_rows(aggregates, group_result_field, efficiency_result_field)
	if not rows:
		return rows
	merged = {
		field: sum(agg[field] for agg in aggregates.values()) for field in next(iter(aggregates.values()))
	}
	overall = build_efficiency_rows(
		{group_result_field: merged}, group_result_field, efficiency_result_field
	)[0]
	overall.pop(group_result_field)
	return [*rows, build_overall_row(group_result_field, **overall)]
