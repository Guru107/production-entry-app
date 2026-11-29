from __future__ import annotations

import datetime
from typing import Any

import frappe
from frappe import _
from frappe.exceptions import ValidationError
from frappe.model.document import Document
from frappe.model.meta import get_field_precision
from frappe.query_builder import DocType
from frappe.utils import flt, format_datetime, get_datetime, get_time
from pypika import Table
from pypika.terms import Criterion

from production_entry_app.production_entry_app.api_timeline import invalidate_timeline_cache_for_stock_entry
from production_entry_app.production_entry_app.doctype.rejection_breakup.rejection_breakup import (
	validate_rejection_breakup_row,
)
from production_entry_app.production_entry_app.doctype.shift.shift import invalidate_shift_summary_cache
from production_entry_app.production_entry_app.joint_production import (
	clear_inactive_joint_fields,
	is_paired_production,
	validate_and_apply_joint_production,
)
from production_entry_app.production_entry_app.report.report_utils import (
	get_entry_output_quantities,
	is_good_output_row,
	paired_repack_type_criterion,
)
from production_entry_app.production_entry_app.rework import (
	SECONDS_PER_HOUR,
	apply_rework_source_warehouse,
	validate_rework_submission,
)
from production_entry_app.production_entry_app.utils.alternative_items import (
	apply_direct_manufacture_alternative_flags,
	get_bom_alternative_allowed_items,
	get_bom_item_codes,
	get_bom_item_rows,
	should_skip_direct_manufacture_alternative_row,
)
from production_entry_app.production_entry_app.utils.alternative_items import (
	get_bom_secondary_item_codes as _get_bom_secondary_item_codes,
)
from production_entry_app.production_entry_app.utils.die_tool_counter import (
	get_counter_health,
	is_die_tool_enabled,
	resolve_die_tool_item_code,
	resolve_warning_threshold,
	update_counter_for_stock_entry,
)
from production_entry_app.production_entry_app.utils.die_tool_item import apply_bom_die_tool_item
from production_entry_app.production_entry_app.utils.loss_time import (
	build_interval_overlap_criterion,
	get_interval_minutes,
	get_interval_overlap,
	merge_intervals,
	resolve_time_interval_in_window,
)
from production_entry_app.production_entry_app.utils.rejection_warehouse import (
	get_rejected_warehouses,
	resolve_rejection_warehouse,
)
from production_entry_app.production_entry_app.utils.shift_time import (
	combine_date_time,
	get_shift_planned_end_datetime,
)
from production_entry_app.production_entry_app.utils.stock_entry_branch import stock_entry_has_branch_field
from production_entry_app.production_entry_app.utils.stock_entry_type_flags import (
	is_rework_stock_entry_type,
)
from production_entry_app.production_entry_app.utils.system_precision import (
	exceeds_one_unit,
	get_system_currency_precision,
	get_system_float_precision,
)

_DEFAULT_START_BUFFER_MINS: int = 60
_DEFAULT_END_BUFFER_MINS: int = 60
_MAX_BUFFER_MINS: int = 480
_ALLOWED_STOCK_ENTRY_SHIFT_STATUSES: tuple[str, ...] = ("Running", "Completed")
_REWORK_FIELDS: tuple[str, ...] = (
	"custom_pea_rework_type",
	"custom_pea_rework_workstation",
	"custom_pea_rework_operators",
	"custom_pea_rework_cost",
	"custom_pea_rework_date",
	"custom_pea_rework_responsibility",
	"custom_pea_rework_reinspection",
)
_SHIFT_GATED_SCALAR_FIELDS: tuple[str, ...] = (
	"custom_pea_planned_start_date",
	"custom_pea_planned_end_date",
	"custom_pea_actual_start_date",
	"custom_pea_actual_end_date",
	"custom_pea_actual_start_date_input",
	"custom_pea_actual_start_time_input",
	"custom_pea_actual_end_date_input",
	"custom_pea_actual_end_time_input",
	"custom_pea_workstation",
	"custom_pea_operator",
	"custom_pea_standard_spm",
	"custom_pea_rejection_qty",
	"custom_pea_rework_qty",
	"custom_pea_ok_qty",
	"custom_pea_total_strokes",
	"custom_pea_die_tool_item",
	"custom_pea_lh_rejection_qty",
	"custom_pea_rh_rejection_qty",
	"custom_pea_actual_duration_mins",
	"custom_pea_production_time_mins",
	"custom_pea_actual_spm",
	"custom_pea_cycle_time_sec",
	"custom_pea_operator_efficiency_pct",
	"custom_pea_metrics_note",
	"custom_pea_die_tool_utilization_pct",
	"custom_pea_die_tool_maintenance_due",
)
_SHIFT_GATED_TABLE_FIELDS: tuple[str, ...] = (
	"custom_pea_unplanned_losses",
	"custom_pea_rejection_breakup",
)


def _safe_bold(value: Any) -> str:
	return frappe.bold(frappe.utils.escape_html(str(value)))


_COMMON_OVERLAP_FIELDS: tuple[str, ...] = (
	"purpose",
	"stock_entry_type",
	"custom_pea_shift",
	"custom_pea_actual_start_date",
	"custom_pea_actual_end_date",
)
_OVERLAP_DATETIME_FIELDS: frozenset[str] = frozenset(
	{"custom_pea_actual_start_date", "custom_pea_actual_end_date"}
)


def validate_stock_entry(doc: Document, method: str | None = None) -> None:
	"""Hook called on Stock Entry validate event.

	1. Auto-fills fields from linked Shift (if custom_pea_shift is set).
	2. Handles rejection quantity logic (if custom_pea_rejection_qty > 0).
	"""
	if is_rework_stock_entry_type(doc):
		_clear_shift_context(doc)
	else:
		if doc.get("custom_pea_shift"):
			_validate_linked_shift_can_accept_stock_entry(doc)
			_apply_shift_defaults(doc)
			_validate_shift_based_required_fields(doc)
			apply_bom_die_tool_item(doc)
		else:
			_clear_shift_gated_capture_fields(doc)
		_stamp_late_entry_flag(doc)
		_sync_unplanned_loss_shift_links(doc)

	_validate_rework_fields(doc)
	_validate_active_masters(doc)
	_validate_actual_times(doc)
	_validate_unplanned_losses_within_actual_window(doc)
	_validate_workstation_overlap(doc)
	_validate_operator_overlap(doc)
	_validate_workstation_downtime_overlap(doc)
	_validate_standard_spm(doc)
	_default_total_strokes(doc)
	clear_inactive_joint_fields(doc)
	if is_paired_production(doc):
		validate_and_apply_joint_production(doc)
	else:
		_validate_rejection_breakup(doc)
		is_direct_bom = doc.get("from_bom") and doc.get("bom_no") and not doc.get("work_order")
		bom_rows = get_bom_item_rows(doc.bom_no) if is_direct_bom and doc.purpose == "Manufacture" else None
		_set_direct_manufacture_alternative_flags(doc, bom_rows)
		_validate_direct_manufacture_alternative_items(doc, bom_rows)
		_apply_rejection_entries(doc)
	_validate_rejection_target_warehouses(doc)
	_set_entry_metrics(doc)


