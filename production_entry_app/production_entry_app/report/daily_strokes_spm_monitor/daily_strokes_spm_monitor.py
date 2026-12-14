from __future__ import annotations

from collections import defaultdict

from frappe import _
from frappe.utils import flt

from production_entry_app.production_entry_app.report.report_utils import (
	MINUTES_PER_HOUR,
	apply_system_precision,
	build_chart,
	build_overall_row,
	build_stock_entry_filters,
	get_entry_production_minutes,
	get_entry_report_operation,
	get_entry_total_strokes,
	get_parent_loss_metrics,
	get_parent_quantity_metrics,
	get_period_labels,
	get_visible_rows,
	iter_stock_entries_in_chunks,
	safe_ratio,
	sum_rows,
)


def execute(filters: dict | None = None) -> tuple[list[dict], list[dict], None, dict | None]:
	filters = filters or {}
	columns = _get_columns(filters)
	rows = _get_rows(filters)
	return columns, rows, None, _get_chart(get_visible_rows(columns, rows))


def _get_chart(rows: list[dict]) -> dict | None:
	strokes_by_day: defaultdict[str, float] = defaultdict(float)
	for row in rows:
		if not row.get("is_overall"):
			strokes_by_day[row["date"]] += row["total_strokes"]
	if not strokes_by_day:
		return None
	title = _("Total Strokes")
	return build_chart(
		get_period_labels(list(strokes_by_day)), [(title, list(strokes_by_day.values()))], title=title
	)


def _get_columns(filters: dict) -> list[dict]:
	columns: list[dict] = [
		{"label": _("Date"), "fieldname": "date", "fieldtype": "Date", "width": 120},
	]
	if not filters.get("custom_pea_operator"):
		columns.append({"label": _("Operator"), "fieldname": "operator", "fieldtype": "Data", "width": 150})
	columns.append(
		{
			"label": _("Operation"),
			"fieldname": "operation",
			"fieldtype": "Link",
			"options": "Operation",
			"width": 150,
		}
	)
	columns.extend(
		[
			{
				"label": _("Setup Time (Hrs.)"),
				"fieldname": "setup_time_hrs",
				"fieldtype": "Float",
				"width": 130,
			},
			{
				"label": _("Loss Time (Hrs.)"),
				"fieldname": "loss_time_hrs",
				"fieldtype": "Float",
				"width": 130,
			},
			{
				"label": _("Prod. Time (Hrs.)"),
				"fieldname": "prod_time_hrs",
				"fieldtype": "Float",
				"width": 130,
			},
			{"label": _("Total Strokes"), "fieldname": "total_strokes", "fieldtype": "Float", "width": 120},
			{"label": _("SPM"), "fieldname": "spm", "fieldtype": "Float", "width": 90},
			{"label": _("Rejection"), "fieldname": "rejection", "fieldtype": "Float", "width": 100},
			{"label": _("Rework"), "fieldname": "rework", "fieldtype": "Float", "width": 100},
		]
	)
	return apply_system_precision(columns)


