from __future__ import annotations

import datetime
from collections.abc import Callable
from itertools import pairwise
from typing import Any, NamedTuple

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder import DocType
from frappe.query_builder.functions import Count, CustomFunction
from frappe.utils import add_days, add_to_date, cint, flt, formatdate, get_datetime, get_time, getdate, today

from production_entry_app.production_entry_app.compat.utils import frappe_in_test
from production_entry_app.production_entry_app.joint_production import JOINT_PRODUCTION_LINES_FIELD
from production_entry_app.production_entry_app.report.report_utils import (
	_materialize_joint_production_line_slot_fields,
	add_stock_entry_type_flags,
	attach_joint_production_lines_to_entries,
	get_entry_output_quantities,
	get_finished_item_maps,
	get_parent_quantity_metrics,
	is_joint_lh_rh_entry,
	is_joint_production_entry,
	is_production_stock_entry,
	joint_production_output_slots,
	paired_output_slots,
)
from production_entry_app.production_entry_app.utils.loss_time import (
	build_interval_overlap_criterion,
	build_interval_overlap_filters,
	get_interval_minutes,
	get_loss_duration_minutes,
	resolve_time_interval_in_window,
)
from production_entry_app.production_entry_app.utils.production_warehouses import (
	get_shift_warehouses,
	validate_warehouse_companies,
)
from production_entry_app.production_entry_app.utils.shift_time import combine_date_time
from production_entry_app.production_entry_app.utils.system_precision import (
	get_system_float_precision,
)

METRICS_CACHE_TTL_SEC: int = 30
CANCEL_BLOCKER_NAMES_SHOWN: int = 5
SHIFT_SUMMARY_TARGET_COVERAGE_PCT_MIN: float = 60.0
SHIFT_SUMMARY_COMPLETENESS_MIN_RECORDED_RATIO: float = 0.5
SHIFT_SUMMARY_WORKSTATION_MIN_PRODUCTION_MINS: float = 15.0
VALID_SHIFT_DURATIONS: frozenset[int] = frozenset({8, 10, 12, 14, 16})
MAX_SHIFT_DATE_DAYS_AHEAD: int = 1
RUNNING_SHIFT_USER_EDITABLE_FIELDS: frozenset[str] = frozenset(
	{
		"shift_duration",
		"raw_material_warehouse",
		"work_in_progress_warehouse",
		"rejection_warehouse",
		"scrap_warehouse",
	}
)
RUNNING_SHIFT_SERVER_COMPUTED_FIELDS: frozenset[str] = frozenset(
	{
		"planned_end_time",
		"shift_end_date",
		"shift_title",
	}
)


class _EntrySummaryQuantities(NamedTuple):
	total_qty: float
	ok_qty: float
	rejection_qty: float
	total_strokes: float


RUNNING_SHIFT_MUTABLE_FIELDS: frozenset[str] = (
	RUNNING_SHIFT_USER_EDITABLE_FIELDS | RUNNING_SHIFT_SERVER_COMPUTED_FIELDS
)
COMPLETED_SHIFT_DURATION_EXTENSION_USER_FIELDS: frozenset[str] = frozenset({"shift_duration"})
COMPLETED_SHIFT_DURATION_EXTENSION_COMPUTED_FIELDS: frozenset[str] = frozenset(
	{
		"planned_end_time",
		"shift_end_date",
		"shift_title",
	}
)
# Planned-loss Downtime Reason codes (standard plant codes, see ADR 0005).
_SHIFT_START_UP_REASON: str = "10"
_JH_ACTIVITY_REASON: str = "13"
_TEA_BREAK_REASON: str = "14"
_LUNCH_BREAK_REASON: str = "19"
_DINNER_REASON: str = "20"
_SHIFT_START_LOSSES: list[tuple[str, int, int]] = [
	(_SHIFT_START_UP_REASON, 0, 10),
]
# JH Activity is scheduled at a fixed absolute time (10:00-10:10) if the shift window overlaps.
_JH_ACTIVITY_FIXED_START_TIME: datetime.time = datetime.time(10, 0, 0)
_JH_ACTIVITY_DURATION_MINS: int = 10
_FIXED_TIME_BREAKS: dict[int, list[tuple[str, str, int]]] = {
	8: [(_TEA_BREAK_REASON, "09:00", 10)],
	10: [
		(_TEA_BREAK_REASON, "09:00", 10),
		(_LUNCH_BREAK_REASON, "12:00", 30),
		(_TEA_BREAK_REASON, "17:00", 10),
	],
	12: [
		(_TEA_BREAK_REASON, "09:00", 10),
		(_LUNCH_BREAK_REASON, "12:00", 30),
		(_TEA_BREAK_REASON, "17:00", 20),
	],
	14: [
		(_TEA_BREAK_REASON, "09:00", 10),
		(_LUNCH_BREAK_REASON, "12:00", 30),
		(_TEA_BREAK_REASON, "17:00", 20),
		(_TEA_BREAK_REASON, "20:00", 10),
	],
	16: [
		(_TEA_BREAK_REASON, "09:00", 10),
		(_LUNCH_BREAK_REASON, "12:00", 30),
		(_TEA_BREAK_REASON, "17:00", 20),
		(_TEA_BREAK_REASON, "20:00", 10),
		(_DINNER_REASON, "22:00", 30),
	],
}


def _get_notification_recipients_for_shift(shift_doc: Shift) -> list[str]:
	"""Return list of user emails to notify for shift events (supervisor + Manufacturing Managers)."""
	emails: list[str] = []
	supervisor = shift_doc.supervisor
	if supervisor:
		email = frappe.db.get_value("User", supervisor, "email")
		if email:
			emails.append(email)
	managers = frappe.get_all(
		"Has Role",
		filters={"role": "Manufacturing Manager", "parenttype": "User"},
		pluck="parent",
	)
	manager_users = [user for user in managers if user and user != supervisor]
	if manager_users:
		manager_emails = frappe.get_all(
			"User",
			filters={"name": ("in", manager_users), "enabled": 1},
			pluck="email",
		)
		for email in manager_emails:
			if email and email not in emails:
				emails.append(email)
	return emails


def _send_shift_notification(
	shift_doc: Shift,
	*,
	event: str,
	subject: str,
	email_content: str | None = None,
) -> None:
	"""Create notification log entries for shift start/end events."""
	if getattr(frappe.flags, "suppress_shift_notifications", False):
		return
	recipients = _get_notification_recipients_for_shift(shift_doc)
	if not recipients:
		return
	from frappe.desk.doctype.notification_log.notification_log import (
		enqueue_create_notification,
	)

	notification_doc = {
		"type": "Alert",
		"document_type": "Shift",
		"document_name": shift_doc.name,
		"subject": subject,
		"from_user": frappe.session.user,
		"email_content": email_content,
	}
	enqueue_create_notification(recipients, notification_doc)


VALID_STATUSES: tuple[str, ...] = ("Draft", "Running", "Completed", "Cancelled")


def _resolve_shift_company(
	current_company: str | None,
	default_company: str | None,
	default_exists: bool,
	company_count: int,
	sole_company: str | None,
) -> str | None:
	if current_company:
		return current_company
	if default_company and default_exists:
		return default_company
	if company_count == 1 and sole_company:
		return sole_company
	return None


def _resolve_shift_branch(current_branch: str | None, default_branch: str | None) -> str | None:
	if current_branch:
		return current_branch
	if default_branch and frappe.db.exists("Branch", default_branch):
		return default_branch
	return (
		frappe.db.get_value("Branch", {}, "name", order_by="creation asc")
		if frappe.db.count("Branch") == 1
		else None
	)


def _get_next_shift_sequence(shift_date: str) -> int:
	prefix = f"SHIFT-{shift_date}."
	existing_names = frappe.get_all(
		"Shift",
		# By name, not shift_date: a shift saved before Draft renames existed may hold a stale name.
		filters={"name": ["like", f"{prefix}%"]},
		pluck="name",
		limit_page_length=0,
	)
	max_sequence = 0
	for name in existing_names:
		if not isinstance(name, str) or not name.startswith(prefix):
			continue
		try:
			max_sequence = max(max_sequence, int(name.rsplit(".", 1)[-1]))
		except ValueError:
			continue
	return max_sequence + 1


@frappe.whitelist(methods=["GET"])
def get_planned_losses_for_duration(
	shift_duration: str, planned_start_time: str, shift_date: str
) -> list[dict]:
	"""Return planned losses rows for given duration, start time, and date.

	Used by client script to populate the grid when shift_duration (or related fields) changes.
	"""
	if not shift_duration or not planned_start_time or not shift_date:
		return []

	if not frappe.has_permission("Shift", "create"):
		frappe.throw(_("You do not have permission to create Shift."), frappe.PermissionError)

	doc = frappe.new_doc("Shift")
	doc.shift_duration = shift_duration
	doc.planned_start_time = planned_start_time
	doc.shift_date = shift_date
	doc._populate_planned_losses()

	return [
		{"downtime_reason": r.downtime_reason, "start_time": r.start_time, "end_time": r.end_time}
		for r in doc.planned_losses
	]