def before_validate_stock_entry(doc: Document, method: str | None = None) -> None:
	if doc.purpose == "Manufacture" and doc.get("from_bom") and not doc.get("work_order"):
		# Fetch Items is single-level (ADR 0003); native component checks must read the same BOM level.
		doc.use_multi_level_bom = 0
	apply_rework_source_warehouse(doc)
	_apply_rework_cost(doc)
	# Default strokes before ERPNext's own validate: on 15.122+ its finished-qty guard would
	# otherwise preempt the app's message when fg_completed_qty is zeroed after Fetch Items.
	if not is_rework_stock_entry_type(doc) and not is_paired_production(doc):
		_default_total_strokes(doc)


def _validate_rework_fields(doc: Document) -> None:
	if not is_rework_stock_entry_type(doc):
		if any(doc.get(fieldname) for fieldname in _REWORK_FIELDS):
			frappe.throw(_("Rework fields can only be used with the configured Rework Stock Entry Type."))
		return
	if not doc.get("custom_pea_rework_type"):
		frappe.throw(_("Rework Type is required for Rework."))
	if not doc.get("custom_pea_rework_workstation"):
		frappe.throw(_("Rework Workstation is required for Rework."))
	if not doc.get("custom_pea_rework_date"):
		frappe.throw(_("Rework Date is required for Rework."))
	operator_rows = [row for row in doc.get("custom_pea_rework_operators") or [] if row.get("operator")]
	if not operator_rows:
		frappe.throw(_("Rework requires at least one active Operator."))
	for row in operator_rows:
		_validate_rework_operator_working_window(row)
	_throw_if_inactive(
		"Operator",
		[row.get("operator") for row in operator_rows],
		_("Operator {0} is inactive and cannot be assigned to Rework."),
	)


def _validate_active_masters(doc: Document) -> None:
	_throw_if_inactive(
		"Operator",
		[doc.get("custom_pea_operator")],
		_("Operator {0} is inactive and cannot be selected."),
	)
	_throw_if_inactive(
		"Rework Type",
		[doc.get("custom_pea_rework_type")],
		_("Rework Type {0} is inactive and cannot be selected."),
	)
	_throw_if_inactive(
		"Rejection Reason",
		[row.get("rejection_reason") for row in doc.get("custom_pea_rejection_breakup") or []],
		_("Rejection Reason {0} is inactive and cannot be selected."),
	)


def _throw_if_inactive(doctype: str, names: list[str | None], message: str) -> None:
	names = [name for name in names if name]
	if not names:
		return
	inactive = frappe.get_all(doctype, filters={"name": ["in", names], "is_active": 0}, pluck="name", limit=1)
	if inactive:
		frappe.throw(message.format(_safe_bold(inactive[0])))


def _validate_rework_operator_working_window(row: Document | frappe._dict) -> None:
	operator_label = row.get("operator") or _("Operator")
	actual_start = _as_datetime(row.get("actual_start"))
	actual_end = _as_datetime(row.get("actual_end"))
	if not actual_start or not actual_end:
		frappe.throw(
			_("Operator {0} requires working time Actual Start and Actual End.").format(
				_safe_bold(operator_label)
			)
		)
	if actual_end <= actual_start:
		frappe.throw(
			_("Operator {0}: Actual End must be after Actual Start.").format(_safe_bold(operator_label))
		)


def _rework_operator_labour_hours(doc: Document) -> float | None:
	"""Return total labour hours from operator windows, or None when inputs are incomplete."""
	total_seconds = 0.0
	has_named_operator = False
	for row in doc.get("custom_pea_rework_operators") or []:
		if not row.get("operator"):
			continue
		has_named_operator = True
		actual_start = _as_datetime(row.get("actual_start"))
		actual_end = _as_datetime(row.get("actual_end"))
		if not actual_start or not actual_end or actual_end <= actual_start:
			return None
		total_seconds += (actual_end - actual_start).total_seconds()
	if not has_named_operator:
		return None
	return total_seconds / SECONDS_PER_HOUR


def _apply_rework_cost(doc: Document) -> None:
	if not is_rework_stock_entry_type(doc):
		_clear_rework_cost_rows(doc)
		if doc.meta.has_field("custom_pea_rework_cost"):
			doc.set("custom_pea_rework_cost", 0)
		return

	labour_hours = _rework_operator_labour_hours(doc)
	if not (doc.get("custom_pea_rework_workstation") and labour_hours is not None and labour_hours > 0):
		# Leave validation errors to _validate_rework_fields; do not mutate additional_costs yet.
		return

	_clear_rework_cost_rows(doc)
	hour_rate = flt(frappe.db.get_value("Workstation", doc.get("custom_pea_rework_workstation"), "hour_rate"))
	rework_cost = flt(labour_hours * hour_rate, get_system_currency_precision())
	expense_account = frappe.db.get_single_value("Production Entry Settings", "rework_expense_account")
	# The Settings account is global; a rework entry of another company uses its own default.
	if not expense_account or frappe.db.get_value("Account", expense_account, "company") != doc.get(
		"company"
	):
		expense_account = frappe.db.get_value("Company", doc.get("company"), "default_operating_cost_account")
	if not expense_account:
		frappe.throw(
			_(
				"Set Rework Expense Account in Production Entry Settings or Default Operating Cost Account "
				"on Company {0}."
			).format(_safe_bold(doc.get("company") or ""))
		)

	doc.set("custom_pea_rework_cost", rework_cost)
	doc.append(
		"additional_costs",
		{
			"expense_account": expense_account,
			"description": _("Rework Cost"),
			"amount": rework_cost,
			"custom_pea_is_rework_cost": 1,
		},
	)


def _clear_rework_cost_rows(doc: Document) -> None:
	"""Drop owned Rework Cost rows so a type switch cannot leave stale valuation costs."""
	for index in range(len(doc.get("additional_costs") or []) - 1, -1, -1):
		if doc.additional_costs[index].get("custom_pea_is_rework_cost"):
			doc.additional_costs.pop(index)


