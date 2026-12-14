from __future__ import annotations

from types import ModuleType
from unittest.mock import patch

import frappe
from frappe.desk.query_report import run as run_query_report
from frappe.permissions import add_user_permission
from frappe.tests.utils import FrappeTestCase

from production_entry_app.production_entry_app.report import report_utils
from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor import (
	daily_strokes_spm_monitor,
)
from production_entry_app.production_entry_app.report.item_bom_rejection_hotspots import (
	item_bom_rejection_hotspots,
)
from production_entry_app.production_entry_app.report.item_bom_rework_hotspots import (
	item_bom_rework_hotspots,
)
from production_entry_app.production_entry_app.report.monthly_production_oee_report import (
	monthly_production_oee_report,
)
from production_entry_app.production_entry_app.report.pending_rework import pending_rework
from production_entry_app.production_entry_app.report.production_oee_report import production_oee_report
from production_entry_app.production_entry_app.report.workstation_efficiency_report import (
	workstation_efficiency_report,
)
from production_entry_app.production_entry_app.report.workstation_rejection_reason_matrix import (
	workstation_rejection_reason_matrix,
)
from production_entry_app.production_entry_app.report.workstation_rework_reason_matrix import (
	workstation_rework_reason_matrix,
)
from production_entry_app.production_entry_app.test_native_permissions import _ensure_user_with_exact_roles
from production_entry_app.production_entry_app.utils.test_bootstrap import (
	ensure_item,
	ensure_operation,
	ensure_workstation,
)

DATES = {"from_date": "2026-11-01", "to_date": "2026-11-30"}


def _chart(report: ModuleType, rows: list[dict], source: str = "_get_rows") -> dict | None:
	"""The chart `report` returns when its row builder yields `rows`."""
	with patch.object(report, source, return_value=rows):
		return report.execute(DATES)[3]


def _values(chart: dict) -> dict[str, list[float]]:
	return {dataset["name"]: dataset["values"] for dataset in chart["data"]["datasets"]}


def _oee_row(day: str, *, strokes: float, available: float) -> dict:
	"""A workstation that ran 5 h at 10 standard SPM and made one part per stroke, 10% rejected."""
	return {
		**dict.fromkeys(production_oee_report.OEE_SUM_FIELDS, 0.0),
		"day": day,
		"total_strokes": strokes,
		"quality_total": strokes,
		"rejection": strokes / 10,
		"avl_time_hrs": available,
		"running_time": 5.0,
		"production_mins_sum": 300.0,
		"standard_spm_weighted_sum": 3000.0,
	}