def _shift_readable_or_none(shift_name: str | None) -> str | None:
	"""Return shift_name when it is a saved Shift the user can read; None for blank, unsaved or missing."""
	if not shift_name:
		return None
	shift_exists = bool(frappe.db.exists("Shift", shift_name))
	if not shift_exists and shift_name.startswith("new-"):
		return None
	if not frappe.has_permission("Shift", "read", shift_name):
		frappe.throw(_("You do not have permission to perform this action."), frappe.PermissionError)
	return shift_name if shift_exists else None


@frappe.whitelist(methods=["GET"])
def get_linked_downtime_entries(shift_name: str | None = None) -> list[dict]:
	"""Return Downtime Entries whose time range overlaps with the given Shift.

	Downtime Entries are fetched by time overlap, not by shift link.
	A downtime spanning multiple shifts appears in each overlapping shift.
	"""
	if not _shift_readable_or_none(shift_name):
		return []

	shift = frappe.db.get_value(
		"Shift",
		shift_name,
		["shift_date", "planned_start_time", "shift_end_date", "planned_end_time"],
		as_dict=True,
	)
	if not shift or not all([shift.get("shift_date"), shift.get("planned_start_time")]):
		return []

	start_dt = combine_date_time(shift["shift_date"], shift["planned_start_time"])
	end_dt = combine_date_time(
		shift.get("shift_end_date") or shift["shift_date"],
		shift.get("planned_end_time") or "23:59:59",
	)

	entries = frappe.get_list(
		"Downtime Entry",
		filters=build_interval_overlap_filters("from_time", "to_time", start_dt, end_dt),
		fields=[
			"name",
			"workstation",
			"operator",
			"from_time",
			"to_time",
			"downtime",
			"custom_pea_downtime_reason",
		],
		order_by="from_time asc",
		limit_page_length=0,
	)
	from production_entry_app.production_entry_app.overrides.downtime_entry_hooks import (
		get_downtime_reason_labels,
	)

	reason_labels = get_downtime_reason_labels(row.get("custom_pea_downtime_reason") for row in entries)
	for row in entries:
		reason_code = row.get("custom_pea_downtime_reason")
		row["stop_reason"] = reason_labels.get(reason_code) or reason_code
	return entries


def _production_entry_bom_names(entry: dict) -> tuple[str, ...]:
	if is_joint_production_entry(entry):
		line_boms = tuple(
			line.get("bom_no") for line in entry.get(JOINT_PRODUCTION_LINES_FIELD) or [] if line.get("bom_no")
		)
		if line_boms:
			return line_boms
		return tuple(
			bom_no for bom_no in (entry.get("custom_pea_lh_bom"), entry.get("custom_pea_rh_bom")) if bom_no
		)
	if is_joint_lh_rh_entry(entry):
		return tuple(
			bom_no for bom_no in (entry.get("custom_pea_lh_bom"), entry.get("custom_pea_rh_bom")) if bom_no
		)
	bom_no = entry.get("bom_no")
	return (bom_no,) if bom_no else ()


def _empty_shift_summary() -> dict:
	return {
		"float_precision": get_system_float_precision(),
		"snapshot": {
			"entry_count": 0,
			"late_entry_count": 0,
			"total_qty": 0,
			"ok_qty": 0,
			"rejection_qty": 0,
			"rejection_pct": 0,
			"recorded_production_mins": 0,
			"overall_throughput_spm": 0,
			"overall_ok_spm": 0,
			"overall_shift_efficiency_pct": None,
			"target_coverage_pct": 0,
		},
		"losses": {
			"planned_shift_mins": 0,
			"planned_loss_mins": 0,
			"planned_usable_mins": 0,
			"unplanned_loss_mins": 0,
			"unplanned_loss_breakdown": [],
		},
		"exceptions": {
			"workstations": [],
			"item_boms": [],
			"unplanned_loss_reasons": [],
		},
		"logged_downtime": {
			"recorded": False,
			"entry_count": 0,
			"total_mins": 0,
			"top_reasons": [],
		},
		"positive_signal": None,
		"completeness": {"show_banner": False, "messages": []},
	}


def _get_shift_summary_cache_key(shift_name: str) -> str:
	return f"pea:shift_summary:{shift_name}"


def _get_cached_shift_summary(shift_name: str) -> dict | None:
	"""Return a shared summary payload for this Shift.

	The payload is built with permission-free reads, so it is the same shift-wide figure
	whoever builds it. Callers must check Shift read and doctype-level read on every
	source doctype before reading this cache; User Permissions do not narrow it.
	"""
	return frappe.cache().get_value(_get_shift_summary_cache_key(shift_name))


def _set_cached_shift_summary(shift_name: str, summary: dict) -> None:
	frappe.cache().set_value(
		_get_shift_summary_cache_key(shift_name), summary, expires_in_sec=METRICS_CACHE_TTL_SEC
	)


def _with_shift_summary_float_precision(summary: dict) -> dict:
	result = dict(summary)
	result.setdefault("float_precision", get_system_float_precision())
	return result


def invalidate_shift_summary_cache(shift_name: str | None) -> None:
	if not shift_name:
		return
	frappe.cache().delete_value(_get_shift_summary_cache_key(shift_name))


def invalidate_shift_summary_for_shift(doc, method: str | None = None) -> None:
	invalidate_shift_summary_cache(getattr(doc, "name", None))


def cleanup_orphan_stock_entry_loss_links(doc, method: str | None = None) -> None:
	"""Delete orphan Loss Entry rows before Shift trash validation runs."""
	del method
	from production_entry_app.production_entry_app.api import _cleanup_orphan_stock_entry_loss_links

	_cleanup_orphan_stock_entry_loss_links(getattr(doc, "name", None))


def invalidate_shift_summary_for_downtime_entry(doc, method: str | None = None) -> None:
	from production_entry_app.production_entry_app.api_timeline import (
		invalidate_timeline_cache_for_downtime_entry,
	)

	shift_names = {getattr(doc, "custom_pea_shift", None) or getattr(doc, "shift", None)}
	get_before_save = getattr(doc, "get_doc_before_save", None)
	if callable(get_before_save):
		before_doc = get_before_save()
		if before_doc:
			shift_names.add(
				getattr(before_doc, "custom_pea_shift", None) or getattr(before_doc, "shift", None)
			)
	for shift_name in shift_names:
		invalidate_shift_summary_cache(shift_name)
	invalidate_timeline_cache_for_downtime_entry(doc)


def _get_shift_window(shift_name: str) -> tuple[dict, datetime.datetime, datetime.datetime] | None:
	shift = frappe.db.get_value(
		"Shift",
		shift_name,
		[
			"name",
			"status",
			"shift_duration",
			"shift_date",
			"planned_start_time",
			"shift_end_date",
			"planned_end_time",
		],
		as_dict=True,
	)
	if not shift or not shift.get("shift_date") or not shift.get("planned_start_time"):
		return None
	start_dt = combine_date_time(shift["shift_date"], shift["planned_start_time"])
	end_dt = combine_date_time(
		shift.get("shift_end_date") or shift["shift_date"],
		shift.get("planned_end_time") or "23:59:59",
	)
	return shift, start_dt, end_dt


def _get_entry_production_minutes(entry: dict) -> float:
	production_time_mins = entry.get("custom_pea_production_time_mins")
	if production_time_mins is not None:
		return flt(production_time_mins)
	return flt(entry.get("custom_pea_actual_duration_mins") or 0)


def _get_logged_downtime_minutes(row: dict) -> float:
	if flt(row.get("downtime") or 0) > 0:
		return flt(row.get("downtime") or 0)
	start_dt = get_datetime(row.get("from_time")) if row.get("from_time") else None
	end_dt = get_datetime(row.get("to_time")) if row.get("to_time") else None
	if not start_dt or not end_dt or end_dt <= start_dt:
		return 0
	return flt((end_dt - start_dt).total_seconds() / 60)


def _top_reason_rows(reason_totals: dict[str, float], key_name: str = "reason") -> list[dict]:
	return [
		{key_name: reason, "mins": flt(total_mins)}
		for reason, total_mins in sorted(
			reason_totals.items(),
			key=lambda row: (-flt(row[1]), row[0]),
		)[:3]
	]


def _get_entry_summary_quantities(
	entry: dict,
	normal_metrics: dict | None = None,
) -> _EntrySummaryQuantities:
	quantities = get_entry_output_quantities(entry, normal_metrics=normal_metrics)
	return _EntrySummaryQuantities(
		quantities.total_qty,
		quantities.ok_qty,
		quantities.rejection_qty,
		flt(entry.get("custom_pea_total_strokes")),
	)