def _default_total_strokes(doc: Document) -> None:
	"""Copy finished quantity onto Total Press Strokes for shift-based BOM Manufacture.

	ERPNext clears fg_completed_qty when from_bom is unset, so those entries keep an entered
	stroke count and only reject a negative value. Stock-only Manufacture leaves the field
	untouched. Joint Production keeps one entered stroke count for the shared press.
	"""
	if doc.get("purpose") != "Manufacture" or is_paired_production(doc):
		return
	if not is_shift_based_production_entry(doc):
		return
	if not doc.get("from_bom"):
		total_strokes = doc.get("custom_pea_total_strokes")
		if total_strokes in (None, ""):
			return
		if flt(total_strokes) < 0:
			frappe.throw(_("Total Press Strokes cannot be negative."))
		return
	completed_qty = flt(doc.get("fg_completed_qty"))
	doc.custom_pea_total_strokes = completed_qty
	if completed_qty <= 0:
		frappe.throw(_("Total Press Strokes must be greater than zero."))


def _clear_shift_context(doc: Document) -> None:
	"""Rework Operations are not managed through Shift: drop the link, planned window, late flag and loss links.

	Branch and warehouses stay: branch is host-owned and the rework route validation keys on it.
	"""
	doc.custom_pea_shift = None
	doc.custom_pea_planned_start_date = None
	doc.custom_pea_planned_end_date = None
	_stamp_late_entry_flag(doc)
	_sync_unplanned_loss_shift_links(doc)


def _clear_shift_gated_capture_fields(doc: Document) -> None:
	if is_rework_stock_entry_type(doc) or doc.get("custom_pea_shift"):
		return
	if not is_production_overlap_entry(doc):
		return
	meta = frappe.get_meta("Stock Entry", cached=True)
	for fieldname in _SHIFT_GATED_SCALAR_FIELDS:
		if meta.has_field(fieldname):
			doc.set(fieldname, None)
	for fieldname in _SHIFT_GATED_TABLE_FIELDS:
		if meta.has_field(fieldname):
			doc.set(fieldname, [])


def _validate_shift_based_required_fields(doc: Document) -> None:
	if not is_shift_based_production_entry(doc):
		return
	if not doc.get("custom_pea_workstation"):
		frappe.throw(_("Workstation is required for Shift-based Production Entries."))
	if not doc.get("custom_pea_operator"):
		frappe.throw(_("Operator is required for Shift-based Production Entries."))
	if not doc.get("custom_pea_actual_start_date"):
		frappe.throw(_("Actual Start Date is required for Shift-based Production Entries."))
	if not doc.get("custom_pea_actual_end_date"):
		frappe.throw(_("Actual End Date is required for Shift-based Production Entries."))


def _stamp_late_entry_flag(doc: Document) -> None:
	"""Flag entries submitted against a Completed shift (status-at-submit)."""
	meta = frappe.get_meta("Stock Entry", cached=True)
	if not meta.has_field("custom_pea_is_late_entry"):
		return

	shift_name = doc.get("custom_pea_shift")
	is_late = 0
	if doc.docstatus == 1 and shift_name:
		if frappe.db.get_value("Shift", shift_name, "status") == "Completed":
			is_late = 1
	doc.custom_pea_is_late_entry = is_late


def before_submit_stock_entry(doc: Document, method: str | None = None) -> None:
	validate_rework_submission(doc)


def on_submit_stock_entry(doc: Document, method: str | None = None) -> None:
	if is_rework_stock_entry_type(doc):
		return
	update_counter_for_stock_entry(doc, direction=1)
	_invalidate_shift_dependent_caches(doc)


def on_cancel_stock_entry(doc: Document, method: str | None = None) -> None:
	if is_rework_stock_entry_type(doc):
		return
	update_counter_for_stock_entry(doc, direction=-1)
	_invalidate_shift_dependent_caches(doc)


def on_trash_stock_entry(doc: Document, method: str | None = None) -> None:
	"""Defensively delete Stock Entry loss rows in case table cleanup misses them."""
	frappe.db.delete(
		"Loss Entry",
		{
			"parenttype": "Stock Entry",
			"parent": doc.name,
		},
	)


def _invalidate_shift_dependent_caches(doc: Document) -> None:
	invalidate_shift_summary_cache(doc.get("custom_pea_shift"))
	invalidate_timeline_cache_for_stock_entry(doc)


def _apply_shift_defaults(doc: Document) -> None:
	"""Populate Stock Entry fields from the linked Shift document.

	For draft/new Stock Entries, applies current Shift values.
	For submitted Stock Entries, only applies warehouse defaults (not planned dates),
	preserving the immutable planned dates that were locked at submission time.
	"""
	# Shift writes must go through save/db.set_value (they clear the doc cache); a qb/SQL write must call
	# frappe.clear_document_cache("Shift", name), as the cache has no TTL on v15.
	shift = frappe.get_cached_doc("Shift", doc.custom_pea_shift)

	if stock_entry_has_branch_field() and shift.branch:
		doc.branch = shift.branch

	if frappe.get_meta("Stock Entry", cached=True).has_field("custom_department") and shift.department:
		doc.custom_department = shift.department

	# Only update planned dates for draft/new Stock Entries.
	# Submitted entries have their planned dates locked at submission time
	# and must not be rewritten when the Shift duration changes.
	is_submitted = doc.docstatus == 1
	if not is_submitted:
		if shift.shift_date and shift.planned_start_time:
			doc.custom_pea_planned_start_date = datetime.datetime.combine(
				frappe.utils.getdate(shift.shift_date),
				get_time(shift.planned_start_time),
			)

		planned_end = get_shift_planned_end_datetime(
			shift_date=shift.shift_date,
			planned_start_time=shift.planned_start_time,
			planned_end_time=shift.planned_end_time,
			shift_end_date=shift.shift_end_date,
			shift_duration=shift.shift_duration,
		)
		if planned_end:
			doc.custom_pea_planned_end_date = planned_end

	if shift.work_in_progress_warehouse:
		# Shift warehouse values are defaults only; preserve explicit user choices.
		if not doc.from_warehouse:
			doc.from_warehouse = shift.work_in_progress_warehouse
		if not doc.to_warehouse:
			doc.to_warehouse = shift.work_in_progress_warehouse


def _validate_linked_shift_can_accept_stock_entry(doc: Document) -> None:
	"""Allow linking finalized or active shifts on Stock Entry."""
	shift_name = doc.get("custom_pea_shift")
	if not shift_name:
		return
	if not frappe.has_permission("Shift", "read", shift_name):
		frappe.throw(_("You do not have permission to perform this action."), frappe.PermissionError)

	status = frappe.db.get_value("Shift", shift_name, "status")
	if status not in _ALLOWED_STOCK_ENTRY_SHIFT_STATUSES:
		frappe.throw(
			_(
				"Only Running or Completed shifts can be linked in Stock Entry. Selected shift {0} is {1}."
			).format(
				_safe_bold(shift_name),
				_safe_bold(status or _("not found")),
			)
		)