def _get_rows(filters: dict) -> list[dict]:
	db_filters = build_stock_entry_filters(
		filters,
		filter_keys=("custom_pea_operator", "custom_pea_operation"),
	)
	group_by_operator = not filters.get("custom_pea_operator")

	# Aggregate by group key
	aggregates: dict[tuple, dict] = {}
	has_entries = False
	for entries in iter_stock_entries_in_chunks(
		db_filters,
		[
			"name",
			"posting_date",
			"custom_pea_operator",
			"fg_completed_qty",
			"custom_pea_rejection_qty",
			"custom_pea_rework_qty",
			"custom_pea_actual_duration_mins",
			"custom_pea_production_time_mins",
			"custom_pea_operation",
		],
		order_by="posting_date asc, name asc",
	):
		has_entries = True
		entry_names = [e.get("name") for e in entries if e.get("name")]
		parent_quantity_metrics = get_parent_quantity_metrics(entry_names, include_rework=True)
		parent_loss_metrics = get_parent_loss_metrics(entry_names)
		rejection_qty_map = {
			parent: flt(metrics.get("rejection_qty") or 0)
			for parent, metrics in parent_quantity_metrics.items()
		}

		for entry in entries:
			production_date = str(entry.get("production_date") or "")
			if not production_date:
				continue
			operator = entry.get("custom_pea_operator") or _("Unassigned")
			operation = get_entry_report_operation(entry)
			group_key = (
				(production_date, operator, operation) if group_by_operator else (production_date, operation)
			)

			if group_key not in aggregates:
				agg: dict = {
					"date": production_date,
					"operation": operation,
					"setup_time_hrs": 0.0,
					"loss_time_hrs": 0.0,
					"prod_time_hrs": 0.0,
					"total_strokes": 0.0,
					"rejection": 0.0,
					"rework": 0.0,
				}
				if group_by_operator:
					agg["operator"] = operator
				aggregates[group_key] = agg

			agg = aggregates[group_key]
			entry_name = entry.get("name")
			entry_metrics = parent_quantity_metrics.get(entry_name or "", {})
			loss_metrics = parent_loss_metrics.get(entry_name or "", {})
			setup_mins = float(loss_metrics.get("setup_mins") or 0)
			loss_mins = float(loss_metrics.get("loss_mins") or 0)
			setup_hrs = setup_mins / MINUTES_PER_HOUR
			loss_hrs = loss_mins / MINUTES_PER_HOUR
			rework_qty = float(entry.get("custom_pea_rework_qty") or entry_metrics.get("rework_qty") or 0)
			total_strokes, rejection_qty = get_entry_total_strokes(
				entry,
				rejection_qty_map=rejection_qty_map,
			)
			production_time_mins = get_entry_production_minutes(entry)
			production_time_hrs = (
				(production_time_mins / MINUTES_PER_HOUR) if production_time_mins > 0 else 0.0
			)

			agg["setup_time_hrs"] += setup_hrs
			agg["loss_time_hrs"] += loss_hrs
			agg["prod_time_hrs"] += production_time_hrs
			agg["total_strokes"] += total_strokes
			agg["rejection"] += rejection_qty
			agg["rework"] += rework_qty

	if not has_entries:
		return []

	# Build sorted rows
	rows: list[dict] = []
	for key in sorted(aggregates):
		agg = aggregates[key]
		setup_hrs = float(agg["setup_time_hrs"])
		loss_hrs = float(agg["loss_time_hrs"])
		prod_hrs = float(agg["prod_time_hrs"])
		strokes = float(agg["total_strokes"])
		rejection = float(agg["rejection"])
		rework = float(agg["rework"])
		spm = safe_ratio(strokes, prod_hrs * MINUTES_PER_HOUR)

		row: dict = {"date": agg["date"], "operation": agg.get("operation") or None}
		if group_by_operator:
			row["operator"] = agg.get("operator", "")
		row["setup_time_hrs"] = setup_hrs
		row["loss_time_hrs"] = loss_hrs
		row["prod_time_hrs"] = prod_hrs
		row["total_strokes"] = strokes
		row["spm"] = spm
		row["rejection"] = rejection
		row["rework"] = rework
		rows.append(row)

	if rows:
		rows.append(_build_overall_row(rows, group_by_operator))

	return rows


def _build_overall_row(rows: list[dict], group_by_operator: bool) -> dict:
	totals = sum_rows(
		rows, ("setup_time_hrs", "loss_time_hrs", "prod_time_hrs", "total_strokes", "rejection", "rework")
	)
	return build_overall_row(
		"date",
		operation="",
		**({"operator": ""} if group_by_operator else {}),
		**totals,
		spm=safe_ratio(totals["total_strokes"], totals["prod_time_hrs"] * MINUTES_PER_HOUR),
	)