def _build_workstation_summary_rows(
	entries: list[dict],
	parent_quantity_metrics: dict[str, dict[str, float]] | None = None,
) -> tuple[list[dict], dict | None]:
	aggregates: dict[str, dict] = {}
	for entry in entries:
		workstation = entry.get("custom_pea_workstation") or "Unassigned"
		aggregate = aggregates.setdefault(
			workstation,
			{
				"workstation": workstation,
				"total_qty": 0.0,
				"total_strokes": 0.0,
				"ok_qty": 0.0,
				"rejection_qty": 0.0,
				"production_mins": 0.0,
				"target_mins": 0.0,
				"standard_weighted_sum": 0.0,
			},
		)
		total_qty, ok_qty, rejection_qty, total_strokes = _get_entry_summary_quantities(
			entry,
			(parent_quantity_metrics or {}).get(entry.get("name")),
		)
		production_mins = _get_entry_production_minutes(entry)
		standard_spm = flt(entry.get("custom_pea_standard_spm") or 0)
		aggregate["total_qty"] += total_qty
		aggregate["total_strokes"] += total_strokes
		aggregate["ok_qty"] += ok_qty
		aggregate["rejection_qty"] += rejection_qty
		aggregate["production_mins"] += production_mins
		if standard_spm > 0 and production_mins > 0:
			aggregate["target_mins"] += production_mins
			aggregate["standard_weighted_sum"] += standard_spm * production_mins

	rows: list[dict] = []
	for aggregate in aggregates.values():
		production_mins = flt(aggregate["production_mins"])
		target_mins = flt(aggregate["target_mins"])
		throughput_spm = (flt(aggregate["total_strokes"]) / production_mins) if production_mins > 0 else 0
		target_coverage_pct = (target_mins / production_mins) * 100 if production_mins > 0 else 0
		weighted_target_spm = flt(aggregate["standard_weighted_sum"]) / target_mins if target_mins > 0 else 0
		efficiency_pct = None
		if (
			production_mins >= SHIFT_SUMMARY_WORKSTATION_MIN_PRODUCTION_MINS
			and target_coverage_pct >= SHIFT_SUMMARY_TARGET_COVERAGE_PCT_MIN
			and weighted_target_spm > 0
		):
			efficiency_pct = flt((throughput_spm / weighted_target_spm) * 100)
		rows.append(
			{
				"workstation": aggregate["workstation"],
				"total_qty": flt(aggregate["total_qty"]),
				"ok_qty": flt(aggregate["ok_qty"]),
				"rejection_qty": flt(aggregate["rejection_qty"]),
				"production_mins": production_mins,
				"throughput_spm": flt(throughput_spm),
				"efficiency_pct": efficiency_pct,
				"target_coverage_pct": flt(target_coverage_pct),
			}
		)

	def _sort_worst(row: dict) -> tuple[float, float, str]:
		efficiency_pct = row.get("efficiency_pct")
		if efficiency_pct is not None:
			return (0, flt(efficiency_pct), str(row["workstation"]))
		return (1, flt(row["throughput_spm"]), str(row["workstation"]))

	def _sort_best(row: dict) -> tuple[float, float, str]:
		efficiency_pct = row.get("efficiency_pct")
		if efficiency_pct is not None:
			return (0, -flt(efficiency_pct), str(row["workstation"]))
		return (1, -flt(row["throughput_spm"]), str(row["workstation"]))

	worst_rows = sorted(rows, key=_sort_worst)[:3]
	best_row = sorted(rows, key=_sort_best)[0] if rows else None
	return worst_rows, best_row


def _item_by_bom_for_entries(entries: list[dict]) -> dict[str, str]:
	bom_names = sorted(
		{bom_no for entry in entries for bom_no in _production_entry_bom_names(entry) if bom_no}
	)
	if not bom_names:
		return {}
	# get_all: permission-free by design, it feeds the shared summary cache (#298).
	return {
		row.get("name"): row.get("item")
		for row in frappe.get_all(
			"BOM",
			filters={"name": ["in", bom_names]},
			fields=["name", "item"],
			limit_page_length=0,
		)
	}


def _build_item_bom_rows(
	entries: list[dict],
	parent_quantity_metrics: dict[str, dict[str, float]] | None = None,
	*,
	item_by_bom: dict[str, str] | None = None,
) -> list[dict]:
	aggregates: dict[str, dict] = {}
	item_by_bom = item_by_bom if item_by_bom is not None else _item_by_bom_for_entries(entries)
	for entry in entries:
		if is_joint_production_entry(entry):
			if entry.get(JOINT_PRODUCTION_LINES_FIELD):
				_materialize_joint_production_line_slot_fields(entry)
			for slot in joint_production_output_slots(entry) or ():
				bom_no = entry.get(slot.bom_field) or ""
				item_code = item_by_bom.get(bom_no) or entry.get("item_code") or _("Unknown Item")
				gross_qty = flt(entry.get(slot.gross_field) or 0)
				rejection_qty = flt(entry.get(slot.rejection_field) or 0)
				_add_item_bom_quantity(
					aggregates,
					item_code=item_code,
					bom_no=bom_no,
					total_qty=gross_qty,
					ok_qty=max(gross_qty - rejection_qty, 0),
					rejection_qty=rejection_qty,
				)
			continue
		item_code = entry.get("item_code") or entry.get("fg_item") or _("Unknown Item")
		total_qty, ok_qty, rejection_qty, _total_strokes = _get_entry_summary_quantities(
			entry,
			(parent_quantity_metrics or {}).get(entry.get("name")),
		)
		_add_item_bom_quantity(
			aggregates,
			item_code=item_code,
			bom_no=entry.get("bom_no") or "",
			total_qty=total_qty,
			ok_qty=ok_qty,
			rejection_qty=rejection_qty,
		)
	rows: list[dict] = []
	for aggregate in aggregates.values():
		total_qty = flt(aggregate["total_qty"])
		rows.append(
			{
				"label": aggregate["label"],
				"item_code": aggregate["item_code"],
				"bom_no": aggregate["bom_no"] or None,
				"total_qty": total_qty,
				"ok_qty": flt(aggregate["ok_qty"]),
				"rejection_qty": flt(aggregate["rejection_qty"]),
				"rejection_pct": flt((aggregate["rejection_qty"] / total_qty) * 100) if total_qty > 0 else 0,
			}
		)
	return sorted(
		rows,
		key=lambda row: (
			-flt(row["rejection_qty"]),
			-flt(row["rejection_pct"]),
			flt(row["ok_qty"]),
			row["label"],
		),
	)[:3]


def _add_item_bom_quantity(
	aggregates: dict[str, dict],
	*,
	item_code: str,
	bom_no: str,
	total_qty: float,
	ok_qty: float,
	rejection_qty: float,
) -> None:
	label = f"{item_code} / {bom_no}" if bom_no else f"{item_code} / {_('No BOM')}"
	aggregate = aggregates.setdefault(
		label,
		{
			"label": label,
			"item_code": item_code,
			"bom_no": bom_no,
			"total_qty": 0.0,
			"ok_qty": 0.0,
			"rejection_qty": 0.0,
		},
	)
	aggregate["total_qty"] += total_qty
	aggregate["ok_qty"] += ok_qty
	aggregate["rejection_qty"] += rejection_qty


def _build_completeness_state(
	*,
	shift_status: str | None,
	entry_count: int,
	recorded_production_mins: float,
	planned_usable_mins: float,
) -> dict:
	messages: list[str] = []
	if shift_status == "Running":
		messages.append(_("Running shift summaries are provisional."))
	if entry_count == 0:
		messages.append(_("No production entries are recorded for this shift yet."))
	if (
		shift_status == "Completed"
		and planned_usable_mins > 0
		and (recorded_production_mins / planned_usable_mins) < SHIFT_SUMMARY_COMPLETENESS_MIN_RECORDED_RATIO
	):
		messages.append(_("Recorded production time looks low relative to planned usable time."))
	return {"show_banner": len(messages) > 0, "messages": messages}


def _normalize_planned_loss_time(value: Any) -> str | None:
	# The DB gives timedelta ("8:00:00" as str), the form and inserts give "08:00:00"; compare as time.
	if value is None or value == "":
		return None
	return get_time(value).strftime("%H:%M:%S")


def _format_shift_title_date(value: Any) -> str:
	if hasattr(value, "isoformat"):
		return value.isoformat()
	return str(value)