def _sync_unplanned_loss_shift_links(doc: Document) -> None:
	"""Keep unplanned loss rows linked to the currently selected shift."""
	shift_name = doc.get("custom_pea_shift") or ""
	for row in doc.get("custom_pea_unplanned_losses") or []:
		row.shift = shift_name


def _validate_actual_times(doc: Document) -> None:
	"""Validate that actual start/end are within planned window plus configured buffers."""
	planned_start, planned_end, actual_start, actual_end = _get_planned_actual_windows(doc)
	if not planned_start or not planned_end:
		return

	allowed_start, allowed_end = _get_actual_time_limits(planned_start, planned_end)

	if actual_start and actual_end and actual_end < actual_start:
		frappe.throw(_("Actual End Date cannot be before Actual Start Date."))

	_validate_time_within_limits(actual_start, allowed_start, allowed_end, _("Actual Start Date"))
	_validate_time_within_limits(actual_end, allowed_start, allowed_end, _("Actual End Date"))


def _get_planned_actual_windows(
	doc: Document,
) -> tuple[
	datetime.datetime | None,
	datetime.datetime | None,
	datetime.datetime | None,
	datetime.datetime | None,
]:
	return (
		_as_datetime(doc.get("custom_pea_planned_start_date")),
		_as_datetime(doc.get("custom_pea_planned_end_date")),
		_as_datetime(doc.get("custom_pea_actual_start_date")),
		_as_datetime(doc.get("custom_pea_actual_end_date")),
	)


def _get_actual_time_limits(
	planned_start: datetime.datetime,
	planned_end: datetime.datetime,
) -> tuple[datetime.datetime, datetime.datetime]:
	start_buffer = _get_shift_buffer_minutes("shift_start_buffer_mins", _DEFAULT_START_BUFFER_MINS)
	end_buffer = _get_shift_buffer_minutes("shift_end_buffer_mins", _DEFAULT_END_BUFFER_MINS)
	return (
		planned_start - datetime.timedelta(minutes=start_buffer),
		planned_end + datetime.timedelta(minutes=end_buffer),
	)


def _validate_time_within_limits(
	value: datetime.datetime | None,
	allowed_start: datetime.datetime,
	allowed_end: datetime.datetime,
	label: str,
) -> None:
	if not value or allowed_start <= value <= allowed_end:
		return
	frappe.throw(
		_("{0} must be between {1} and {2}.").format(
			label, format_datetime(allowed_start), format_datetime(allowed_end)
		)
	)


def _validate_unplanned_losses_within_actual_window(doc: Document) -> None:
	actual_start = _as_datetime(doc.get("custom_pea_actual_start_date"))
	actual_end = _as_datetime(doc.get("custom_pea_actual_end_date"))
	if not actual_start or not actual_end or actual_end < actual_start:
		return

	for row in doc.get("custom_pea_unplanned_losses") or []:
		_validate_unplanned_loss_row_within_actual_window(row, actual_start, actual_end)


def _validate_unplanned_loss_row_within_actual_window(
	row: Any,
	actual_start: datetime.datetime,
	actual_end: datetime.datetime,
) -> None:
	if not row.get("start_time") or not row.get("end_time"):
		return
	interval = resolve_time_interval_in_window(
		row.get("start_time"), row.get("end_time"), actual_start, actual_end
	)
	if interval and actual_start <= interval[0] and interval[1] <= actual_end:
		return
	frappe.throw(
		_("Row {0}: Unplanned loss must be within the Stock Entry actual time window.").format(row.idx),
		ValidationError,
	)


def _get_shift_buffer_minutes(fieldname: str, default_value: int) -> int:
	settings_meta = frappe.get_meta("Production Entry Settings", cached=True)
	if settings_meta.has_field(fieldname):
		value = frappe.db.get_single_value("Production Entry Settings", fieldname)
		if value is not None:
			buffer_mins = int(value)
			if buffer_mins < 0:
				frappe.log_error(
					title="Invalid Production Entry Settings buffer",
					message=f"{fieldname} had negative value {buffer_mins}; clamped to 0.",
				)
				return 0
			if buffer_mins > _MAX_BUFFER_MINS:
				frappe.log_error(
					title="Invalid Production Entry Settings buffer",
					message=f"{fieldname} had oversized value {buffer_mins}; clamped to {_MAX_BUFFER_MINS}.",
				)
				return _MAX_BUFFER_MINS
			return buffer_mins
	if default_value < 0:
		return 0
	if default_value > _MAX_BUFFER_MINS:
		return _MAX_BUFFER_MINS
	return default_value


def _as_datetime(value: Any) -> datetime.datetime | None:
	if not value:
		return None
	return get_datetime(value)


def _should_check_overlap(doc: Document) -> bool:
	return bool(
		doc.get("custom_pea_shift")
		and doc.get("custom_pea_actual_start_date")
		and doc.get("custom_pea_actual_end_date")
		and is_production_overlap_entry(doc)
	)


def is_production_overlap_entry(doc: Document) -> bool:
	return bool(
		doc.get("purpose") == "Manufacture" or (doc.get("purpose") == "Repack" and is_paired_production(doc))
	)


def is_shift_based_production_entry(doc: Document) -> bool:
	return bool(doc.get("custom_pea_shift") and is_production_overlap_entry(doc))


def _validate_standard_spm(doc: Document) -> None:
	"""Require a positive Standard SPM snapshot on manufacture / joint production entries.

	When the entry value is missing or zero, copy Workstation.custom_pea_standard_spm once so
	drafts pick up a master rate set after the entry was created. Still fail if the rate remains
	zero — OEE and efficiency metrics cannot use a zero standard.
	"""
	if not is_shift_based_production_entry(doc):
		return
	_sync_standard_spm_from_workstation(doc)
	if flt(doc.get("custom_pea_standard_spm") or 0) > 0:
		return
	workstation = doc.get("custom_pea_workstation")
	if workstation:
		frappe.throw(
			_("Standard SPM must be greater than zero. Set Standard SPM on Workstation {0}.").format(
				_safe_bold(workstation)
			)
		)
	frappe.throw(_("Standard SPM must be greater than zero."))


def _sync_standard_spm_from_workstation(doc: Document) -> None:
	if flt(doc.get("custom_pea_standard_spm") or 0) > 0:
		return
	workstation = doc.get("custom_pea_workstation")
	if not workstation:
		return
	workstation_spm = frappe.db.get_value("Workstation", workstation, "custom_pea_standard_spm")
	if flt(workstation_spm) > 0:
		doc.set("custom_pea_standard_spm", flt(workstation_spm))


