from __future__ import annotations

from frappe import _

from production_entry_app.production_entry_app.report.report_utils import (
	apply_system_precision,
	get_item_bom_quality_hotspot_rows,
	get_top_items_chart,
	get_visible_rows,
	new_interactive_report_timeout_guard,
)


def execute(filters: dict | None = None) -> tuple[list[dict], list[dict], None, dict | None]:
	filters = filters or {}
	columns = _get_columns()
	rows = _get_rows(
		filters,
		timeout_guard=new_interactive_report_timeout_guard(_("Item BOM Rejection Hotspots Report")),
	)
	chart = get_top_items_chart(
		get_visible_rows(columns, rows), "rejection_qty", _("Items with the Most Rejections")
	)
	return columns, rows, None, chart


def _get_columns() -> list[dict]:
	return apply_system_precision(
		[
			{
				"label": _("Item Code"),
				"fieldname": "item_code",
				"fieldtype": "Link",
				"options": "Item",
				"width": 180,
			},
			{"label": _("BOM"), "fieldname": "bom_no", "fieldtype": "Link", "options": "BOM", "width": 220},
			{"label": _("Entries"), "fieldname": "entries", "fieldtype": "Int", "width": 90},
			{"label": _("Total Qty"), "fieldname": "total_qty", "fieldtype": "Float", "width": 120},
			{"label": _("Rejection Qty"), "fieldname": "rejection_qty", "fieldtype": "Float", "width": 130},
			{
				"label": _("Rejection Rate %"),
				"fieldname": "rejection_rate_pct",
				"fieldtype": "Percent",
				"width": 150,
			},
			{
				"label": _("Dominant Reason"),
				"fieldname": "dominant_reason",
				"fieldtype": "Data",
				"width": 240,
			},
		]
	)


def _get_rows(filters: dict, timeout_guard) -> list[dict]:
	return get_item_bom_quality_hotspot_rows(
		filters,
		is_rework=False,
		quantity_field="rejection_qty",
		rate_field="rejection_rate_pct",
		timeout_guard=timeout_guard,
	)