def _format_shift_title_time(value: Any) -> str:
	if isinstance(value, datetime.timedelta):
		total_seconds = int(value.total_seconds()) % 86400
		hours, remainder = divmod(total_seconds, 3600)
		minutes = remainder // 60
		return f"{hours:02d}:{minutes:02d}"
	if hasattr(value, "strftime"):
		return value.strftime("%H:%M")

	parts = str(value).strip().split(":")
	if len(parts) >= 2:
		return f"{parts[0].zfill(2)}:{parts[1].zfill(2)}"
	return str(value).strip()


def _format_field_value(value: Any, df: Any) -> str:
	"""Display text for a field value in an error message, escaped because it may be user input."""
	return frappe.utils.escape_html(frappe.format(value, df)) if value else ""


def _build_shift_title(
	shift_date: Any,
	planned_start_time: Any,
	shift_end_date: Any,
	planned_end_time: Any,
) -> str:
	if not shift_date:
		return ""

	start_date = _format_shift_title_date(shift_date)
	if not planned_start_time or not planned_end_time:
		return start_date

	end_date = _format_shift_title_date(shift_end_date or shift_date)
	start_time = _format_shift_title_time(planned_start_time)
	end_time = _format_shift_title_time(planned_end_time)
	if end_date != start_date:
		return f"{start_date} {start_time} - {end_date} {end_time}"
	return f"{start_date} {start_time}-{end_time}"


def _planned_loss_signature(row: Any) -> tuple[str | None, str | None, str | None]:
	return (
		getattr(row, "downtime_reason", None),
		_normalize_planned_loss_time(getattr(row, "start_time", None)),
		_normalize_planned_loss_time(getattr(row, "end_time", None)),
	)


def _get_active_downtime_reason_checker() -> Callable[[str], bool]:
	reasons = {reason for reason, _offset, _duration in _SHIFT_START_LOSSES}
	reasons.add(_JH_ACTIVITY_REASON)
	reasons.update(reason for breaks in _FIXED_TIME_BREAKS.values() for reason, _time, _mins in breaks)
	has_is_active_field = bool(frappe.get_meta("Downtime Reason", cached=True).has_field("is_active"))
	rows = frappe.get_all(
		"Downtime Reason",
		filters={"name": ["in", sorted(reasons)]},
		fields=["name", "is_active"] if has_is_active_field else ["name"],
	)
	active = {row.name for row in rows if not has_is_active_field or row.is_active}
	return active.__contains__


def _planned_loss_entry_with_start(
	reason: str,
	start_dt: datetime.datetime,
	end_dt: datetime.datetime,
) -> tuple[datetime.datetime, dict[str, str]]:
	return (
		start_dt,
		{
			"downtime_reason": reason,
			"start_time": start_dt.time().strftime("%H:%M:%S"),
			"end_time": end_dt.time().strftime("%H:%M:%S"),
		},
	)


def _get_jh_activity_entries(
	base: datetime.datetime,
	shift_end: datetime.datetime,
	is_active_reason: Callable[[str], bool],
) -> list[tuple[datetime.datetime, dict[str, str]]]:
	if not is_active_reason(_JH_ACTIVITY_REASON):
		return []
	start_dt = _find_fixed_time_in_window(base, shift_end, _JH_ACTIVITY_FIXED_START_TIME)
	if start_dt is None:
		return []
	end_dt = add_to_date(start_dt, minutes=_JH_ACTIVITY_DURATION_MINS)
	return [_planned_loss_entry_with_start(_JH_ACTIVITY_REASON, start_dt, min(end_dt, shift_end))]


def _get_fixed_time_break_entries(
	base: datetime.datetime,
	shift_end: datetime.datetime,
	duration_hours: int,
	is_active_reason: Callable[[str], bool],
) -> list[tuple[datetime.datetime, dict[str, str]]]:
	entries = []
	for reason, fixed_time, duration_mins in _FIXED_TIME_BREAKS.get(duration_hours, []):
		if not is_active_reason(reason):
			continue
		fixed_time_value = datetime.datetime.strptime(fixed_time, "%H:%M").time()
		start_dt = _find_fixed_time_in_window(base, shift_end, fixed_time_value)
		if start_dt:
			end_dt = min(add_to_date(start_dt, minutes=duration_mins), shift_end)
			if end_dt > start_dt:
				entries.append(_planned_loss_entry_with_start(reason, start_dt, end_dt))
	return entries


def _find_fixed_time_in_window(
	base: datetime.datetime,
	shift_end: datetime.datetime,
	fixed_time_value: datetime.time,
) -> datetime.datetime | None:
	candidates = [
		datetime.datetime.combine(base.date(), fixed_time_value),
		datetime.datetime.combine(base.date() + datetime.timedelta(days=1), fixed_time_value),
	]
	return next((candidate for candidate in candidates if base <= candidate < shift_end), None)