def _did_overlap_inputs_change(doc: Document, fieldnames: tuple[str, ...]) -> bool:
	if doc.is_new():
		return True

	previous_doc = doc.get_doc_before_save()
	if not previous_doc:
		return True

	for fieldname in fieldnames:
		current_value = doc.get(fieldname)
		previous_value = previous_doc.get(fieldname)
		if fieldname in _OVERLAP_DATETIME_FIELDS:
			current_value = _as_datetime(current_value)
			previous_value = _as_datetime(previous_value)
		if current_value != previous_value:
			return True
	return False


def _validate_workstation_overlap(doc: Document) -> None:
	workstation = doc.get("custom_pea_workstation")
	if not workstation:
		return
	if not _did_overlap_inputs_change(doc, (*_COMMON_OVERLAP_FIELDS, "custom_pea_workstation")):
		return
	conflict = _find_overlapping_stock_entry(doc, "custom_pea_workstation", workstation)
	if not conflict:
		return

	frappe.throw(
		_("Workstation {0} is already in use by {1} during this time period.").format(
			_safe_bold(workstation),
			_safe_bold(conflict["name"]),
		)
	)


def _validate_operator_overlap(doc: Document) -> None:
	operator = doc.get("custom_pea_operator")
	if not operator:
		return
	if not _did_overlap_inputs_change(doc, (*_COMMON_OVERLAP_FIELDS, "custom_pea_operator")):
		return
	conflict = _find_overlapping_stock_entry(doc, "custom_pea_operator", operator)
	if not conflict:
		return

	frappe.throw(
		_("Operator {0} is already assigned to {1} during this time period.").format(
			_safe_bold(operator),
			_safe_bold(conflict["name"]),
		)
	)


def _validate_workstation_downtime_overlap(doc: Document) -> None:
	if not _should_check_overlap(doc):
		return
	workstation = doc.get("custom_pea_workstation")
	if not workstation:
		return
	# Downtime Entries can be logged after the draft was saved, so submit always re-checks.
	if doc.docstatus != 1 and not _did_overlap_inputs_change(
		doc, (*_COMMON_OVERLAP_FIELDS, "custom_pea_workstation")
	):
		return

	start = _as_datetime(doc.get("custom_pea_actual_start_date"))
	end = _as_datetime(doc.get("custom_pea_actual_end_date"))
	conflict = _find_overlapping_downtime_entry(workstation, start, end)
	if not conflict:
		return

	frappe.throw(
		_(
			"Workstation {0} has a downtime entry ({1}) from {2} to {3} that overlaps with this production entry."
		).format(
			_safe_bold(workstation),
			_safe_bold(conflict["name"]),
			format_datetime(conflict["from_time"]),
			format_datetime(conflict["to_time"]),
		)
	)


def _find_overlapping_stock_entry(doc: Document, fieldname: str, fieldvalue: str | None) -> dict | None:
	if not _should_check_overlap(doc) or not fieldvalue:
		return None

	return find_overlapping_production_entry(
		fieldname,
		fieldvalue,
		_as_datetime(doc.get("custom_pea_actual_start_date")),
		_as_datetime(doc.get("custom_pea_actual_end_date")),
		exclude_name=doc.name,
	)


def find_overlapping_production_entry(
	fieldname: str,
	fieldvalue: str,
	start: datetime.datetime,
	end: datetime.datetime,
	exclude_name: str | None = None,
) -> dict | None:
	"""Return a non-cancelled shift Production Entry on ``fieldname`` overlapping ``start``-``end``."""
	stock_entry = DocType("Stock Entry")
	stock_entry_type = DocType("Stock Entry Type")
	query = (
		frappe.qb.from_(stock_entry)
		.left_join(stock_entry_type)
		.on(stock_entry.stock_entry_type == stock_entry_type.name)
		.select(stock_entry.name)
		.where(stock_entry.docstatus != 2)
		.where(stock_entry.custom_pea_shift.isnotnull())
		.where(get_production_overlap_entry_criterion(stock_entry, stock_entry_type))
		.where(stock_entry[fieldname] == fieldvalue)
		.where(
			build_interval_overlap_criterion(
				stock_entry.custom_pea_actual_start_date,
				stock_entry.custom_pea_actual_end_date,
				start,
				end,
			)
		)
	)
	if exclude_name:
		query = query.where(stock_entry.name != exclude_name)

	conflict = query.limit(1).run(as_dict=True)
	return conflict[0] if conflict else None


def get_production_overlap_entry_criterion(stock_entry: Table, stock_entry_type: Table) -> Criterion:
	"""Return the Stock Entry scope that consumes workstation/operator capacity."""
	return (stock_entry.purpose == "Manufacture") | (
		(stock_entry.purpose == "Repack") & paired_repack_type_criterion(stock_entry_type)
	)


def _find_overlapping_downtime_entry(
	workstation: str,
	start: datetime.datetime | None,
	end: datetime.datetime | None,
) -> dict | None:
	if not workstation or not start or not end:
		return None

	downtime_entry = DocType("Downtime Entry")
	query = (
		frappe.qb.from_(downtime_entry)
		.select(downtime_entry.name, downtime_entry.from_time, downtime_entry.to_time)
		.where(downtime_entry.workstation == workstation)
		.where(build_interval_overlap_criterion(downtime_entry.from_time, downtime_entry.to_time, start, end))
	)
	if frappe.get_meta("Downtime Entry", cached=True).is_submittable:
		query = query.where(downtime_entry.docstatus != 2)

	conflict = query.limit(1).run(as_dict=True)
	return conflict[0] if conflict else None


def _validate_direct_manufacture_alternative_items(doc: Document, bom_rows: list[dict] | None = None) -> None:
	if doc.get("purpose") != "Manufacture" or not doc.get("from_bom") or doc.get("work_order"):
		return
	if not doc.get("bom_no"):
		return

	bom_no = doc.get("bom_no")
	bom_item_codes = get_bom_item_codes(bom_no, bom_rows)
	bom_allowed_items = get_bom_alternative_allowed_items(bom_no, bom_rows)
	bom_secondary_item_codes = _get_bom_secondary_item_codes(bom_no)
	for row in doc.get("items") or []:
		_validate_direct_manufacture_alternative_row(
			row,
			bom_no,
			bom_item_codes,
			bom_allowed_items,
			bom_secondary_item_codes,
		)