class TestReportCharts(FrappeTestCase):
	def test_oee_chart_recomputes_each_days_rates_from_summed_bases(self) -> None:
		rows = [
			_oee_row("2026-11-01", strokes=3000, available=10),
			_oee_row("2026-11-01", strokes=1500, available=30),
			_oee_row("2026-11-02", strokes=3000, available=5),
		]
		chart = _chart(production_oee_report, rows, "get_rows_with_rollup_bases")

		self.assertEqual((chart["type"], chart["fieldtype"]), ("line", "Percent"))
		self.assertEqual(chart["data"]["labels"], ["2026-11-01", "2026-11-02"])
		values = _values(chart)
		# 10 h of 40 h, not the 33.3% average of the two workstations.
		self.assertEqual(values["Availability (A)"], [25.0, 100.0])
		self.assertEqual(values["Productivity (P)"], [75.0, 100.0])
		self.assertEqual(values["Quality (Q)"], [90.0, 90.0])
		self.assertEqual(values["OEE %"], [16.875, 90.0])

	def test_oee_chart_uses_bars_for_one_day(self) -> None:
		# Frappe draws nothing for a line with one point.
		rows = [_oee_row("2026-11-01", strokes=3000, available=10)]
		self.assertEqual(_chart(production_oee_report, rows, "get_rows_with_rollup_bases")["type"], "bar")

	def test_workstation_charts_show_the_eight_lowest_that_can_be_rated(self) -> None:
		for report, rate_field, spm_field in (
			(workstation_efficiency_report, "workstation_efficiency_pct", "standard_spm"),
			(monthly_production_oee_report, "oee_mult_pct", "std_spm"),
		):
			with self.subTest(report=report.__name__):
				rows = [{"workstation": f"WS {n}", rate_field: 100.0 - n, spm_field: 10} for n in range(10)]
				rows.append({"workstation": "No Standard", rate_field: 0.0, spm_field: 0})
				if report is workstation_efficiency_report:
					rows.append({"workstation": "Overall", rate_field: 1.0, spm_field: 10, "is_overall": 1})
					chart = _chart(report, rows)
				else:
					with (
						patch.object(report, "_get_rows", return_value=rows),
						patch.object(
							report.daily_oee, "build_oee_overall_row", return_value={"is_overall": 1}
						),
					):
						chart = report.execute({"year": 2026, "month": 11})[3]
				self.assertEqual(chart["data"]["labels"], [f"WS {n}" for n in range(9, 1, -1)])
				self.assertEqual(list(_values(chart).values()), [[float(n) for n in range(91, 99)]])
				self.assertEqual(chart["fieldtype"], "Percent")

	def test_workstation_efficiency_chart_marks_the_standard(self) -> None:
		rows = [{"workstation": "WS", "workstation_efficiency_pct": 80.0, "standard_spm": 10}]
		markers = _chart(workstation_efficiency_report, rows)["data"]["yMarkers"]
		self.assertEqual([marker["value"] for marker in markers], [100])

	def test_item_charts_add_up_an_item_and_show_the_top_five(self) -> None:
		for report, field in (
			(item_bom_rejection_hotspots, "rejection_qty"),
			(item_bom_rework_hotspots, "rework_qty"),
		):
			with self.subTest(report=report.__name__):
				rows = [{"item_code": f"ITEM-{n}", field: float(n)} for n in range(7)]
				rows += [
					{"item_code": "ITEM-1", field: 9.0},
					{"item_code": "Overall", field: 30.0, "is_overall": 1},
				]
				chart = _chart(report, rows)
				self.assertEqual(chart["data"]["labels"], ["ITEM-1", "ITEM-6", "ITEM-5", "ITEM-4", "ITEM-3"])
				self.assertEqual(list(_values(chart).values()), [[10.0, 6.0, 5.0, 4.0, 3.0]])

	def test_pending_rework_chart_counts_pools_not_their_source_entries(self) -> None:
		rows = [
			{"item_code": "A", "branch": "North", "derived_pending_qty": 4.0, "indent": 0},
			{"item_code": "A", "source_entry": "SE-1", "flagged_rework_qty": 50.0, "indent": 1},
			{"item_code": "A", "branch": "South", "derived_pending_qty": 3.0, "indent": 0},
			{"item_code": "B", "branch": "North", "derived_pending_qty": 9.0, "indent": 0},
		]
		chart = _chart(pending_rework, rows)
		self.assertEqual(chart["data"]["labels"], ["B", "A"])
		self.assertEqual(list(_values(chart).values()), [[9.0, 7.0]])

	def test_matrix_charts_stack_top_reasons_and_keep_the_rest_as_other(self) -> None:
		reasons = ["Crack", "Dent", "Burr", "Scratch", "Other", "Bend"]
		for report, total_field in (
			(workstation_rejection_reason_matrix, "total_rejection_qty"),
			(workstation_rework_reason_matrix, "total_rework_qty"),
		):
			with self.subTest(report=report.__name__):
				rows = [
					{
						"workstation": f"WS {n}",
						"entries": 1,
						# 2.5 belongs to reasons below the table's own Top N.
						total_field: 6.0 * n + 2.5,
						**{f"reason_{i + 1}": float(n) for i in range(len(reasons))},
					}
					for n in range(1, 10)
				]
				with patch.object(report_utils, "get_reason_matrix_rows", return_value=(rows, reasons)):
					chart = report.execute(DATES)[3]
				self.assertEqual(chart["data"]["labels"], [f"WS {n}" for n in range(9, 1, -1)])
				self.assertEqual(chart["barOptions"]["stacked"], 1)
				names = [dataset["name"] for dataset in chart["data"]["datasets"]]
				self.assertEqual(names, [*reasons[:5], "Other Reasons"])
				# Each stack is as tall as the workstation's total.
				stacks = zip(*(dataset["values"] for dataset in chart["data"]["datasets"]), strict=True)
				self.assertEqual([sum(stack) for stack in stacks], [6.0 * n + 2.5 for n in range(9, 1, -1)])

	def test_matrix_chart_has_no_other_series_when_five_reasons_cover_everything(self) -> None:
		rows = [
			{"workstation": "WS", "entries": 1, "total_rejection_qty": 0.3, "reason_1": 0.1, "reason_2": 0.2}
		]
		with patch.object(report_utils, "get_reason_matrix_rows", return_value=(rows, ["Crack", "Dent"])):
			chart = workstation_rejection_reason_matrix.execute(DATES)[3]
		self.assertEqual(_values(chart), {"Crack": [0.1], "Dent": [0.2]})

	def test_daily_strokes_chart_adds_up_each_day(self) -> None:
		rows = [
			{"date": "2026-11-01", "operator": "A", "total_strokes": 100.0},
			{"date": "2026-11-01", "operator": "B", "total_strokes": 50.0},
			{"date": "2026-11-02", "operator": "A", "total_strokes": 70.0},
			{"date": "Overall", "total_strokes": 220.0, "is_overall": 1},
		]
		chart = _chart(daily_strokes_spm_monitor, rows)
		self.assertEqual(chart["data"]["labels"], ["2026-11-01", "2026-11-02"])
		self.assertEqual(list(_values(chart).values()), [[150.0, 70.0]])

	def test_charts_leave_out_rows_frappe_hides_from_the_table(self) -> None:
		user = f"test_chart_{frappe.generate_hash(length=6)}@example.com"
		# Commits, so it runs before the records below are created.
		_ensure_user_with_exact_roles(user, ("PEA User", "Stock User", "Manufacturing User"))
		own, hidden = "_PEA Chart Own", "_PEA Chart Hidden"
		for name in (own, hidden):
			ensure_item(name)
			ensure_operation(name)
			ensure_workstation(name, 10)
		for doctype in ("Item", "Operation", "Workstation"):
			add_user_permission(doctype, own, user)

		for name, report, link_field, values in (
			("Item BOM Rejection Hotspots", item_bom_rejection_hotspots, "item_code", {"rejection_qty": 5.0}),
			("Item BOM Rework Hotspots", item_bom_rework_hotspots, "item_code", {"rework_qty": 5.0}),
			("Pending Rework", pending_rework, "item_code", {"derived_pending_qty": 5.0, "indent": 0}),
			(
				"Workstation Efficiency Report",
				workstation_efficiency_report,
				"workstation",
				{"workstation_efficiency_pct": 5.0, "standard_spm": 10.0},
			),
			(
				"Daily Strokes SPM Monitor",
				daily_strokes_spm_monitor,
				"operation",
				{"date": "2026-11-01", "total_strokes": 5.0},
			),
		):
			with self.subTest(report=name):
				rows = [{link_field: own, **values}, {link_field: hidden, **values}]
				try:
					frappe.set_user(user)
					with patch.object(report, "_get_rows", return_value=rows):
						result = run_query_report(name, filters=dict(DATES), ignore_prepared_report=True)
				finally:
					frappe.set_user("Administrator")
				self.assertEqual([r[link_field] for r in result["result"] if link_field in r], [own])
				self.assertEqual(list(_values(result["chart"]).values()), [[5.0]])

	def test_reports_without_rows_have_no_chart(self) -> None:
		for report in (
			workstation_efficiency_report,
			item_bom_rejection_hotspots,
			item_bom_rework_hotspots,
			daily_strokes_spm_monitor,
			pending_rework,
		):
			with self.subTest(report=report.__name__):
				self.assertIsNone(_chart(report, []))
		self.assertIsNone(_chart(production_oee_report, [], "get_rows_with_rollup_bases"))
		with patch.object(monthly_production_oee_report, "_get_rows", return_value=[]):
			self.assertIsNone(monthly_production_oee_report.execute({"year": 2026, "month": 11})[3])
		with patch.object(report_utils, "get_reason_matrix_rows", return_value=([], [])):
			self.assertIsNone(workstation_rejection_reason_matrix.execute(DATES)[3])