@frappe.whitelist(methods=["GET"])
def get_shift_summary(shift_name: str | None = None) -> dict:
	"""Return structured summary data for the Shift summary tab."""
	if not _shift_readable_or_none(shift_name):
		return _empty_shift_summary()
	for doctype in ("Stock Entry", "BOM", "Downtime Entry"):
		if not frappe.has_permission(doctype, "read"):
			frappe.throw(_("You do not have permission to perform this action."), frappe.PermissionError)
	cached_summary = _get_cached_shift_summary(shift_name)
	if cached_summary is not None:
		return _with_shift_summary_float_precision(cached_summary)

	window = _get_shift_window(shift_name)
	if not window:
		empty_summary = _empty_shift_summary()
		_set_cached_shift_summary(shift_name, empty_summary)
		return empty_summary
	shift, start_dt, end_dt = window

	entry_rows = frappe.get_all(
		"Stock Entry",
		filters={
			"docstatus": 1,
			"purpose": ["in", ["Manufacture", "Repack"]],
			"custom_pea_shift": shift_name,
		},
		fields=[
			"name",
			"purpose",
			"stock_entry_type",
			"fg_completed_qty",
			"custom_pea_rejection_qty",
			"custom_pea_total_strokes",
			"custom_pea_lh_gross_qty",
			"custom_pea_lh_rejection_qty",
			"custom_pea_rh_gross_qty",
			"custom_pea_rh_rejection_qty",
			"custom_pea_lh_bom",
			"custom_pea_rh_bom",
			"custom_pea_is_late_entry",
			"custom_pea_actual_duration_mins",
			"custom_pea_production_time_mins",
			"custom_pea_standard_spm",
			"custom_pea_workstation",
			"bom_no",
		],
		order_by="name asc",
		limit_page_length=0,
	)
	add_stock_entry_type_flags(entry_rows)
	attach_joint_production_lines_to_entries(entry_rows)
	entry_rows = [row for row in entry_rows if is_production_stock_entry(row)]
	entry_names = [row.get("name") for row in entry_rows if row.get("name")]
	parent_quantity_metrics = get_parent_quantity_metrics(entry_names)
	item_by_entry, _item_labels = get_finished_item_maps(entry_names)
	item_by_bom = _item_by_bom_for_entries(entry_rows)
	for row in entry_rows:
		if is_joint_production_entry(row):
			line_items = [
				item_by_bom.get(bom_no)
				for bom_no in _production_entry_bom_names(row)
				if item_by_bom.get(bom_no)
			]
			row["item_code"] = " + ".join(dict.fromkeys(line_items))
			continue
		if is_joint_lh_rh_entry(row):
			lh_bom = row.get("custom_pea_lh_bom") or ""
			rh_bom = row.get("custom_pea_rh_bom") or ""
			row["bom_no"] = " + ".join(value for value in (lh_bom, rh_bom) if value)
			row["item_code"] = " + ".join(
				value for value in (item_by_bom.get(lh_bom), item_by_bom.get(rh_bom)) if value
			)
			continue
		row["item_code"] = item_by_entry.get(row.get("name")) or item_by_bom.get(row.get("bom_no")) or ""
	loss_rows = (
		frappe.get_all(
			"Loss Entry",
			filters={"parenttype": "Stock Entry", "parent": ["in", entry_names]},
			fields=["parent", "downtime_reason", "start_time", "end_time"],
		)
		if entry_names
		else []
	)
	logged_downtime_rows = frappe.get_all(
		"Downtime Entry",
		filters=[
			["custom_pea_shift", "=", shift_name],
			*build_interval_overlap_filters("from_time", "to_time", start_dt, end_dt),
		],
		fields=["name", "downtime", "from_time", "to_time", "custom_pea_downtime_reason"],
		order_by="from_time asc",
		limit_page_length=0,
	)
	from production_entry_app.production_entry_app.overrides.downtime_entry_hooks import (
		get_downtime_reason_labels,
	)

	logged_downtime_reason_labels = get_downtime_reason_labels(
		row.get("custom_pea_downtime_reason") for row in logged_downtime_rows
	)
	planned_loss_rows = frappe.get_all(
		"Loss Entry",
		filters={"parenttype": "Shift", "parent": shift_name},
		fields=["downtime_reason", "start_time", "end_time"],
	)

	entry_count = len(entry_rows)
	late_entry_count = sum(1 for row in entry_rows if row.get("custom_pea_is_late_entry"))
	total_qty = 0.0
	total_strokes = 0.0
	rejection_qty = 0.0
	recorded_production_mins = 0.0
	target_covered_mins = 0.0
	weighted_target_sum = 0.0
	for row in entry_rows:
		entry_total, _entry_ok, entry_rejection, entry_strokes = _get_entry_summary_quantities(
			row,
			parent_quantity_metrics.get(row.get("name")),
		)
		total_qty += entry_total
		total_strokes += entry_strokes
		rejection_qty += entry_rejection
		production_mins = _get_entry_production_minutes(row)
		recorded_production_mins += production_mins
		standard_spm = flt(row.get("custom_pea_standard_spm") or 0)
		if standard_spm > 0 and production_mins > 0:
			target_covered_mins += production_mins
			weighted_target_sum += standard_spm * production_mins

	ok_qty = max(total_qty - rejection_qty, 0)
	rejection_pct = flt((rejection_qty / total_qty) * 100) if total_qty > 0 else 0
	overall_throughput_spm = (total_strokes / recorded_production_mins) if recorded_production_mins > 0 else 0
	overall_ok_spm = (ok_qty / recorded_production_mins) if recorded_production_mins > 0 else 0
	target_coverage_pct = (
		(target_covered_mins / recorded_production_mins) * 100 if recorded_production_mins > 0 else 0
	)
	weighted_target_spm = (weighted_target_sum / target_covered_mins) if target_covered_mins > 0 else 0
	overall_shift_efficiency_pct = (
		flt((overall_throughput_spm / weighted_target_spm) * 100)
		if weighted_target_spm > 0 and target_coverage_pct >= SHIFT_SUMMARY_TARGET_COVERAGE_PCT_MIN
		else None
	)

	unplanned_loss_reason_totals: dict[str, float] = {}
	unplanned_loss_mins = 0.0
	for row in loss_rows:
		reason = row.get("downtime_reason") or _("Unknown")
		duration_mins = get_loss_duration_minutes(row.get("start_time"), row.get("end_time"))
		if duration_mins <= 0:
			continue
		unplanned_loss_mins += duration_mins
		unplanned_loss_reason_totals[reason] = (
			flt(unplanned_loss_reason_totals.get(reason) or 0) + duration_mins
		)

	logged_downtime_reason_totals: dict[str, float] = {}
	logged_downtime_total_mins = 0.0
	for row in logged_downtime_rows:
		reason_code = row.get("custom_pea_downtime_reason")
		reason = logged_downtime_reason_labels.get(reason_code) or reason_code or _("Unknown")
		duration_mins = _get_logged_downtime_minutes(row)
		if duration_mins <= 0:
			continue
		logged_downtime_total_mins += duration_mins
		logged_downtime_reason_totals[reason] = (
			flt(logged_downtime_reason_totals.get(reason) or 0) + duration_mins
		)

	planned_loss_mins = 0.0
	for row in planned_loss_rows:
		planned_loss_mins += get_loss_duration_minutes(row.get("start_time"), row.get("end_time"))
	planned_shift_mins = flt(shift.get("shift_duration") or 0) * 60
	planned_usable_mins = max(planned_shift_mins - planned_loss_mins, 0)

	workstation_rows, best_workstation = _build_workstation_summary_rows(
		entry_rows,
		parent_quantity_metrics,
	)
	summary = {
		"float_precision": get_system_float_precision(),
		"snapshot": {
			"entry_count": entry_count,
			"late_entry_count": late_entry_count,
			"total_qty": flt(total_qty),
			"ok_qty": flt(ok_qty),
			"rejection_qty": flt(rejection_qty),
			"rejection_pct": rejection_pct,
			"recorded_production_mins": flt(recorded_production_mins),
			"overall_throughput_spm": flt(overall_throughput_spm),
			"overall_ok_spm": flt(overall_ok_spm),
			"overall_shift_efficiency_pct": overall_shift_efficiency_pct,
			"target_coverage_pct": flt(target_coverage_pct),
		},
		"losses": {
			"planned_shift_mins": flt(planned_shift_mins),
			"planned_loss_mins": flt(planned_loss_mins),
			"planned_usable_mins": flt(planned_usable_mins),
			"unplanned_loss_mins": flt(unplanned_loss_mins),
			"unplanned_loss_breakdown": _top_reason_rows(unplanned_loss_reason_totals),
		},
		"exceptions": {
			"workstations": workstation_rows,
			"item_boms": _build_item_bom_rows(entry_rows, parent_quantity_metrics, item_by_bom=item_by_bom),
			"unplanned_loss_reasons": _top_reason_rows(unplanned_loss_reason_totals),
		},
		"logged_downtime": {
			"recorded": len(logged_downtime_rows) > 0,
			"entry_count": len(logged_downtime_rows),
			"total_mins": flt(logged_downtime_total_mins),
			"top_reasons": _top_reason_rows(logged_downtime_reason_totals),
		},
		"positive_signal": best_workstation,
		"completeness": _build_completeness_state(
			shift_status=shift.get("status"),
			entry_count=entry_count,
			recorded_production_mins=flt(recorded_production_mins),
			planned_usable_mins=flt(planned_usable_mins),
		),
	}
	_set_cached_shift_summary(shift_name, summary)
	return summary


@frappe.whitelist(methods=["GET"])
def get_shift_aggregate_production_entries(shift_name: str | None = None) -> list[dict]:
	"""Return per-BOM aggregate production values for submitted manufacture entries in a shift."""
	if not _shift_readable_or_none(shift_name):
		return []
	for doctype in ("Stock Entry", "BOM"):
		if not frappe.has_permission(doctype, "read"):
			frappe.throw(_("You do not have permission to perform this action."), frappe.PermissionError)
	float_precision = get_system_float_precision()
	permitted_entries = frappe.get_list(
		"Stock Entry",
		filters={
			"docstatus": 1,
			"purpose": ["in", ["Manufacture", "Repack"]],
			"custom_pea_shift": shift_name,
		},
		fields=[
			"name",
			"purpose",
			"stock_entry_type",
			"bom_no",
			"custom_pea_lh_bom",
			"custom_pea_rh_bom",
			"custom_pea_lh_gross_qty",
			"custom_pea_lh_rejection_qty",
			"custom_pea_rh_gross_qty",
			"custom_pea_rh_rejection_qty",
			"fg_completed_qty",
			"custom_pea_rejection_qty",
			"custom_pea_total_strokes",
			"custom_pea_actual_duration_mins",
			"custom_pea_production_time_mins",
		],
		limit_page_length=0,
	)
	add_stock_entry_type_flags(permitted_entries)
	attach_joint_production_lines_to_entries(permitted_entries)
	permitted_entries = [row for row in permitted_entries if is_production_stock_entry(row)]
	permitted_entry_names = [row.get("name") for row in permitted_entries if row.get("name")]
	if not permitted_entry_names:
		return []
	requested_bom_names = sorted(
		{bom_no for row in permitted_entries for bom_no in _production_entry_bom_names(row) if bom_no}
	)
	permitted_bom_rows = frappe.get_list(
		"BOM",
		filters={"name": ["in", requested_bom_names]},
		fields=["name", "item"],
		limit_page_length=0,
	)
	item_by_bom = {row.get("name"): row.get("item") for row in permitted_bom_rows}

	# Same per-entry quantities as the summary tab, so both tabs agree on Total/OK qty.
	manufacture_entries = [
		row
		for row in permitted_entries
		if row.get("purpose") == "Manufacture" and row.get("bom_no") in item_by_bom
	]
	parent_quantity_metrics = get_parent_quantity_metrics([row.get("name") for row in manufacture_entries])
	manufacture_aggregates: dict[str, dict[str, float]] = {}
	for entry in manufacture_entries:
		quantities = get_entry_output_quantities(
			entry, normal_metrics=parent_quantity_metrics.get(entry.get("name"))
		)
		production_mins = flt(entry.get("custom_pea_production_time_mins"))
		aggregate = manufacture_aggregates.setdefault(
			entry.get("bom_no"),
			{"total_qty": 0.0, "total_reject_qty": 0.0, "total_strokes": 0.0, "mins": 0.0},
		)
		aggregate["total_qty"] += quantities.total_qty
		aggregate["total_reject_qty"] += quantities.rejection_qty
		aggregate["total_strokes"] += flt(entry.get("custom_pea_total_strokes"))
		aggregate["mins"] += (
			production_mins if production_mins > 0 else flt(entry.get("custom_pea_actual_duration_mins"))
		)
	result = [
		_aggregate_row(
			bom_used=bom_no,
			item_code=item_by_bom.get(bom_no) or "",
			aggregate=aggregate,
			float_precision=float_precision,
		)
		for bom_no, aggregate in sorted(manufacture_aggregates.items())
	]

	joint_aggregates: dict[tuple[str, ...], dict[str, float]] = {}
	same_item_aggregates: dict[str, dict[str, float | str]] = {}
	for entry in permitted_entries:
		if is_joint_production_entry(entry):
			_add_same_item_joint_aggregate(same_item_aggregates, entry, item_by_bom)
			continue
		if not is_joint_lh_rh_entry(entry):
			continue
		slots = paired_output_slots(entry) or ()
		boms = [entry.get(slot.bom_field) or "" for slot in slots]
		aggregate = joint_aggregates.setdefault(
			tuple(boms),
			{"total_qty": 0.0, "total_reject_qty": 0.0, "total_strokes": 0.0, "mins": 0.0},
		)
		aggregate["total_qty"] += sum(flt(entry.get(slot.gross_field)) for slot in slots)
		aggregate["total_reject_qty"] += sum(flt(entry.get(slot.rejection_field)) for slot in slots)
		aggregate["total_strokes"] += flt(entry.get("custom_pea_total_strokes"))
		aggregate["mins"] += _get_entry_production_minutes(entry)
	for boms, aggregate in sorted(joint_aggregates.items()):
		result.append(
			_aggregate_row(
				bom_used=" + ".join(bom for bom in boms if bom),
				item_code=" + ".join(item for item in (item_by_bom.get(bom) for bom in boms) if item),
				aggregate=aggregate,
				float_precision=float_precision,
			)
		)
	manufacture_boms = {str(row.get("bom_used") or "") for row in result}
	for bom_no, aggregate in sorted(same_item_aggregates.items()):
		result.append(
			_aggregate_row(
				bom_used=_same_item_aggregate_bom_label(bom_no, manufacture_boms),
				item_code=str(aggregate.get("item_code") or ""),
				aggregate=aggregate,
				float_precision=float_precision,
			)
		)

	return result