def _set_direct_manufacture_alternative_flags(doc: Document, bom_rows: list[dict] | None = None) -> None:
	apply_direct_manufacture_alternative_flags(doc, bom_rows=bom_rows)


def _validate_direct_manufacture_alternative_row(
	row: Any,
	bom_no: str,
	bom_item_codes: set[str],
	bom_allowed_items: set[str],
	bom_secondary_item_codes: set[str] | None = None,
) -> None:
	if should_skip_direct_manufacture_alternative_row(row, bom_secondary_item_codes):
		return

	original_item = row.get("original_item")
	item_code = row.get("item_code")
	if not original_item:
		_validate_bom_contains_item(row, item_code, bom_no, bom_item_codes)
		return
	if original_item == item_code:
		_validate_bom_contains_item(row, item_code, bom_no, bom_item_codes)
		return
	if original_item not in bom_allowed_items:
		frappe.throw(
			_("Row {0}: BOM item {1} does not allow alternative items.").format(
				row.idx,
				_safe_bold(original_item),
			),
			ValidationError,
		)
	if not _is_configured_item_alternative(original_item, item_code):
		frappe.throw(
			_("Row {0}: Item {1} is not configured as an alternative for BOM item {2}.").format(
				row.idx,
				_safe_bold(item_code),
				_safe_bold(original_item),
			),
			ValidationError,
		)


def _validate_bom_contains_item(
	row: Any, item_code: str | None, bom_no: str, bom_item_codes: set[str]
) -> None:
	if not item_code or item_code in bom_item_codes:
		return
	frappe.throw(
		_("Row {0}: Item {1} is not part of BOM {2}.").format(
			row.idx,
			_safe_bold(item_code),
			_safe_bold(bom_no),
		),
		ValidationError,
	)


def _is_configured_item_alternative(original_item: str, alternative_item: str) -> bool:
	if not original_item or not alternative_item:
		return False
	if frappe.db.exists(
		"Item Alternative",
		{"item_code": original_item, "alternative_item_code": alternative_item},
	):
		return True
	return bool(
		frappe.db.exists(
			"Item Alternative",
			{"item_code": alternative_item, "alternative_item_code": original_item, "two_way": 1},
		)
	)


def _validate_rejection_breakup(doc: Document) -> None:
	rejection_qty = float(doc.get("custom_pea_rejection_qty") or 0)
	breakup_rows = doc.get("custom_pea_rejection_breakup") or []
	if rejection_qty <= 0:
		breakup_qty = sum(flt(row.get("qty")) for row in breakup_rows)
		if breakup_qty > 0:
			frappe.throw(
				_(
					"Rejection Breakup totals {0} but Rejection Quantity is 0. "
					"Enter the Rejection Quantity or remove the Rejection Breakup rows."
				).format(breakup_qty)
			)
		doc.custom_pea_rework_qty = 0
		return

	if not breakup_rows:
		frappe.throw(_("Rejection Breakup is mandatory when Rejection Quantity is greater than 0."))

	total_qty = 0.0
	rework_qty = 0.0
	for row in breakup_rows:
		row_qty = validate_rejection_breakup_row(row)
		total_qty += row_qty
		if row.get("is_rework"):
			rework_qty += row_qty
	_validate_blank_rejection_breakup_item_scope(doc, breakup_rows)

	precision = _get_rejection_breakup_precision(doc, breakup_rows)
	if exceeds_one_unit(total_qty, rejection_qty, precision):
		frappe.throw(
			_("Total rejection breakup quantity ({0}) must equal Rejection Quantity ({1}).").format(
				total_qty, rejection_qty
			)
		)
	doc.custom_pea_rework_qty = flt(rework_qty)


def _validate_blank_rejection_breakup_item_scope(doc: Document, breakup_rows: list[Any]) -> None:
	rejection_item_codes = {
		row.get("item_code")
		for row in doc.get("items") or []
		if row.get("custom_pea_is_rejection_item") and row.get("item_code")
	}
	for row in breakup_rows:
		item_code = row.get("custom_pea_rb_item_code")
		if item_code and rejection_item_codes and item_code not in rejection_item_codes:
			frappe.throw(
				_("Rejection Breakup Item {0} must match a rejected Item on this Stock Entry.").format(
					_safe_bold(item_code)
				)
			)
	if not any(not row.get("custom_pea_rb_item_code") for row in breakup_rows):
		return
	if len(rejection_item_codes) <= 1:
		return
	frappe.throw(
		_("Set an Item on each Rejection Breakup row when the Stock Entry has multiple rejected Items.")
	)


def _get_rejection_breakup_precision(doc: Document, breakup_rows: list[Any]) -> int:
	parent_precision = _get_docfield_precision("Stock Entry", "custom_pea_rejection_qty", doc)
	child_precision = (
		_get_docfield_precision("Rejection Breakup", "qty", breakup_rows[0]) if breakup_rows else 3
	)
	return min(parent_precision, child_precision)


def _get_docfield_precision(doctype: str, fieldname: str, row: Any) -> int:
	df = frappe.get_meta(doctype, cached=True).get_field(fieldname)
	if not df:
		return 3
	if df.fieldtype == "Float" and not df.precision:
		return max(int(get_system_float_precision()), 0)
	return max(int(get_field_precision(df, row) or 3), 0)


def _apply_rejection_entries(doc: Document) -> None:
	"""Handle rejection quantity: deduct from FG row and add rejection row."""
	rejection_qty = float(doc.get("custom_pea_rejection_qty") or 0)
	existing_rejection_t_warehouse = _get_existing_rejection_target_warehouse(doc)

	_remove_existing_rejection_rows(doc)
	fg_row = _find_finished_good_row(doc)

	if rejection_qty > 0 and fg_row:
		_validate_rejection_qty_against_finished_good(rejection_qty, fg_row)
		rejection_warehouse = resolve_rejection_warehouse(doc, existing_rejection_t_warehouse)
		fg_row.qty -= rejection_qty
		_append_rejection_item_row(doc, fg_row, rejection_qty, rejection_warehouse)

	if fg_row:
		_reprice_if_finished_stock_qty_changed(doc, fg_row)


def _reprice_if_finished_stock_qty_changed(doc: Document, fg_row: Any) -> None:
	"""Re-run native pricing when the rows differ from what the controller's validate priced.

	The controller sets transfer_qty and rates before this hook; SLEs post transfer_qty, so a
	single-pass submit would otherwise book the pre-rejection FG quantity plus the rejection row.
	"""
	transfer_qty = flt(flt(fg_row.qty) * flt(fg_row.conversion_factor or 1), fg_row.precision("transfer_qty"))
	if transfer_qty == flt(fg_row.transfer_qty, fg_row.precision("transfer_qty")):
		return
	fg_row.transfer_qty = transfer_qty
	# Missing rates were already raised by the controller; Fetch Items (get_items) never raises.
	doc.calculate_rate_and_amount(reset_outgoing_rate=False, raise_error_if_no_rate=False)


def _validate_rejection_qty_against_finished_good(rejection_qty: float, fg_row: Any) -> None:
	if rejection_qty <= fg_row.qty:
		return
	frappe.throw(
		_("Rejection Quantity ({0}) cannot exceed Finished Good quantity ({1}).").format(
			rejection_qty, fg_row.qty
		)
	)


def _append_rejection_item_row(
	doc: Document, fg_row: Any, rejection_qty: float, rejection_warehouse: str
) -> None:
	rejection_row = doc.append("items", {})
	rejection_row.item_code = fg_row.item_code
	rejection_row.item_name = fg_row.item_name
	rejection_row.description = fg_row.description
	rejection_row.uom = fg_row.uom
	rejection_row.stock_uom = fg_row.stock_uom
	rejection_row.conversion_factor = fg_row.conversion_factor
	rejection_row.qty = rejection_qty
	rejection_row.transfer_qty = rejection_qty * (fg_row.conversion_factor or 1)
	rejection_row.t_warehouse = rejection_warehouse
	rejection_row.s_warehouse = fg_row.s_warehouse
	# Copy rate and accounting fields from FG row
	rejection_row.basic_rate = fg_row.basic_rate
	rejection_row.basic_amount = (fg_row.basic_rate or 0) * rejection_qty
	rejection_row.valuation_rate = fg_row.valuation_rate or fg_row.basic_rate
	rejection_row.amount = (rejection_row.valuation_rate or 0) * rejection_qty
	rejection_row.additional_cost = (rejection_row.amount or 0) - (rejection_row.basic_amount or 0)
	rejection_row.expense_account = fg_row.expense_account
	if hasattr(fg_row, "cost_center") and fg_row.cost_center:
		rejection_row.cost_center = fg_row.cost_center
	if hasattr(fg_row, "project") and fg_row.project:
		rejection_row.project = fg_row.project
	rejection_row.custom_pea_is_rejection_item = 1
	rejection_row.is_scrap_item = 0
	rejection_row.is_finished_item = 1
	rejection_row.bom_no = ""


def _validate_rejection_target_warehouses(doc: Document) -> None:
	"""Ensure rejection rows always target a warehouse marked as rejected."""
	rejection_rows = [row for row in doc.get("items") or [] if row.get("custom_pea_is_rejection_item")]
	rejected_warehouses = get_rejected_warehouses(row.get("t_warehouse") for row in rejection_rows)
	for row in rejection_rows:
		if not row.get("t_warehouse"):
			frappe.throw(_("Rejection row must have a Target Warehouse."))
		if row.t_warehouse not in rejected_warehouses:
			frappe.throw(
				_("Rejection row Target Warehouse must be marked as Rejected Warehouse: {0}").format(
					_safe_bold(row.t_warehouse)
				)
			)


def _remove_existing_rejection_rows(doc: Document) -> None:
	"""Remove rows marked as rejection items and restore their qty to the FG row."""
	items_to_keep = []
	total_rejection_qty = 0

	for row in doc.get("items", []):
		if row.get("custom_pea_is_rejection_item"):
			total_rejection_qty += row.qty
		else:
			items_to_keep.append(row)

	if not total_rejection_qty:
		return

	doc.items = items_to_keep
	fg_row = _find_finished_good_row(doc)
	if fg_row:
		fg_row.qty += total_rejection_qty

	for idx, row in enumerate(doc.items, start=1):
		row.idx = idx


def _find_finished_good_row(doc: Document) -> Any:
	"""Return the last non-rejection finished row, the row native get_finished_item_row picks."""
	for row in reversed(doc.get("items", [])):
		if row.get("is_finished_item") and not row.get("custom_pea_is_rejection_item"):
			return row
	return None


def _get_existing_rejection_target_warehouse(doc: Document) -> str | None:
	"""Reuse the saved rejection row's target warehouse so an explicit override survives resaves."""
	t_warehouse = next(
		(
			row.get("t_warehouse")
			for row in doc.get("items", [])
			if row.get("custom_pea_is_rejection_item") and row.get("t_warehouse")
		),
		None,
	)
	if not t_warehouse:
		return None
	if doc.is_new() and t_warehouse not in get_rejected_warehouses([t_warehouse]):
		# For first-save docs, ignore invalid provisional row warehouses and use Shift/Settings defaults.
		return None
	return t_warehouse


def _set_entry_metrics(doc: Document) -> None:
	"""Compute read-only entry metrics used by operators and supervisors."""
	meta = frappe.get_meta("Stock Entry", cached=True)
	_set_die_tool_health_metrics(doc, meta)
	ok_qty = _get_ok_units_for_metrics(doc)
	_set_if_field(doc, meta, "custom_pea_ok_qty", flt(ok_qty))
	actual_start = _as_datetime(doc.get("custom_pea_actual_start_date"))
	actual_end = _as_datetime(doc.get("custom_pea_actual_end_date"))

	if not actual_start or not actual_end:
		_set_if_field(doc, meta, "custom_pea_actual_duration_mins", None)
		_set_if_field(doc, meta, "custom_pea_production_time_mins", None)
		_set_if_field(doc, meta, "custom_pea_actual_spm", None)
		_set_if_field(doc, meta, "custom_pea_cycle_time_sec", None)
		_set_if_field(doc, meta, "custom_pea_operator_efficiency_pct", None)
		_set_if_field(doc, meta, "custom_pea_metrics_note", "")
		return

	duration_mins = (actual_end - actual_start).total_seconds() / 60
	if duration_mins <= 0:
		_set_if_field(doc, meta, "custom_pea_actual_duration_mins", None)
		_set_if_field(doc, meta, "custom_pea_production_time_mins", None)
		_set_if_field(doc, meta, "custom_pea_actual_spm", None)
		_set_if_field(doc, meta, "custom_pea_cycle_time_sec", None)
		_set_if_field(doc, meta, "custom_pea_operator_efficiency_pct", None)
		_set_if_field(doc, meta, "custom_pea_metrics_note", "")
		return

	deducted_loss_mins = _get_deducted_loss_minutes_for_entry(doc, actual_start, actual_end)
	production_time_mins = max(duration_mins - deducted_loss_mins, 0)
	total_strokes = max(flt(doc.get("custom_pea_total_strokes")), 0)
	actual_spm = (
		(total_strokes / production_time_mins) if production_time_mins > 0 and total_strokes > 0 else 0
	)
	cycle_time_sec = (
		(production_time_mins * 60) / total_strokes if production_time_mins > 0 and total_strokes > 0 else 0
	)
	standard_spm = flt(doc.get("custom_pea_standard_spm") or 0)
	operator_efficiency = ((actual_spm / standard_spm) * 100) if standard_spm > 0 else 0

	_set_if_field(doc, meta, "custom_pea_actual_duration_mins", flt(duration_mins))
	_set_if_field(doc, meta, "custom_pea_production_time_mins", flt(production_time_mins))
	_set_if_field(doc, meta, "custom_pea_actual_spm", flt(actual_spm))
	_set_if_field(doc, meta, "custom_pea_cycle_time_sec", flt(cycle_time_sec))
	_set_if_field(doc, meta, "custom_pea_operator_efficiency_pct", flt(operator_efficiency))
	_set_if_field(
		doc, meta, "custom_pea_metrics_note", _build_metrics_note(duration_mins, deducted_loss_mins)
	)