def _same_item_aggregate_bom_label(bom_no: str, manufacture_boms: set[str]) -> str:
	if bom_no in manufacture_boms:
		return _("{0} (Joint Production)").format(bom_no)
	return bom_no


def _aggregate_row(
	*,
	bom_used: str,
	item_code: str,
	aggregate: dict,
	float_precision: int,
) -> dict:
	total_qty = flt(aggregate["total_qty"])
	total_reject_qty = flt(aggregate["total_reject_qty"])
	mins = flt(aggregate["mins"])
	return {
		"bom_used": bom_used,
		"item_code": item_code,
		"total_qty": total_qty,
		"total_ok_qty": max(total_qty - total_reject_qty, 0),
		"total_reject_qty": total_reject_qty,
		"avg_spm": flt(aggregate["total_strokes"] / mins) if mins > 0 else 0,
		"float_precision": float_precision,
	}


def _add_same_item_joint_aggregate(
	aggregates: dict[str, dict[str, float | str]],
	entry: dict,
	item_by_bom: dict,
) -> None:
	strokes = flt(entry.get("custom_pea_total_strokes"))
	mins = _get_entry_production_minutes(entry)
	entry_dict = entry if isinstance(entry, dict) else entry.as_dict()
	if entry_dict.get(JOINT_PRODUCTION_LINES_FIELD):
		_materialize_joint_production_line_slot_fields(entry_dict)
	for slot in joint_production_output_slots(entry_dict) or ():
		bom_no = entry_dict.get(slot.bom_field) or ""
		if not bom_no:
			continue
		aggregate = aggregates.setdefault(
			bom_no,
			{
				"item_code": item_by_bom.get(bom_no) or "",
				"total_qty": 0.0,
				"total_reject_qty": 0.0,
				"total_strokes": 0.0,
				"mins": 0.0,
			},
		)
		aggregate["total_qty"] = flt(aggregate["total_qty"]) + flt(entry_dict.get(slot.gross_field))
		aggregate["total_reject_qty"] = flt(aggregate["total_reject_qty"]) + flt(
			entry_dict.get(slot.rejection_field)
		)
		aggregate["total_strokes"] = flt(aggregate["total_strokes"]) + strokes
		aggregate["mins"] = flt(aggregate["mins"]) + mins


def _sanitize_department_for_name(department_name: str) -> str:
	"""Sanitize department name for use in Shift autoname (alphanumeric, hyphen, and underscore only)."""
	if not department_name:
		frappe.throw(_("Department is required."))
	allowed: list[str] = []
	for char in str(department_name).strip():
		if char.isalnum() or char in "-_":
			allowed.append(char)
		else:
			allowed.append("-")
	result = "".join(allowed).strip("-")
	if not result:
		frappe.throw(_("Department name could not be sanitized for naming."))
	return result


def _resolve_department_name_for_shift_naming(department: str) -> str:
	"""Resolve the human-facing Department label to use in Shift names."""
	if not department:
		frappe.throw(_("Department is required."))
	department_name = frappe.db.get_value("Department", department, "department_name")
	if department_name and str(department_name).strip():
		return str(department_name).strip()
	return department


def _rename_to_match_date_and_label(shift: Document) -> None:
	"""Keep the name in step when a Draft's date or label is edited.

	Checks the stored status, so Start Shift on an unsaved date edit renames too. Non-Draft shifts keep their
	name, since stock entries may link to them. rename_doc writes the new name to the database; the
	assignments below only sync the in-memory doc sent back to the form.
	"""
	before = shift.get_doc_before_save()
	if (before and before.status != "Draft") or shift.name.startswith(
		f"SHIFT-{shift.shift_date}.{shift.shift_label}."
	):
		return
	old_name = shift.name
	shift.name = frappe.rename_doc("Shift", old_name, shift._build_name(), force=True, rebuild_search=False)
	for row in shift.get_all_children():
		row.parent = shift.name
	# send_updated_docs returns localname, so the open form follows the rename instead of 404ing.
	shift.localname = old_name