def _build_metrics_note(duration_mins: float, deducted_loss_mins: float) -> str:
	if flt(duration_mins) <= 0:
		return ""
	if flt(deducted_loss_mins) < flt(duration_mins):
		return ""
	return _(
		"Production metrics are zero because deducted loss time covers the full actual window. Review planned losses and unplanned losses for this entry."
	)


def _get_deducted_loss_minutes_for_entry(
	doc: Document,
	actual_start: datetime.datetime,
	actual_end: datetime.datetime,
) -> float:
	"""Return total deduplicated loss minutes that overlap the actual entry window."""
	overlap_intervals = _get_unplanned_loss_overlaps(doc, actual_start, actual_end)
	overlap_intervals.extend(_get_planned_loss_overlaps(doc, actual_start, actual_end))

	if not overlap_intervals:
		return 0.0

	merged_intervals = merge_intervals(overlap_intervals)
	total_mins = sum(get_interval_minutes(start_dt, end_dt) for start_dt, end_dt in merged_intervals)
	return flt(total_mins)


def _get_unplanned_loss_overlaps(
	doc: Document,
	actual_start: datetime.datetime,
	actual_end: datetime.datetime,
) -> list[tuple[datetime.datetime, datetime.datetime]]:
	overlap_intervals = []
	for row in doc.get("custom_pea_unplanned_losses") or []:
		interval = resolve_time_interval_in_window(
			row.get("start_time"),
			row.get("end_time"),
			actual_start,
			actual_end,
		)
		if not interval:
			continue
		overlap = get_interval_overlap(interval[0], interval[1], actual_start, actual_end)
		if overlap:
			overlap_intervals.append(overlap)
	return overlap_intervals


def _get_planned_loss_overlaps(
	doc: Document,
	actual_start: datetime.datetime,
	actual_end: datetime.datetime,
) -> list[tuple[datetime.datetime, datetime.datetime]]:
	planned_rows, shift_start, shift_end = _get_shift_planned_losses_for_metrics(doc)
	if not planned_rows or not shift_start or not shift_end:
		return []

	overlap_intervals = []
	for row in planned_rows:
		interval = resolve_time_interval_in_window(
			row.get("start_time"),
			row.get("end_time"),
			shift_start,
			shift_end,
		)
		if not interval:
			continue
		overlap = get_interval_overlap(interval[0], interval[1], actual_start, actual_end)
		if overlap:
			overlap_intervals.append(overlap)
	return overlap_intervals


def _get_shift_planned_losses_for_metrics(
	doc: Document,
) -> tuple[list[dict], datetime.datetime | None, datetime.datetime | None]:
	shift_name = doc.get("custom_pea_shift")
	if not shift_name:
		return [], None, None
	shift = frappe.db.get_value(
		"Shift",
		shift_name,
		["shift_date", "planned_start_time", "shift_end_date", "planned_end_time"],
		as_dict=True,
	)
	if not shift:
		return [], None, None
	shift_date = shift.get("shift_date")
	planned_start_time = shift.get("planned_start_time")
	if not shift_date or not planned_start_time:
		return [], None, None
	shift_start = combine_date_time(shift_date, planned_start_time)
	shift_end = get_shift_planned_end_datetime(
		shift_date=shift_date,
		planned_start_time=planned_start_time,
		planned_end_time=shift.get("planned_end_time"),
		shift_end_date=shift.get("shift_end_date"),
		shift_duration=None,
	)
	if not shift_end or shift_end <= shift_start:
		return [], None, None

	planned_rows = frappe.get_all(
		"Loss Entry",
		filters={"parenttype": "Shift", "parent": shift_name},
		fields=["downtime_reason", "start_time", "end_time"],
		order_by="idx asc",
	)
	return planned_rows, shift_start, shift_end


def _get_ok_units_for_metrics(doc: Document) -> float:
	normal_metrics = None
	if not is_paired_production(doc):
		good_qty = sum(
			flt(row.get("qty")) * flt(row.get("conversion_factor") or 1)
			for row in doc.get("items") or []
			if is_good_output_row(row)
		)
		if good_qty > 0:
			normal_metrics = {
				"good_qty": good_qty,
				"total_rejected_qty": flt(doc.get("custom_pea_rejection_qty") or 0),
			}
	return get_entry_output_quantities(doc, normal_metrics=normal_metrics).ok_qty


def _set_if_field(doc: Document, meta: Any, fieldname: str, value: Any) -> None:
	if meta.has_field(fieldname):
		doc.set(fieldname, value)


def _set_die_tool_health_metrics(doc: Document, meta: Any) -> None:
	item_code = resolve_die_tool_item_code(doc)
	if not item_code or not is_die_tool_enabled(item_code):
		_set_if_field(doc, meta, "custom_pea_die_tool_utilization_pct", 0)
		_set_if_field(doc, meta, "custom_pea_die_tool_maintenance_due", 0)
		return

	counter = frappe.db.get_value(
		"Die Tool Counter",
		item_code,
		["current_stroke_count", "stroke_capacity", "warning_threshold_pct"],
		as_dict=True,
	)

	current_strokes = float((counter or {}).get("current_stroke_count") or 0)
	stroke_capacity = float((counter or {}).get("stroke_capacity") or 0)
	warning_threshold = resolve_warning_threshold((counter or {}).get("warning_threshold_pct"))
	utilization_pct, maintenance_due = get_counter_health(
		current_strokes=current_strokes,
		stroke_capacity=stroke_capacity,
		warning_threshold_pct=warning_threshold,
	)

	_set_if_field(doc, meta, "custom_pea_die_tool_utilization_pct", utilization_pct)
	_set_if_field(doc, meta, "custom_pea_die_tool_maintenance_due", maintenance_due)