class Shift(Document):
	def autoname(self) -> None:
		"""Format: SHIFT-{shift_date}.{shift_label}.{sequence:04d}."""
		if not self.shift_date or not self.shift_label:
			return
		self.name = self._build_name()

	def on_update(self) -> None:
		_rename_to_match_date_and_label(self)

	def _build_name(self) -> str:
		sequence = _get_next_shift_sequence(self.shift_date)
		return f"SHIFT-{self.shift_date}.{self.shift_label}.{sequence:04d}"

	def before_insert(self) -> None:
		self._set_defaults()
		self._ensure_company()
		self._ensure_branch()
		self.update(get_shift_warehouses(self))

	def validate(self) -> None:
		self._ensure_company()
		self._ensure_branch()
		validate_warehouse_companies([self])
		self._validate_status()
		self._validate_field_locking()
		self._validate_shift_date_not_beyond_tomorrow()
		self._calculate_planned_end_time_and_dates()
		self._set_shift_title()
		# Generated rows may overlap by design; only hand edits are validated.
		if not self._populate_planned_losses_if_needed() and self._planned_losses_changed():
			self._validate_planned_losses()
		self._validate_no_overlapping_shifts()
		self._validate_unique_shift_label_per_date()

	@frappe.whitelist(methods=["POST"])
	def start_shift(self) -> None:
		self._validate_no_other_running_shift()
		self._transition_status(to_status="Running", allowed_from=("Draft",))

	def _validate_no_other_running_shift(self) -> None:
		"""Prevent starting a shift when another shift in the same department and branch is already Running."""
		if not self.department or not self.branch:
			return

		running = frappe.get_all(
			"Shift",
			filters=[
				["status", "=", "Running"],
				["name", "!=", self.name or ""],
				["department", "=", self.department],
				["branch", "=", self.branch],
			],
			fields=["name", "shift_label", "shift_date"],
			limit=1,
		)
		if running:
			s = running[0]
			frappe.throw(
				_("Cannot start shift. {0} ({1}) is already Running.").format(
					frappe.utils.get_link_to_form("Shift", s["name"]),
					s.get("shift_label") or s["name"],
				)
			)

	@frappe.whitelist(methods=["POST"])
	def end_shift(self) -> None:
		self._transition_status(to_status="Completed", allowed_from=("Running",))

	@frappe.whitelist(methods=["POST"])
	def cancel_shift(self) -> None:
		self._validate_no_submitted_entries()
		self._transition_status(to_status="Cancelled", allowed_from=("Draft", "Completed"))

	def _validate_no_submitted_entries(self) -> None:
		entry = DocType("Stock Entry")
		rows = (
			frappe.qb.from_(entry)
			.select(entry.name)
			.where((entry.custom_pea_shift == self.name) & (entry.docstatus == 1))
			.orderby(entry.name)
			.limit(CANCEL_BLOCKER_NAMES_SHOWN)
		).run(pluck="name")
		if not rows:
			return
		count = (
			frappe.qb.from_(entry)
			.select(Count("*"))
			.where((entry.custom_pea_shift == self.name) & (entry.docstatus == 1))
		).run()[0][0]
		frappe.throw(
			_(
				"Cannot cancel Shift {0}: it has {1} submitted Stock Entry(s) linked ({2}). Cancel them first."
			).format(self.name, count, ", ".join(rows))
		)

	def _set_defaults(self) -> None:
		if not self.naming_series:
			# Present for standard naming-series compatibility (even if autoname is `format:`).
			self.naming_series = "SHIFT-"

		if not self.shift_date:
			self.shift_date = today()

		if not self.planned_start_time:
			self.planned_start_time = frappe.utils.nowtime()

		if not self.supervisor:
			self.supervisor = frappe.session.user

		if not self.status:
			self.status = "Draft"

	def _ensure_company(self) -> None:
		if getattr(self, "company", None):
			return

		default_company = frappe.db.get_single_value("Global Defaults", "default_company")
		company_count = frappe.db.count("Company")
		sole_company = None
		if company_count == 1:
			sole_company = frappe.db.get_value("Company", {}, "name", order_by="creation asc")

		self.company = _resolve_shift_company(
			current_company=None,
			default_company=default_company,
			default_exists=bool(default_company and frappe.db.exists("Company", default_company)),
			company_count=company_count,
			sole_company=sole_company,
		)
		if self.company:
			return

		frappe.throw(_("Company is required to create a Shift."))

	def _ensure_branch(self) -> None:
		if getattr(self, "branch", None):
			return

		default_branch = None
		for key in ("branch", "Branch"):
			default_branch = frappe.defaults.get_user_default(key)
			if default_branch:
				break

		self.branch = _resolve_shift_branch(
			current_branch=None,
			default_branch=default_branch,
		)
		if self.branch:
			return

		frappe.throw(_("Branch is required to create a Shift."))

	def _validate_status(self) -> None:
		# A new Shift always starts as Draft, whatever the form, a duplicate or the API sent.
		if self.is_new():
			self.status = "Draft"
			return

		if self.status not in VALID_STATUSES:
			frappe.throw(_("Invalid status value."))

		# Prevent direct edits to status from form/API.
		if self.has_value_changed("status") and not self.flags.get("allow_status_change"):
			frappe.throw(_("Status is system-managed. Use Start Shift / End Shift actions."))

	def _validate_shift_date_not_beyond_tomorrow(self) -> None:
		# Only a new or edited date is checked, so legacy Drafts dated further ahead still save.
		# Test and E2E data is dated 2090+ to stay clear of real shifts, so those sites skip the rule.
		if not self.shift_date or not self.has_value_changed("shift_date"):
			return
		if frappe_in_test() or frappe.conf.get("allow_e2e_tests"):
			return
		latest = getdate(add_days(today(), MAX_SHIFT_DATE_DAYS_AHEAD))
		if getdate(self.shift_date) > latest:
			frappe.throw(
				_("Shift Date {0} is too far ahead. The latest allowed Shift Date is {1}.").format(
					frappe.bold(frappe.utils.escape_html(formatdate(self.shift_date))),
					frappe.bold(frappe.utils.escape_html(formatdate(latest))),
				)
			)

	def _validate_field_locking(self) -> None:
		"""Enforce locking for active and closed shifts.

		shift_duration changes trigger recalculation of planned_end_time, shift_end_date,
		and planned_losses. Completed shifts only permit duration extension; the normal
		overlap guard later rejects extensions that collide with another shift.
		"""
		if self.is_new():
			return

		current_status = self._get_current_status_for_locking()
		if not current_status:
			return

		if current_status == "Running":
			self._validate_running_shift_edits()

		if current_status == "Completed":
			self._validate_completed_shift_edits()

		if current_status == "Cancelled":
			frappe.throw(
				_("Shift in {0} state cannot be modified.").format(
					frappe.bold(frappe.utils.escape_html(str(current_status)))
				)
			)

	def _get_current_status_for_locking(self) -> str | None:
		before = self.get_doc_before_save()
		return before.status if before else frappe.db.get_value("Shift", self.name, "status")

	def _validate_running_shift_edits(self) -> None:
		if self._planned_losses_changed():
			frappe.throw(_("Planned Losses cannot be edited when shift is Running."))
		locked_fields = self._get_locked_scalar_field_changes()
		if locked_fields:
			frappe.throw(
				_(
					"Only shift duration and warehouse fields can be edited when shift is Running. Locked fields changed: {0}."
				).format(self._describe_field_changes(locked_fields))
			)

	def _validate_completed_shift_edits(self) -> None:
		changed_fields = self._get_changed_scalar_fields()
		user_changed_fields = changed_fields - COMPLETED_SHIFT_DURATION_EXTENSION_COMPUTED_FIELDS
		if not changed_fields and not self._planned_losses_changed():
			return
		if (
			user_changed_fields != COMPLETED_SHIFT_DURATION_EXTENSION_USER_FIELDS
			or self._planned_losses_changed()
		):
			locked_fields = user_changed_fields - COMPLETED_SHIFT_DURATION_EXTENSION_USER_FIELDS
			if locked_fields:
				frappe.throw(
					_(
						"Only shift duration extension is allowed when shift is Completed. Locked fields changed: {0}."
					).format(self._describe_field_changes(locked_fields))
				)
			frappe.throw(_("Only shift duration extension is allowed when shift is Completed."))
		if not self._is_shift_duration_extension():
			frappe.throw(_("Shift duration can only be extended after completion, not reduced."))

	def _is_shift_duration_extension(self) -> bool:
		previous_duration = self._get_previous_shift_duration()
		if previous_duration is None:
			return False
		return self._parse_duration_hours(self.shift_duration) > self._parse_duration_hours(previous_duration)

	def _get_previous_shift_duration(self) -> str | None:
		before = self.get_doc_before_save()
		if before:
			return before.shift_duration
		return frappe.db.get_value("Shift", self.name, "shift_duration")

	def _get_locked_scalar_field_changes(self) -> set[str]:
		return self._get_changed_scalar_fields() - RUNNING_SHIFT_MUTABLE_FIELDS

	def _describe_field_changes(self, fieldnames: set[str]) -> str:
		"""Return "Label (old → new)" per field, merging fields that share a label."""
		before = self.get_doc_before_save()
		changes: dict[str, str] = {}
		for fieldname in sorted(fieldnames):
			df = self.meta.get_field(fieldname)
			label = _(df.label)
			if label in changes:
				continue
			old_value = before.get(fieldname) if before else None
			if fieldname == "planned_start_time_input" and not old_value and before:
				# The box was never saved; the form showed the canonical start time.
				old_value = _format_shift_title_time(before.planned_start_time)
			old = _format_field_value(old_value, df)
			new = _format_field_value(self.get(fieldname), df)
			changes[label] = f"{frappe.bold(frappe.utils.escape_html(label))} ({old} → {new})"
		return ", ".join(changes.values())

	def _planned_start_time_input_edited(self) -> bool:
		# The box may only mirror planned_start_time (the form re-syncs it); any other value is an edit.
		helper = (self.planned_start_time_input or "").strip()
		if not helper or not self.has_value_changed("planned_start_time_input"):
			return False
		canonical = _format_shift_title_time(self.planned_start_time) if self.planned_start_time else ""
		return _format_shift_title_time(helper) != canonical

	def _get_changed_scalar_fields(self) -> set[str]:
		# Only check scalar fields via has_value_changed; child tables (e.g. planned_losses)
		# may report false positives after reload due to object identity vs content equality.
		# status is left out: _validate_status guards it, so transitions still get the field locks.
		changed = {
			f.fieldname
			for f in self.meta.get("fields", [])
			if f.fieldtype != "Table" and f.fieldname != "status" and self.has_value_changed(f.fieldname)
		}
		# The form re-syncs the box from planned_start_time; it only counts as changed when it differs.
		if not self._planned_start_time_input_edited():
			changed.discard("planned_start_time_input")
		return changed

	def _planned_losses_changed(self) -> bool:
		"""Return True if planned_losses table content has changed."""
		before = self.get_doc_before_save()
		if not before:
			return bool(self.planned_losses)
		prev = before.get("planned_losses") or []
		curr = self.get("planned_losses") or []
		if len(prev) != len(curr):
			return True
		return any(
			_planned_loss_signature(row) != _planned_loss_signature(prev[i]) for i, row in enumerate(curr)
		)

	def _validate_no_overlapping_shifts(self) -> None:
		"""Prevent overlapping shift time periods (exclude Cancelled)."""
		if not all(
			[
				self.shift_date,
				self.planned_start_time,
				self.shift_end_date,
				self.planned_end_time,
				self.department,
				self.branch,
				self.company,
			]
		):
			return

		my_start = self._combine_date_time(self.shift_date, self.planned_start_time)
		my_end = self._combine_date_time(self.shift_end_date, self.planned_end_time)
		shift = DocType("Shift")
		timestamp = CustomFunction("TIMESTAMP", ["date_col", "time_col"])

		query = (
			frappe.qb.from_(shift)
			.select(shift.name)
			.where(shift.status != "Cancelled")
			.where(shift.department == self.department)
			.where(shift.branch == self.branch)
			.where(shift.company == self.company)
			.where(shift.shift_date >= add_to_date(self.shift_date, days=-1, as_string=True))
			.where(shift.shift_date <= add_to_date(self.shift_date, days=1, as_string=True))
			.where(
				build_interval_overlap_criterion(
					timestamp(shift.shift_date, shift.planned_start_time),
					timestamp(shift.shift_end_date, shift.planned_end_time),
					my_start,
					my_end,
				)
			)
		)
		if self.name:
			query = query.where(shift.name != self.name)

		conflict = query.limit(1).run(as_dict=True)
		if conflict:
			link = frappe.utils.get_link_to_form("Shift", conflict[0]["name"])
			frappe.throw(_("Shift time overlaps with {0}.").format(link))

	def _validate_unique_shift_label_per_date(self) -> None:
		"""Enforce unique shift_label per shift_date within the same department and branch."""
		if not self.shift_date or not self.shift_label or not self.department or not self.branch:
			return

		filters = [
			["shift_date", "=", self.shift_date],
			["shift_label", "=", self.shift_label],
			["department", "=", self.department],
			["branch", "=", self.branch],
			["status", "!=", "Cancelled"],
		]
		if not self.is_new():
			filters.append(["name", "!=", self.name])

		existing = frappe.get_all("Shift", filters=filters, limit=1)
		if existing:
			frappe.throw(
				_("Shift {0} already exists for date {1}.").format(
					frappe.bold(frappe.utils.escape_html(str(self.shift_label))),
					frappe.bold(frappe.utils.escape_html(str(self.shift_date))),
				)
			)

	def _transition_status(self, *, to_status: str, allowed_from: tuple[str, ...]) -> None:
		if self.is_new():
			frappe.throw(_("Please save the Shift before changing status."))

		# The doc may be rebuilt from client JSON (run_doc_method), so trust only the stored status.
		stored_status = frappe.db.get_value("Shift", self.name, "status", for_update=True)
		if stored_status not in allowed_from:
			frappe.throw(
				_("Invalid status transition from {0} to {1}.").format(
					frappe.bold(frappe.utils.escape_html(str(stored_status))),
					frappe.bold(frappe.utils.escape_html(str(to_status))),
				)
			)

		self.flags.allow_status_change = True
		self.status = to_status
		try:
			self.save()
		finally:
			self.flags.allow_status_change = False
		self.add_comment(
			"Info",
			_("Status changed to {0} by {1}").format(
				frappe.bold(frappe.utils.escape_html(str(to_status))),
				frappe.bold(frappe.utils.escape_html(str(frappe.session.user))),
			),
		)

		if to_status == "Running":
			_send_shift_notification(
				self,
				event="start",
				subject=_("Shift {0} has been started.").format(
					frappe.bold(frappe.utils.escape_html(str(self.name)))
				),
			)
		elif to_status == "Completed":
			_send_shift_notification(
				self,
				event="end",
				subject=_("Shift {0} has been completed.").format(
					frappe.bold(frappe.utils.escape_html(str(self.name)))
				),
			)

	def _calculate_planned_end_time_and_dates(self) -> None:
		if not self.planned_start_time or not self.shift_duration or not self.shift_date:
			return

		duration_hours = self._parse_duration_hours(self.shift_duration)
		start_dt = self._combine_date_time(self.shift_date, self.planned_start_time)
		end_dt = add_to_date(start_dt, hours=duration_hours)

		# store as Time + Date fields
		self.planned_end_time = end_dt.time().strftime("%H:%M:%S")
		self.shift_end_date = end_dt.date().isoformat()

	def _set_shift_title(self) -> None:
		self.shift_title = _build_shift_title(
			self.shift_date,
			self.planned_start_time,
			self.shift_end_date,
			self.planned_end_time,
		)

	def _parse_duration_hours(self, shift_duration: str) -> int:
		try:
			duration = int(str(shift_duration).strip())
		except ValueError:
			frappe.throw(
				_("Invalid Shift Duration: {0}. Valid options are: {1}.").format(
					shift_duration, ", ".join(str(value) for value in sorted(VALID_SHIFT_DURATIONS))
				)
			)

		if duration not in VALID_SHIFT_DURATIONS:
			frappe.throw(
				_("Shift Duration must be one of: {0}.").format(
					", ".join(str(value) for value in sorted(VALID_SHIFT_DURATIONS))
				)
			)

		return duration

	def _combine_date_time(self, date_value: str, time_value: str) -> datetime.datetime:
		return combine_date_time(date_value, time_value)

	def _validate_planned_losses(self) -> None:
		"""Planned-loss rows must sit inside the shift window, not overlap, and not fill the shift."""
		if not self.planned_losses or not self.shift_end_date or not self.planned_end_time:
			return
		# Row times are stored to the second, but planned_start_time may carry microseconds.
		window_start = self._combine_date_time(self.shift_date, self.planned_start_time).replace(
			microsecond=0
		)
		window_end = self._combine_date_time(self.shift_end_date, self.planned_end_time).replace(
			microsecond=0
		)
		resolved: list[tuple[datetime.datetime, datetime.datetime, Any]] = []
		for row in self.planned_losses:
			if not row.start_time or not row.end_time:
				continue
			interval = resolve_time_interval_in_window(row.start_time, row.end_time, window_start, window_end)
			if (
				not interval
				or interval[0] < window_start
				or interval[1] > window_end
				or get_time(row.end_time) == get_time(row.start_time)
			):
				frappe.throw(
					_(
						"Row {0}: planned loss {1} to {2} must end after it starts and lie within the shift window {3} to {4}."
					).format(row.idx, row.start_time, row.end_time, window_start.time(), window_end.time())
				)
			resolved.append((interval[0], interval[1], row))

		resolved.sort(key=lambda item: item[0])
		for (_prev_start, prev_end, prev_row), (next_start, _next_end, next_row) in pairwise(resolved):
			if next_start < prev_end:
				frappe.throw(
					_("Row {0} and Row {1}: planned loss times overlap.").format(prev_row.idx, next_row.idx)
				)
		total_mins = sum(get_interval_minutes(start, end) for start, end, _row in resolved)
		if total_mins >= get_interval_minutes(window_start, window_end):
			frappe.throw(
				_("Total planned loss ({0} mins) must be less than the shift duration.").format(total_mins)
			)

	def _populate_planned_losses_if_needed(self) -> bool:
		"""Auto-populate planned_losses when shift_duration, planned_start_time, or shift_date changes.

		Also repopulates when a Running shift's duration is changed (allowed by _validate_field_locking).
		Returns True when rows were regenerated.
		"""
		if not self.shift_duration or not self.planned_start_time or not self.shift_date:
			return False

		should_populate = (
			self.is_new()
			or self.has_value_changed("shift_duration")
			or self.has_value_changed("planned_start_time")
			or self.has_value_changed("shift_date")
		)
		if not should_populate:
			return False

		self._populate_planned_losses()
		return True

	def _populate_planned_losses(self) -> None:
		"""Populate planned_losses based on shift duration and planned_start_time."""
		base = self._combine_date_time(self.shift_date, self.planned_start_time)
		duration_hours = self._parse_duration_hours(self.shift_duration)
		shift_end = add_to_date(base, hours=duration_hours)
		is_active_reason = _get_active_downtime_reason_checker()
		entries_with_start: list[tuple[datetime.datetime, dict]] = []

		for reason, offset_mins, duration_mins in _SHIFT_START_LOSSES:
			if not is_active_reason(reason):
				continue
			start_dt = add_to_date(base, minutes=offset_mins)
			end_dt = add_to_date(start_dt, minutes=duration_mins)
			entries_with_start.append(_planned_loss_entry_with_start(reason, start_dt, end_dt))

		entries_with_start.extend(_get_jh_activity_entries(base, shift_end, is_active_reason))
		entries_with_start.extend(
			_get_fixed_time_break_entries(base, shift_end, duration_hours, is_active_reason)
		)

		entries = [row for _, row in sorted(entries_with_start, key=lambda pair: pair[0])]

		self.planned_losses = []
		for row in entries:
			self.append("planned_losses", row)
