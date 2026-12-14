from __future__ import annotations

import datetime
import importlib
import json
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import frappe
from frappe.desk.query_report import run as run_query_report
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

from production_entry_app.production_entry_app.doctype.shift.shift import invalidate_shift_summary_cache
from production_entry_app.production_entry_app.joint_production import (
	JOINT_LH_RH_STOCK_ENTRY_TYPE,
	JOINT_PRODUCTION_LINES_FIELD,
	JOINT_PRODUCTION_STOCK_ENTRY_TYPE,
)
from production_entry_app.production_entry_app.overrides.test_stock_entry_hooks import (
	_append_rejection_breakup_rows,
	_create_manufacture_stock_entry,
	_ensure_item_die_tool_fields,
	_ensure_rejection_breakup_custom_field,
	_ensure_rejection_breakup_doctype,
	_ensure_rejection_reason_doctype,
	_ensure_rejection_reasons,
	_ensure_stock_entry_metric_fields,
	_get_or_create_item,
	_get_or_create_warehouse,
	_set_shift_buffers,
)
from production_entry_app.production_entry_app.report.report_utils import (
	get_entry_report_operation,
	get_stock_entries_for_bom,
)
from production_entry_app.production_entry_app.utils.downtime_reason_seed import (
	ensure_downtime_reason,
)
from production_entry_app.production_entry_app.utils.test_bootstrap import (
	ensure_operation,
	get_company_abbr,
	resolve_test_company,
	save_test_user,
)


class TestProductionReports(FrappeTestCase):
	def test_report_access_metadata_is_source_controlled_not_runtime_synced(self) -> None:
		"""Report JSON should be the source of truth for report roles."""
		report_root = Path(__file__).parent
		for report_path in report_root.glob("*/*.json"):
			with self.subTest(report=report_path.parent.name):
				report_schema = json.loads(report_path.read_text())
				self.assertEqual(report_schema["ref_doctype"], "Shift")
				self.assertEqual(
					[role["role"] for role in report_schema.get("roles", [])],
					[
						"System Manager",
						"PEA User",
						"PEA Read Only",
					],
				)

	def test_report_metadata_keeps_prepared_report_source_value(self) -> None:
		report_root = Path(__file__).parent
		for report_path in report_root.glob("*/*.json"):
			with self.subTest(report=report_path.parent.name):
				report_schema = json.loads(report_path.read_text())
				self.assertEqual(report_schema["prepared_report"], 0)

	def _assert_column_precision(
		self, columns: list[dict], fieldnames: tuple[str, ...], expected_precision: int
	) -> None:
		columns_by_field = {column["fieldname"]: column for column in columns}
		for fieldname in fieldnames:
			self.assertEqual(columns_by_field[fieldname]["precision"], expected_precision)

	def _assert_oee_column_labels(self, columns: list[dict]) -> None:
		oee_columns = [column for column in columns if column["fieldname"].startswith("oee")]
		self.assertEqual([column["label"] for column in oee_columns], ["Avg. OEE", "OEE %"])

	@classmethod
	def _ensure_base_fixtures(cls) -> None:
		if not frappe.get_meta("Loss Entry", cached=True).has_field("shift"):
			frappe.reload_doc("production_entry_app", "doctype", "loss_entry")
			frappe.clear_cache(doctype="Loss Entry")
		_ensure_rejection_breakup_doctype()
		_ensure_rejection_reason_doctype()
		_ensure_rejection_reasons()
		_ensure_rejection_breakup_custom_field()
		_ensure_stock_entry_metric_fields()
		_ensure_item_die_tool_fields()
		for code in ("00", "01", "05", "10", "13", "14", "19", "20", "21"):
			ensure_downtime_reason(code)

		cls.company = resolve_test_company()
		abbr = get_company_abbr(cls.company)
		cls.wip_warehouse = _get_or_create_warehouse(f"WIP Report - {abbr}", cls.company)
		cls.rm_warehouse = _get_or_create_warehouse(f"RM Report - {abbr}", cls.company)
		cls.fg_warehouse = _get_or_create_warehouse(f"FG Report - {abbr}", cls.company)
		cls.rejection_warehouse = _get_or_create_warehouse(f"RJ Report - {abbr}", cls.company)
		frappe.db.set_value(
			"Warehouse", cls.rejection_warehouse, "is_rejected_warehouse", 1, update_modified=False
		)

		cls.fg_item = _get_or_create_item("_Test FG Item For Reports")
		cls.rm_item = _get_or_create_item("_Test RM Item For Reports")
		cls.joint_repack_type = JOINT_LH_RH_STOCK_ENTRY_TYPE

		if not frappe.db.exists("Operator", "Report Operator"):
			frappe.get_doc(
				{"doctype": "Operator", "operator_name": "Report Operator", "is_active": 1}
			).insert(ignore_permissions=True)

		if not frappe.db.exists("Workstation", "Report Workstation"):
			frappe.get_doc(
				{
					"doctype": "Workstation",
					"workstation_name": "Report Workstation",
					"production_capacity": 1,
					"hour_rate": 100,
					"custom_pea_standard_spm": 2,
				}
			).insert(ignore_permissions=True)

	@classmethod
	def setUpClass(cls) -> None:
		super().setUpClass()
		if not frappe.db.exists("DocType", "Die Tool Counter"):
			frappe.reload_doc("production_entry_app", "doctype", "die_tool_counter")
		if not frappe.db.exists("DocType", "Die Tool Maintenance Log"):
			frappe.reload_doc("production_entry_app", "doctype", "die_tool_maintenance_log")
		cls._ensure_base_fixtures()

	def tearDown(self) -> None:
		frappe.db.rollback()

	def setUp(self) -> None:
		self._ensure_base_fixtures()
		frappe.db.set_value("Workstation", "Report Workstation", "custom_pea_standard_spm", 2)
		_set_shift_buffers(start_mins=60, end_mins=60)

	def test_pea_read_only_can_run_pea_report_through_query_report_runner(self) -> None:
		user_email = f"test_pea_report_read_only_{frappe.generate_hash(length=8)}@example.com"
		_ensure_user_with_exact_roles(user_email, ("PEA Read Only",))
		frappe.reload_doc("production_entry_app", "doctype", "shift")
		frappe.clear_cache(doctype="Shift")
		report_root = Path(__file__).parent
		report_names = []
		for report_path in sorted(report_root.glob("*/*.json")):
			report_schema = json.loads(report_path.read_text())
			report_names.append(report_schema["name"])
			frappe.reload_doc("production_entry_app", "report", report_path.parent.name)

		original_user = frappe.session.user
		try:
			frappe.set_user(user_email)
			for report_name in report_names:
				with self.subTest(report=report_name):
					result = run_query_report(
						report_name,
						filters=self._get_pea_read_only_report_filters(report_name),
						ignore_prepared_report=True,
					)
					self.assertIn("columns", result)
					self.assertIn("result", result)
		finally:
			frappe.set_user(original_user)

	def _get_pea_read_only_report_filters(self, report_name: str) -> dict:
		if report_name == "Monthly Production OEE Report":
			return {"year": 2090, "month": 4}
		if report_name in ("Pending Rework", "Die Tool Stroke and Maintenance Report"):
			return {}
		return {"from_date": "2090-04-01", "to_date": "2090-04-30"}

	def test_manufacturing_user_cannot_run_pea_report_through_query_report_runner(self) -> None:
		user_email = f"test_pea_report_mfg_{frappe.generate_hash(length=8)}@example.com"
		_ensure_user_with_exact_roles(user_email, ("Manufacturing User",))
		frappe.reload_doc("production_entry_app", "doctype", "shift")
		frappe.reload_doc("production_entry_app", "report", "rejection_pareto_report")
		frappe.clear_cache(doctype="Shift")
		original_user = frappe.session.user
		try:
			frappe.set_user(user_email)
			with self.assertRaises(frappe.PermissionError):
				run_query_report(
					"Rejection Pareto Report",
					filters={},
					ignore_prepared_report=True,
				)
		finally:
			frappe.set_user(original_user)

	def test_report_date_range_uses_completed_shift_date_instead_of_posting_date(self) -> None:
		shift = self._create_shift_for_label("2091-09-10", "1")
		self._create_mock_submitted_entry(
			posting_date="2091-08-27",
			planned_start="2091-09-10 08:00:00",
			planned_end="2091-09-10 16:00:00",
			actual_start="2091-09-10 08:00:00",
			actual_end="2091-09-10 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
		)
		frappe.db.set_value("Shift", shift.name, "status", "Completed", update_modified=False)

		result = run_query_report(
			"Operator Efficiency Report",
			filters={"from_date": "2091-09-10", "to_date": "2091-09-10"},
			ignore_prepared_report=True,
		)

		self.assertEqual(len(result["result"]), 2)  # group + Overall Row
		self.assertEqual(result["result"][0]["operator"], "Report Operator")

	def test_report_period_uses_shift_production_date_instead_of_posting_date(self) -> None:
		shift = self._create_shift_for_label("2091-09-11", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2091-08-28",
			planned_start="2091-09-11 08:00:00",
			planned_end="2091-09-11 16:00:00",
			actual_start="2091-09-11 08:00:00",
			actual_end="2091-09-11 09:00:00",
			fg_qty=120,
			breakup_rows=[{"rejection_reason": "Burr", "qty": 2}],
			shift_name=shift.name,
		)

		result = run_query_report(
			"Rejection PPM Report",
			filters={"from_date": "2091-09-11", "to_date": "2091-09-11"},
			ignore_prepared_report=True,
		)

		self.assertEqual(len(result["result"]), 2)  # production date + Overall Row
		self.assertEqual(str(result["result"][0]["date"]), "2091-09-11")

	def test_date_grouped_reports_label_rows_by_shift_production_date(self) -> None:
		shift = self._create_shift_for_label("2091-09-12", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2091-08-29",
			planned_start="2091-09-12 08:00:00",
			planned_end="2091-09-12 16:00:00",
			actual_start="2091-09-12 08:00:00",
			actual_end="2091-09-12 09:00:00",
			fg_qty=120,
			breakup_rows=[
				{"rejection_reason": "Burr", "qty": 2, "is_rework": 0},
				{"rejection_reason": "Crack", "qty": 3, "is_rework": 1},
			],
			shift_name=shift.name,
		)

		for report_name, date_field in (
			("Production OEE Report", "day"),
			("Rejection Trend Report", "period"),
			("Rework PPM Report", "date"),
			("Rework Trend Report", "period"),
			("Operator Daily SPM Report", "date"),
		):
			with self.subTest(report=report_name):
				result = run_query_report(
					report_name,
					filters={"from_date": "2091-09-12", "to_date": "2091-09-12"},
					ignore_prepared_report=True,
				)
				self.assertGreater(len(result["result"]), 0)
				self.assertEqual(str(result["result"][0][date_field]), "2091-09-12")

	def test_daily_strokes_accepts_date_range_and_uses_shift_production_date(self) -> None:
		shift = self._create_shift_for_label("2091-09-13", "1")
		self._create_mock_submitted_entry(
			posting_date="2091-08-30",
			planned_start="2091-09-13 08:00:00",
			planned_end="2091-09-13 16:00:00",
			actual_start="2091-09-13 08:00:00",
			actual_end="2091-09-13 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
		)

		result = run_query_report(
			"Daily Strokes SPM Monitor",
			filters={"from_date": "2091-09-13", "to_date": "2091-09-13"},
			ignore_prepared_report=True,
		)

		self.assertGreater(len(result["result"]), 0)
		self.assertEqual(str(result["result"][0]["date"]), "2091-09-13")

	def test_all_date_driven_reports_select_entries_by_completed_shift_date(self) -> None:
		shift = self._create_shift_for_label("2091-09-14", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2091-08-31",
			planned_start="2091-09-14 08:00:00",
			planned_end="2091-09-14 16:00:00",
			actual_start="2091-09-14 08:00:00",
			actual_end="2091-09-14 09:00:00",
			fg_qty=120,
			breakup_rows=[
				{"rejection_reason": "Burr", "qty": 2, "is_rework": 0},
				{"rejection_reason": "Crack", "qty": 3, "is_rework": 1},
			],
			shift_name=shift.name,
		)
		filters = {"from_date": "2091-09-14", "to_date": "2091-09-14"}
		report_names = (
			"Daily Strokes SPM Monitor",
			"Item BOM Rejection Hotspots",
			"Item BOM Rework Hotspots",
			"Operator Daily SPM Report",
			"Operator Efficiency Report",
			"Operator Rejection Performance",
			"Operator Rework Performance",
			"Production OEE Report",
			"Rejection Pareto Report",
			"Rejection PPM Report",
			"Rejection Trend Report",
			"Rework Pareto Report",
			"Rework PPM Report",
			"Rework Trend Report",
			"Workstation Efficiency Report",
			"Workstation Rejection Reason Matrix",
			"Workstation Rework Reason Matrix",
		)

		for report_name in report_names:
			with self.subTest(report=report_name):
				result = run_query_report(
					report_name,
					filters=filters,
					ignore_prepared_report=True,
				)
				self.assertGreater(len(result["result"]), 0)

		frappe.reload_doc("production_entry_app", "report", "monthly_production_oee_report")
		monthly = run_query_report(
			"Monthly Production OEE Report",
			filters={"year": 2091, "month": 9},
			ignore_prepared_report=True,
		)
		self.assertGreater(len(monthly["result"]), 0)
		self.assertEqual(str(monthly["result"][0]["month"]), "2091-09")

	def test_report_date_range_excludes_entries_outside_completed_shift_contract(self) -> None:
		running_shift = self._create_shift_for_label("2091-09-15", "1")
		self._create_mock_submitted_entry(
			posting_date="2091-09-15",
			planned_start="2091-09-15 08:00:00",
			planned_end="2091-09-15 16:00:00",
			actual_start="2091-09-15 08:00:00",
			actual_end="2091-09-15 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=running_shift.name,
			complete_shift=False,
		)
		self._create_mock_submitted_entry(
			posting_date="2091-09-15",
			planned_start="2091-09-15 09:00:00",
			planned_end="2091-09-15 10:00:00",
			actual_start="2091-09-15 09:00:00",
			actual_end="2091-09-15 10:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=None,
		)
		self.assertEqual(frappe.db.get_value("Shift", running_shift.name, "status"), "Running")

		result = run_query_report(
			"Operator Efficiency Report",
			filters={
				"from_date": "2091-09-15",
				"to_date": "2091-09-15",
				"custom_pea_shift": running_shift.name,
			},
			ignore_prepared_report=True,
		)

		self.assertEqual(result["result"], [])

	def test_production_oee_report_columns_expose_avg_and_multiplicative_oee(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		columns, _rows, *_ = execute({"from_date": "2090-04-01", "to_date": "2090-04-30"})
		fieldnames = [column.get("fieldname") for column in columns]
		self.assertEqual(
			fieldnames,
			[
				"day",
				"workstation",
				"stroke_required",
				"first_shift_strokes",
				"second_shift_strokes",
				"total_strokes",
				"rejection",
				"std_spm",
				"act_spm",
				"productivity_pct",
				"quality_pct",
				"availability_pct",
				"oee_avg_pct",
				"oee_mult_pct",
				"avl_time_hrs",
				"machine_downtime",
				"total_loss_time",
				"running_time",
			],
		)
		self._assert_oee_column_labels(columns)

	def test_production_oee_report_execute_hides_monthly_rollup_bases(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-03", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-03",
			planned_start="2026-06-03 08:00:00",
			planned_end="2026-06-03 09:00:00",
			actual_start="2026-06-03 08:00:00",
			actual_end="2026-06-03 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
		)
		_, rows, *_ = execute({"from_date": "2026-06-03", "to_date": "2026-06-03"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertNotIn("quality_total", rows[0])
		self.assertNotIn("production_mins_sum", rows[0])
		self.assertNotIn("standard_spm_weighted_sum", rows[0])

	def test_monthly_production_oee_report_columns_use_month_grain(self) -> None:
		from production_entry_app.production_entry_app.report.monthly_production_oee_report.monthly_production_oee_report import (
			execute,
		)

		columns, _rows, *_ = execute({"year": 2026, "month": 6})
		fieldnames = [column.get("fieldname") for column in columns]
		self.assertEqual(
			fieldnames,
			[
				"month",
				"workstation",
				"stroke_required",
				"first_shift_strokes",
				"second_shift_strokes",
				"total_strokes",
				"rejection",
				"std_spm",
				"act_spm",
				"productivity_pct",
				"quality_pct",
				"availability_pct",
				"oee_avg_pct",
				"oee_mult_pct",
				"avl_time_hrs",
				"machine_downtime",
				"total_loss_time",
				"running_time",
			],
		)
		self.assertNotIn("day", fieldnames)
		self._assert_oee_column_labels(columns)

	def test_monthly_production_oee_report_sums_bases_then_recomputes(self) -> None:
		from production_entry_app.production_entry_app.report.monthly_production_oee_report.monthly_production_oee_report import (
			execute,
		)
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute as daily_execute,
		)

		for production_date in ("2026-06-01", "2026-06-02"):
			shift = self._create_shift_for_label(production_date, "1", clear_planned_losses=True)
			self._create_mock_submitted_entry(
				posting_date=production_date,
				planned_start=f"{production_date} 08:00:00",
				planned_end=f"{production_date} 09:00:00",
				actual_start=f"{production_date} 08:00:00",
				actual_end=f"{production_date} 09:00:00",
				fg_qty=120,
				rejection_qty=0,
				shift_name=shift.name,
			)

		_daily_columns, daily_rows, *_ = daily_execute({"from_date": "2026-06-01", "to_date": "2026-06-02"})
		self.assertEqual(len(daily_rows), 3)  # two days + Overall Row
		daily_rows = daily_rows[:-1]

		_, rows, *_ = execute({"year": 2026, "month": 6})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		row = rows[0]
		self.assertEqual(row["month"], "2026-06")
		self.assertEqual(float(row["avl_time_hrs"]), sum(float(r["avl_time_hrs"]) for r in daily_rows))
		self.assertEqual(float(row["running_time"]), sum(float(r["running_time"]) for r in daily_rows))
		self.assertEqual(float(row["total_strokes"]), sum(float(r["total_strokes"]) for r in daily_rows))
		# Two identical 12.5% OEE days must not average to 12.5% of averaged percentages alone —
		# recomputed month OEE from summed bases stays 12.5 here, and must not be 0.
		self.assertEqual(float(row["availability_pct"]), 100.0)
		self.assertEqual(float(row["quality_pct"]), 100.0)
		self.assertEqual(float(row["productivity_pct"]), 12.5)
		self.assertEqual(float(row["oee_mult_pct"]), 12.5)
		self.assertAlmostEqual(float(row["oee_avg_pct"]), (100.0 + 100.0 + 12.5) / 3.0, places=6)
		self.assertNotIn("day", row)

	def test_monthly_production_oee_report_includes_downtime_only_days(self) -> None:
		from production_entry_app.production_entry_app.report.monthly_production_oee_report.monthly_production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-01", "1", clear_planned_losses=True)
		frappe.db.set_value("Shift", shift.name, "status", "Completed", update_modified=False)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-01 10:00:00",
			to_time="2026-07-01 11:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"year": 2026, "month": 7})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(rows[0]["month"], "2026-07")
		self.assertEqual(float(rows[0]["running_time"]), 0.0)
		self.assertGreater(float(rows[0]["machine_downtime"]), 0.0)
		self.assertGreater(float(rows[0]["avl_time_hrs"]), 0.0)
		self.assertEqual(float(rows[0]["oee_mult_pct"]), 0.0)

	def test_monthly_production_oee_report_adds_reason_column_pairs(self) -> None:
		from production_entry_app.production_entry_app.report.monthly_production_oee_report.monthly_production_oee_report import (
			execute,
		)

		ensure_downtime_reason("01")
		columns, _rows, *_ = execute({"year": 2026, "month": 6, "downtime_reason": ["01"]})
		fieldnames = [column.get("fieldname") for column in columns]
		self.assertIn("reason_01_1st", fieldnames)
		self.assertIn("reason_01_2nd", fieldnames)
		month_index = fieldnames.index("month")
		self.assertEqual(month_index, 0)

	def test_monthly_production_oee_report_does_not_average_daily_oee_percentages(self) -> None:
		from production_entry_app.production_entry_app.report.monthly_production_oee_report.monthly_production_oee_report import (
			execute,
		)
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute as daily_execute,
		)

		self._seed_two_day_oee_fixture()

		_daily_columns, daily_rows, *_ = daily_execute({"from_date": "2026-08-01", "to_date": "2026-08-02"})
		self.assertEqual(len(daily_rows), 3)  # two days + Overall row
		self.assertEqual([float(row["oee_mult_pct"]) for row in daily_rows[:2]], [12.5, 0.0])

		_, rows, *_ = execute({"year": 2026, "month": 8})
		self.assertEqual(len(rows), 2)  # one workstation + Overall row
		month_row = rows[0]
		# Naive average of daily OEE% would be 6.25; summed bases yield Q=96% and OEE=12%.
		self.assertAlmostEqual(float(month_row["quality_pct"]), 96.0, places=6)
		self.assertAlmostEqual(float(month_row["oee_mult_pct"]), 12.0, places=6)
		self.assertNotAlmostEqual(float(month_row["oee_mult_pct"]), 6.25, places=6)

	def test_oee_overall_row_recomputes_ratios_from_summed_bases(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			build_oee_overall_row,
		)

		rows = [
			{
				"first_shift_strokes": 1200,
				"second_shift_strokes": 0,
				"total_strokes": 1200,
				"rejection": 10,
				"avl_time_hrs": 12,
				"machine_downtime": 1,
				"total_loss_time": 2,
				"running_time": 10,
				"stroke_required": 1200,
				"quality_total": 100,
				"production_mins_sum": 600,
				"standard_spm_weighted_sum": 1200,
				"reason_01_1st": 1.5,
			},
			{
				"first_shift_strokes": 1800,
				"second_shift_strokes": 0,
				"total_strokes": 1800,
				"rejection": 0,
				"avl_time_hrs": 6,
				"machine_downtime": 0,
				"total_loss_time": 1,
				"running_time": 5,
				"stroke_required": 3000,
				"quality_total": 50,
				"production_mins_sum": 300,
				"standard_spm_weighted_sum": 3000,
				"reason_01_1st": 0.5,
			},
		]

		overall = build_oee_overall_row(rows, "day", ["reason_01_1st"])

		self.assertEqual(overall["day"], "Overall")
		self.assertEqual(overall["bold"], 1)
		self.assertEqual(overall["total_strokes"], 3000)
		self.assertEqual(overall["running_time"], 15)
		self.assertEqual(overall["avl_time_hrs"], 18)
		self.assertEqual(overall["reason_01_1st"], 2)
		self.assertAlmostEqual(overall["std_spm"], 4200 / 900, places=6)
		self.assertAlmostEqual(overall["act_spm"], 3000 / 900, places=6)
		self.assertAlmostEqual(overall["stroke_required"], 15 * (4200 / 900) * 60, places=6)
		self.assertAlmostEqual(overall["availability_pct"], 15 / 18 * 100, places=6)
		self.assertAlmostEqual(overall["quality_pct"], 140 / 150 * 100, places=6)
		self.assertAlmostEqual(overall["productivity_pct"], (3000 / 900) / (4200 / 900) * 100, places=6)
		self.assertAlmostEqual(overall["oee_mult_pct"], 55.555556, places=5)
		self.assertEqual(overall["workstation"], "")

	def test_oee_overall_row_std_spm_falls_back_to_running_time_weighted_mean(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			build_oee_overall_row,
		)

		rows = [
			{
				"total_strokes": 600,
				"avl_time_hrs": 5,
				"running_time": 5,
				"stroke_required": 600,
				"quality_total": 0,
				"production_mins_sum": 0,
				"standard_spm_weighted_sum": 0,
			},
			{
				"total_strokes": 0,
				"avl_time_hrs": 5,
				"running_time": 0,
				"stroke_required": 0,
				"quality_total": 0,
				"production_mins_sum": 0,
				"standard_spm_weighted_sum": 0,
			},
		]

		overall = build_oee_overall_row(rows, "day")
		self.assertAlmostEqual(overall["std_spm"], 2.0, places=6)

		rows[0]["running_time"] = rows[0]["stroke_required"] = 0
		self.assertEqual(build_oee_overall_row(rows, "day")["std_spm"], 0)

	def test_production_oee_report_ends_with_overall_row(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute as daily_execute,
		)

		self._seed_two_day_oee_fixture()

		_columns, rows, *_ = daily_execute({"from_date": "2026-08-01", "to_date": "2026-08-02"})

		self.assertEqual(len(rows), 3)
		overall = rows[-1]
		self.assertEqual(overall["day"], "Overall")
		self.assertEqual(overall["bold"], 1)
		self.assertAlmostEqual(float(overall["quality_pct"]), 96.0, places=6)
		self.assertAlmostEqual(float(overall["oee_mult_pct"]), 12.0, places=6)
		self.assertEqual(overall["total_strokes"], sum(row["total_strokes"] for row in rows[:2]))
		self.assertNotIn("quality_total", overall)
		self.assertNotIn("quality_total", rows[0])

	def test_production_oee_report_has_no_overall_row_without_data(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute as daily_execute,
		)

		_columns, rows, *_ = daily_execute({"from_date": "2026-09-01", "to_date": "2026-09-02"})
		self.assertEqual(rows, [])

	def test_monthly_production_oee_report_ends_with_overall_row(self) -> None:
		from production_entry_app.production_entry_app.report.monthly_production_oee_report.monthly_production_oee_report import (
			execute,
		)

		self._seed_two_day_oee_fixture()

		_columns, rows, *_ = execute({"year": 2026, "month": 8})

		self.assertEqual(len(rows), 2)
		month_row, overall = rows
		self.assertEqual(overall["month"], "Overall")
		self.assertEqual(overall["bold"], 1)
		for fieldname in ("total_strokes", "running_time", "quality_pct", "oee_mult_pct", "std_spm"):
			self.assertAlmostEqual(float(overall[fieldname]), float(month_row[fieldname]), places=6)
		self.assertNotIn("quality_total", month_row)

	def _seed_two_day_oee_fixture(self) -> None:
		# Day 1: 120 good parts, Q=100%, OEE=12.5%
		shift_1 = self._create_shift_for_label("2026-08-01", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-08-01",
			planned_start="2026-08-01 08:00:00",
			planned_end="2026-08-01 09:00:00",
			actual_start="2026-08-01 08:00:00",
			actual_end="2026-08-01 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift_1.name,
		)
		# Day 2: small volume with 50% quality so a naive average of daily OEE% drifts from
		# the month recomputed from summed quality bases.
		shift_2 = self._create_shift_for_label("2026-08-02", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-08-02",
			planned_start="2026-08-02 08:00:00",
			planned_end="2026-08-02 09:00:00",
			actual_start="2026-08-02 08:00:00",
			actual_end="2026-08-02 09:00:00",
			fg_qty=5,
			rejection_qty=5,
			total_strokes=120,
			shift_name=shift_2.name,
		)

	def test_production_oee_report_adds_one_column_pair_per_selected_reason(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		ensure_downtime_reason("04")
		columns, _rows, *_ = execute(
			{"from_date": "2090-04-01", "to_date": "2090-04-30", "downtime_reason": ["21", "01", "04"]}
		)
		fieldnames = [column.get("fieldname") for column in columns]
		self.assertEqual(
			fieldnames,
			[
				"day",
				"workstation",
				"stroke_required",
				"first_shift_strokes",
				"second_shift_strokes",
				"total_strokes",
				"rejection",
				"std_spm",
				"act_spm",
				"productivity_pct",
				"quality_pct",
				"availability_pct",
				"oee_avg_pct",
				"oee_mult_pct",
				"avl_time_hrs",
				"reason_01_1st",
				"reason_01_2nd",
				"reason_04_1st",
				"reason_04_2nd",
				"reason_21_1st",
				"reason_21_2nd",
				"machine_downtime",
				"total_loss_time",
				"running_time",
			],
		)
		labels_by_fieldname = {column["fieldname"]: column["label"] for column in columns}
		self.assertEqual(labels_by_fieldname["reason_01_1st"], "1st Shift Setup")
		self.assertEqual(labels_by_fieldname["reason_01_2nd"], "2nd Shift Setup")
		self.assertEqual(labels_by_fieldname["reason_04_1st"], "1st Shift No Material")
		self.assertEqual(labels_by_fieldname["reason_21_2nd"], "2nd Shift PM")

	def test_production_oee_report_accepts_string_reason_filter_forms(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		ensure_downtime_reason("04")
		for value, expect_04 in (
			("01", False),
			("01,04", True),
			('["01", "04"]', True),
		):
			with self.subTest(value=value):
				columns, _rows, *_ = execute(
					{"from_date": "2090-04-01", "to_date": "2090-04-30", "downtime_reason": value}
				)
				fieldnames = [column.get("fieldname") for column in columns]
				self.assertIn("reason_01_1st", fieldnames)
				if expect_04:
					self.assertIn("reason_04_2nd", fieldnames)
				else:
					self.assertNotIn("reason_04_2nd", fieldnames)
				self.assertNotIn("reason_21_1st", fieldnames)

	def test_report_metric_columns_follow_system_precision(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			_get_columns as get_daily_columns,
		)
		from production_entry_app.production_entry_app.report.die_tool_stroke_and_maintenance_report.die_tool_stroke_and_maintenance_report import (
			_get_columns as get_die_tool_columns,
		)
		from production_entry_app.production_entry_app.report.item_bom_rejection_hotspots.item_bom_rejection_hotspots import (
			_get_columns as get_rejection_hotspot_columns,
		)
		from production_entry_app.production_entry_app.report.item_bom_rework_hotspots.item_bom_rework_hotspots import (
			_get_columns as get_rework_hotspot_columns,
		)
		from production_entry_app.production_entry_app.report.monthly_production_oee_report.monthly_production_oee_report import (
			_get_columns as get_monthly_oee_columns,
		)
		from production_entry_app.production_entry_app.report.operator_daily_spm_report.operator_daily_spm_report import (
			_get_columns as get_operator_daily_columns,
		)
		from production_entry_app.production_entry_app.report.operator_efficiency_report.operator_efficiency_report import (
			_get_columns as get_operator_efficiency_columns,
		)
		from production_entry_app.production_entry_app.report.operator_rejection_performance.operator_rejection_performance import (
			_get_columns as get_operator_rejection_columns,
		)
		from production_entry_app.production_entry_app.report.operator_rework_performance.operator_rework_performance import (
			_get_columns as get_operator_rework_columns,
		)
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			_get_columns as get_oee_columns,
		)
		from production_entry_app.production_entry_app.report.rejection_ppm_report.rejection_ppm_report import (
			_get_columns as get_rejection_ppm_columns,
		)
		from production_entry_app.production_entry_app.report.rejection_trend_report.rejection_trend_report import (
			_get_columns as get_rejection_trend_columns,
		)
		from production_entry_app.production_entry_app.report.rework_ppm_report.rework_ppm_report import (
			_get_columns as get_rework_ppm_columns,
		)
		from production_entry_app.production_entry_app.report.rework_trend_report.rework_trend_report import (
			_get_columns as get_rework_trend_columns,
		)
		from production_entry_app.production_entry_app.report.workstation_efficiency_report.workstation_efficiency_report import (
			_get_columns as get_workstation_efficiency_columns,
		)
		from production_entry_app.production_entry_app.report.workstation_rejection_reason_matrix.workstation_rejection_reason_matrix import (
			_get_columns as get_workstation_rejection_matrix_columns,
		)
		from production_entry_app.production_entry_app.report.workstation_rework_reason_matrix.workstation_rework_reason_matrix import (
			_get_columns as get_workstation_rework_matrix_columns,
		)

		with ExitStack() as stack:
			stack.enter_context(
				patch(
					"production_entry_app.production_entry_app.report.report_utils.get_report_float_precision",
					return_value=4,
				)
			)

			self._assert_column_precision(
				get_oee_columns(),
				("act_spm", "oee_avg_pct", "oee_mult_pct", "running_time"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_monthly_oee_columns({"year": 2026, "month": 6}),
				("act_spm", "oee_avg_pct", "oee_mult_pct", "running_time"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_operator_efficiency_columns(),
				("good_qty", "actual_spm", "operator_efficiency_pct"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_workstation_efficiency_columns(),
				("good_qty", "actual_spm", "workstation_efficiency_pct"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_daily_columns({"from_date": "2090-04-01", "to_date": "2090-04-30"}),
				("setup_time_hrs", "spm", "rejection"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_operator_daily_columns(),
				("working_hours", "production_time_hrs", "spm"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_rejection_hotspot_columns(),
				("total_qty", "rejection_rate_pct"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_rework_hotspot_columns(),
				("total_qty", "rework_rate_pct"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_rejection_ppm_columns(),
				("total_qty", "ppm"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_rework_ppm_columns(),
				("total_qty", "ppm"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_rejection_trend_columns(),
				("total_qty", "ok_qty", "rejection_rate_pct"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_rework_trend_columns(),
				("total_qty", "non_rework_rejection_qty", "rework_rate_pct"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_operator_rejection_columns(),
				("total_qty", "actual_spm", "rejection_rate_pct"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_operator_rework_columns(),
				("total_qty", "actual_spm", "rework_rate_pct"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_die_tool_columns(),
				("current_stroke_count", "utilization_pct", "warning_threshold_pct"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_workstation_rejection_matrix_columns(["Crack"]),
				("total_rejection_qty", "reason_1"),
				expected_precision=4,
			)
			self._assert_column_precision(
				get_workstation_rework_matrix_columns(["Crack"]),
				("total_rework_qty", "reason_1"),
				expected_precision=4,
			)

	def test_production_oee_report_metrics(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-01", "1", clear_planned_losses=True)
		stock_entry = self._create_mock_submitted_entry(
			posting_date="2026-06-01",
			planned_start="2026-06-01 08:00:00",
			planned_end="2026-06-01 09:00:00",
			actual_start="2026-06-01 08:00:00",
			actual_end="2026-06-01 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
		)
		self.assertEqual(stock_entry.docstatus, 1)

		_, rows, *_ = execute({"from_date": "2026-06-01", "to_date": "2026-06-01"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(str(rows[0]["day"]), "2026-06-01")
		self.assertEqual(float(rows[0]["availability_pct"]), 100.0)
		self.assertEqual(float(rows[0]["productivity_pct"]), 12.5)
		self.assertEqual(float(rows[0]["quality_pct"]), 100.0)
		self.assertEqual(float(rows[0]["oee_mult_pct"]), 12.5)
		self.assertAlmostEqual(float(rows[0]["oee_avg_pct"]), (100.0 + 100.0 + 12.5) / 3.0, places=6)
		self.assertEqual(float(rows[0]["first_shift_strokes"]), 120.0)
		self.assertEqual(float(rows[0]["second_shift_strokes"]), 0.0)
		self.assertEqual(float(rows[0]["running_time"]), 8.0)
		self.assertEqual(float(rows[0]["avl_time_hrs"]), 8.0)

	def test_production_oee_report_aggregates_by_day_and_workstation(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-01", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-01",
			planned_start="2026-06-01 08:00:00",
			planned_end="2026-06-01 08:30:00",
			actual_start="2026-06-01 08:00:00",
			actual_end="2026-06-01 08:30:00",
			fg_qty=60,
			rejection_qty=5,
			total_strokes=30,
			shift_name=shift.name,
		)
		self._create_mock_submitted_entry(
			posting_date="2026-06-01",
			planned_start="2026-06-01 09:00:00",
			planned_end="2026-06-01 10:00:00",
			actual_start="2026-06-01 09:00:00",
			actual_end="2026-06-01 10:00:00",
			fg_qty=120,
			rejection_qty=0,
			total_strokes=40,
			shift_name=shift.name,
		)
		_, rows, *_ = execute({"from_date": "2026-06-01", "to_date": "2026-06-01"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["total_strokes"]), 70.0)
		self.assertEqual(float(rows[0]["rejection"]), 5.0)
		self.assertEqual(float(rows[0]["first_shift_strokes"]), 70.0)
		self.assertAlmostEqual(float(rows[0]["quality_pct"]), (175 / 180) * 100, places=6)

	def test_production_oee_quality_counts_rework_consistently_across_production_modes(self) -> None:
		from production_entry_app.production_entry_app.doctype.shift.shift import get_shift_summary
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		entry_ok_quantities = []
		shift_snapshots = []
		for production_date, is_joint in (("2026-06-08", False), ("2026-06-09", True)):
			shift = self._create_shift_for_label(production_date, "1", clear_planned_losses=True)
			entry = self._create_mock_submitted_entry_with_breakup(
				posting_date=production_date,
				planned_start=f"{production_date} 08:00:00",
				planned_end=f"{production_date} 09:00:00",
				actual_start=f"{production_date} 08:00:00",
				actual_end=f"{production_date} 09:00:00",
				fg_qty=100,
				shift_name=shift.name,
				breakup_rows=[
					{"rejection_reason": "Burr", "qty": 3, "is_rework": 1},
					{"rejection_reason": "Crack", "qty": 2, "is_rework": 0},
				],
			)
			if is_joint:
				frappe.db.set_value(
					"Stock Entry",
					entry.name,
					{
						"purpose": "Repack",
						"stock_entry_type": self.joint_repack_type,
						"custom_pea_lh_gross_qty": 40,
						"custom_pea_lh_rejection_qty": 5,
						"custom_pea_rh_gross_qty": 60,
						"custom_pea_rh_rejection_qty": 0,
						"custom_pea_rejection_qty": 5,
						"custom_pea_ok_qty": 95,
					},
					update_modified=False,
				)
				invalidate_shift_summary_cache(shift.name)
				entry.reload()
			entry_ok_quantities.append(float(entry.custom_pea_ok_qty))
			shift_snapshots.append(get_shift_summary(shift.name)["snapshot"])

		_, rows, *_ = execute({"from_date": "2026-06-08", "to_date": "2026-06-09"})

		self.assertEqual(entry_ok_quantities, [95.0, 95.0])
		self.assertEqual([float(row["ok_qty"]) for row in shift_snapshots], [95.0, 95.0])
		self.assertEqual([float(row["rejection_pct"]) for row in shift_snapshots], [5.0, 5.0])
		self.assertEqual(len(rows), 3)  # data rows + Overall Row
		self.assertEqual([float(row["quality_pct"]) for row in rows], [95.0, 95.0, 95.0])
		self.assertEqual([float(row["rejection"]) for row in rows], [5.0, 5.0, 10.0])

	def test_production_oee_report_shift_split_and_loss_breakdown(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		ensure_downtime_reason("04")
		shift_1 = self._create_shift_for_label("2026-06-02", "1", clear_planned_losses=True)
		shift_2 = self._create_shift_for_label("2026-06-02", "2", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-02",
			planned_start="2026-06-02 08:00:00",
			planned_end="2026-06-02 10:30:00",
			actual_start="2026-06-02 08:00:00",
			actual_end="2026-06-02 10:30:00",
			fg_qty=100,
			rejection_qty=0,
			shift_name=shift_1.name,
			unplanned_losses=[{"downtime_reason": "01", "start_time": "10:00:00", "end_time": "10:30:00"}],
		)
		self._create_mock_submitted_entry(
			posting_date="2026-06-02",
			planned_start="2026-06-02 16:00:00",
			planned_end="2026-06-02 19:00:00",
			actual_start="2026-06-02 16:00:00",
			actual_end="2026-06-02 19:00:00",
			fg_qty=80,
			rejection_qty=10,
			shift_name=shift_2.name,
			unplanned_losses=[{"downtime_reason": "21", "start_time": "18:00:00", "end_time": "19:00:00"}],
		)
		_, rows, *_ = execute(
			{
				"from_date": "2026-06-02",
				"to_date": "2026-06-02",
				"downtime_reason": ["01", "04", "21"],
			}
		)
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		row = rows[0]
		self.assertEqual(float(row["first_shift_strokes"]), 100.0)
		self.assertEqual(float(row["second_shift_strokes"]), 80.0)
		self.assertEqual(float(row["reason_01_1st"]), 0.5)
		self.assertEqual(float(row["reason_01_2nd"]), 0.0)
		self.assertEqual(float(row["reason_21_1st"]), 0.0)
		self.assertEqual(float(row["reason_21_2nd"]), 1.0)
		self.assertEqual(float(row["reason_04_1st"]), 0.0)
		self.assertEqual(float(row["reason_04_2nd"]), 0.0)
		self.assertEqual(float(row["total_loss_time"]), 1.5)
		self.assertEqual(float(row["avl_time_hrs"]), 16.0)
		self.assertEqual(float(row["running_time"]), 14.5)

	def test_production_oee_report_total_loss_time_does_not_change_with_the_filter(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift_1 = self._create_shift_for_label("2026-06-02", "1", clear_planned_losses=True)
		shift_2 = self._create_shift_for_label("2026-06-02", "2", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-02",
			planned_start="2026-06-02 08:00:00",
			planned_end="2026-06-02 10:30:00",
			actual_start="2026-06-02 08:00:00",
			actual_end="2026-06-02 10:30:00",
			fg_qty=100,
			rejection_qty=0,
			shift_name=shift_1.name,
			unplanned_losses=[{"downtime_reason": "01", "start_time": "10:00:00", "end_time": "10:30:00"}],
		)
		self._create_mock_submitted_entry(
			posting_date="2026-06-02",
			planned_start="2026-06-02 16:00:00",
			planned_end="2026-06-02 19:00:00",
			actual_start="2026-06-02 16:00:00",
			actual_end="2026-06-02 19:00:00",
			fg_qty=80,
			rejection_qty=10,
			shift_name=shift_2.name,
			unplanned_losses=[{"downtime_reason": "21", "start_time": "18:00:00", "end_time": "19:00:00"}],
		)
		_, rows, *_ = execute({"from_date": "2026-06-02", "to_date": "2026-06-02"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		row = rows[0]
		self.assertNotIn("reason_01_1st", row)
		self.assertNotIn("reason_21_2nd", row)
		self.assertEqual(float(row["total_loss_time"]), 1.5)
		self.assertEqual(float(row["avl_time_hrs"]), 16.0)
		self.assertEqual(float(row["running_time"]), 14.5)

	def test_production_oee_report_counts_cross_midnight_loss_for_second_shift(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift_2 = self._create_shift_for_label("2026-06-09", "2", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-09",
			planned_start="2026-06-09 16:00:00",
			planned_end="2026-06-10 00:30:00",
			actual_start="2026-06-09 16:00:00",
			actual_end="2026-06-10 00:30:00",
			fg_qty=100,
			rejection_qty=0,
			shift_name=shift_2.name,
			unplanned_losses=[{"downtime_reason": "00", "start_time": "23:30:00", "end_time": "00:30:00"}],
		)

		_, rows, *_ = execute({"from_date": "2026-06-09", "to_date": "2026-06-09", "downtime_reason": ["00"]})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		row = rows[0]
		self.assertEqual(float(row["reason_00_1st"]), 0.0)
		# Clipped to the 16:00-00:00 shift window: the 00:00-00:30 end-buffer part is not shift time.
		self.assertEqual(float(row["reason_00_2nd"]), 0.5)
		self.assertEqual(float(row["total_loss_time"]), 0.5)

	def test_production_oee_report_counts_unselected_reasons_only_in_total_loss_time(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-07", "1", clear_planned_losses=True)
		if not frappe.db.exists("Downtime Reason", "88"):
			frappe.get_doc(
				{
					"doctype": "Downtime Reason",
					"code": "88",
					"description": "Excessive machine set up time",
				}
			).insert(ignore_permissions=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-07",
			planned_start="2026-06-07 08:00:00",
			planned_end="2026-06-07 10:30:00",
			actual_start="2026-06-07 08:00:00",
			actual_end="2026-06-07 10:30:00",
			fg_qty=100,
			rejection_qty=0,
			shift_name=shift.name,
			unplanned_losses=[
				{
					"downtime_reason": "88",
					"start_time": "10:00:00",
					"end_time": "10:30:00",
				}
			],
		)

		_, rows, *_ = execute({"from_date": "2026-06-07", "to_date": "2026-06-07", "downtime_reason": ["01"]})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		row = rows[0]
		self.assertEqual(float(row["reason_01_1st"]), 0.0)
		self.assertEqual(float(row["reason_01_2nd"]), 0.0)
		self.assertNotIn("reason_88_1st", row)
		self.assertEqual(float(row["total_loss_time"]), 0.5)

	def test_production_oee_report_counts_uncovered_downtime_as_machine_downtime(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-01", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-07-01",
			planned_start="2026-07-01 08:00:00",
			planned_end="2026-07-01 09:00:00",
			actual_start="2026-07-01 08:00:00",
			actual_end="2026-07-01 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
		)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-01 12:00:00",
			to_time="2026-07-01 13:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)

		columns, rows, *_ = execute({"from_date": "2026-07-01", "to_date": "2026-07-01"})
		machine_downtime_columns = [
			column for column in columns if column.get("fieldname") == "machine_downtime"
		]
		self.assertEqual(
			[(column.get("label"), column.get("fieldtype")) for column in machine_downtime_columns],
			[("Machine Downtime", "Float")],
		)
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		row = rows[0]
		self.assertEqual(float(row["avl_time_hrs"]), 8.0)
		self.assertEqual(float(row["machine_downtime"]), 1.0)
		self.assertEqual(float(row["total_loss_time"]), 1.0)
		self.assertEqual(float(row["running_time"]), 7.0)
		self.assertEqual(float(row["availability_pct"]), 87.5)
		self.assertEqual(float(row["stroke_required"]), 840.0)
		self.assertAlmostEqual(float(row["act_spm"]), 120 / (7 * 60), places=4)
		self.assertAlmostEqual(float(row["productivity_pct"]), (120 / (7 * 60) / 2) * 100, places=4)
		self.assertEqual(float(row["quality_pct"]), 100.0)

	def test_production_oee_report_machine_downtime_keeps_only_minutes_outside_loss_entries(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-02", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-07-02",
			planned_start="2026-07-02 08:00:00",
			planned_end="2026-07-02 11:00:00",
			actual_start="2026-07-02 08:00:00",
			actual_end="2026-07-02 11:00:00",
			fg_qty=100,
			rejection_qty=0,
			shift_name=shift.name,
			unplanned_losses=[{"downtime_reason": "01", "start_time": "10:00:00", "end_time": "10:30:00"}],
		)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-02 10:00:00",
			to_time="2026-07-02 11:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2026-07-02", "to_date": "2026-07-02", "downtime_reason": ["01"]})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		row = rows[0]
		self.assertEqual(float(row["reason_01_1st"]), 0.5)
		self.assertEqual(float(row["machine_downtime"]), 0.5)
		self.assertEqual(float(row["total_loss_time"]), 1.0)
		self.assertEqual(float(row["running_time"]), 7.0)

	def test_production_oee_report_machine_downtime_excludes_planned_shift_losses(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-03", "1")
		self._create_mock_submitted_entry(
			posting_date="2026-07-03",
			planned_start="2026-07-03 08:00:00",
			planned_end="2026-07-03 09:00:00",
			actual_start="2026-07-03 08:00:00",
			actual_end="2026-07-03 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
		)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-03 09:00:00",
			to_time="2026-07-03 09:30:00",
			shift_name=shift.name,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2026-07-03", "to_date": "2026-07-03"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		row = rows[0]
		self.assertAlmostEqual(float(row["avl_time_hrs"]), 7.5, places=2)
		self.assertAlmostEqual(float(row["machine_downtime"]), 20 / 60, places=4)
		self.assertAlmostEqual(float(row["total_loss_time"]), 20 / 60, places=4)
		self.assertAlmostEqual(float(row["running_time"]), 7.5 - (20 / 60), places=4)

	def test_sum_machine_downtime_hours_merges_overlapping_downtime_windows_once(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			_sum_machine_downtime_hours,
		)

		shift_name = "SHIFT-OEE-MERGE"
		day = "2026-07-04"
		window_start = datetime.datetime(2026, 7, 4, 8, 0, 0)
		window_end = datetime.datetime(2026, 7, 4, 16, 0, 0)
		windows = {shift_name: (window_start, window_end)}
		shift_dates = {shift_name: day}
		group = {"workstation": "Report Workstation", "day": day}
		downtime_rows = [
			{
				"workstation": "Report Workstation",
				"from_time": "2026-07-04 12:00:00",
				"to_time": "2026-07-04 13:00:00",
				"custom_pea_shift": shift_name,
			},
			{
				"workstation": "Report Workstation",
				"from_time": "2026-07-04 12:30:00",
				"to_time": "2026-07-04 13:30:00",
				"custom_pea_shift": shift_name,
			},
		]
		hours, linked_shifts, unlinked_shifts = _sum_machine_downtime_hours(
			group, windows, shift_dates, downtime_rows, [], {}
		)
		self.assertEqual(hours, 1.5)
		self.assertEqual((linked_shifts, unlinked_shifts), ({shift_name}, set()))

	def test_production_oee_report_sums_non_overlapping_downtime_entries(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-04", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-07-04",
			planned_start="2026-07-04 08:00:00",
			planned_end="2026-07-04 09:00:00",
			actual_start="2026-07-04 08:00:00",
			actual_end="2026-07-04 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
		)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-04 12:00:00",
			to_time="2026-07-04 13:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-04 13:00:00",
			to_time="2026-07-04 14:00:00",
			shift_name=shift.name,
			downtime_reason="05",
		)

		_, rows, *_ = execute({"from_date": "2026-07-04", "to_date": "2026-07-04"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["machine_downtime"]), 2.0)
		self.assertEqual(float(rows[0]["running_time"]), 6.0)

	def test_production_oee_report_clips_downtime_to_the_completed_shift(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-05", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-07-05",
			planned_start="2026-07-05 08:00:00",
			planned_end="2026-07-05 09:00:00",
			actual_start="2026-07-05 08:00:00",
			actual_end="2026-07-05 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
		)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-05 07:00:00",
			to_time="2026-07-05 09:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-05 06:00:00",
			to_time="2026-07-05 07:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2026-07-05", "to_date": "2026-07-05"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["machine_downtime"]), 1.0)
		self.assertEqual(float(rows[0]["avl_time_hrs"]), 8.0)

	def test_production_oee_report_splits_downtime_across_completed_shifts(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift_1 = self._create_shift_for_label("2026-07-06", "1", clear_planned_losses=True)
		shift_2 = self._create_shift_for_label("2026-07-06", "2", clear_planned_losses=True)
		for shift_name, start, end in (
			(shift_1.name, "08:00:00", "09:00:00"),
			(shift_2.name, "16:00:00", "17:00:00"),
		):
			self._create_mock_submitted_entry(
				posting_date="2026-07-06",
				planned_start=f"2026-07-06 {start}",
				planned_end=f"2026-07-06 {end}",
				actual_start=f"2026-07-06 {start}",
				actual_end=f"2026-07-06 {end}",
				fg_qty=60,
				rejection_qty=0,
				shift_name=shift_name,
			)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-06 15:30:00",
			to_time="2026-07-06 16:30:00",
			shift_name=None,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2026-07-06", "to_date": "2026-07-06"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["machine_downtime"]), 1.0)
		self.assertEqual(float(rows[0]["avl_time_hrs"]), 16.0)
		self.assertEqual(float(rows[0]["running_time"]), 15.0)

	def test_production_oee_report_counts_crossing_downtime_only_inside_its_linked_shift(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift_1 = self._create_shift_for_label("2026-07-11", "1", clear_planned_losses=True)
		shift_2 = self._create_shift_for_label("2026-07-11", "2", clear_planned_losses=True)
		for shift_name, start, end in (
			(shift_1.name, "08:00:00", "09:00:00"),
			(shift_2.name, "16:00:00", "17:00:00"),
		):
			self._create_mock_submitted_entry(
				posting_date="2026-07-11",
				planned_start=f"2026-07-11 {start}",
				planned_end=f"2026-07-11 {end}",
				actual_start=f"2026-07-11 {start}",
				actual_end=f"2026-07-11 {end}",
				fg_qty=60,
				rejection_qty=0,
				shift_name=shift_name,
			)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-11 15:30:00",
			to_time="2026-07-11 16:30:00",
			shift_name=shift_1.name,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2026-07-11", "to_date": "2026-07-11"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["machine_downtime"]), 0.5)

	def test_production_oee_report_counts_downtime_during_a_completed_shift_without_production(
		self,
	) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift_1 = self._create_shift_for_label("2026-07-12", "1", clear_planned_losses=True)
		shift_2 = self._create_shift_for_label("2026-07-12", "2", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-07-12",
			planned_start="2026-07-12 08:00:00",
			planned_end="2026-07-12 09:00:00",
			actual_start="2026-07-12 08:00:00",
			actual_end="2026-07-12 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift_1.name,
		)
		frappe.db.set_value("Shift", shift_2.name, "status", "Completed", update_modified=False)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-12 15:30:00",
			to_time="2026-07-12 16:30:00",
			shift_name=None,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2026-07-12", "to_date": "2026-07-12"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		# Shift 2's downtime counts, so Shift 2's available time counts too (ADR 0004, #259).
		self.assertEqual(float(rows[0]["avl_time_hrs"]), 16.0)
		self.assertEqual(float(rows[0]["machine_downtime"]), 1.0)
		self.assertEqual(float(rows[0]["running_time"]), 15.0)

	# --- #259: available time follows counted downtime; same-reason losses merge across midnight ---

	def _add_planned_loss(self, shift_name: str, start_time: str, end_time: str) -> None:
		frappe.get_doc(
			{
				"doctype": "Loss Entry",
				"parenttype": "Shift",
				"parentfield": "planned_losses",
				"parent": shift_name,
				"downtime_reason": "00",
				"start_time": start_time,
				"end_time": end_time,
			}
		).db_insert()

	def test_production_oee_report_adds_available_time_of_a_shift_whose_downtime_counts(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift_1 = self._create_shift_for_label("2095-03-01", "1", clear_planned_losses=True)
		shift_2 = self._create_shift_for_label("2095-03-01", "2", clear_planned_losses=True)
		self._add_planned_loss(shift_1.name, "12:00:00", "12:30:00")
		self._add_planned_loss(shift_2.name, "20:00:00", "20:30:00")
		self._create_mock_submitted_entry(
			posting_date="2095-03-01",
			planned_start="2095-03-01 08:00:00",
			planned_end="2095-03-01 09:00:00",
			actual_start="2095-03-01 08:00:00",
			actual_end="2095-03-01 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift_1.name,
		)
		frappe.db.set_value("Shift", shift_2.name, "status", "Completed", update_modified=False)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2095-03-01 15:30:00",
			to_time="2095-03-02 00:00:00",
			shift_name=None,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2095-03-01", "to_date": "2095-03-01"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		row = rows[0]
		self.assertEqual(float(row["avl_time_hrs"]), 15.0)
		self.assertEqual(float(row["machine_downtime"]), 8.0)
		self.assertEqual(float(row["running_time"]), 7.0)
		self.assertGreater(float(row["availability_pct"]), 0)
		self.assertAlmostEqual(float(row["availability_pct"]), 7 / 15 * 100, places=4)

	def test_production_oee_report_unlinked_downtime_counts_identical_shift_windows_once(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift_a = self._create_shift_for_label("2095-03-02", "1")
		shift_b = self._create_shift_for_label("2095-03-02", "1", department="Test Department B")
		for shift in (shift_a, shift_b):
			frappe.db.set_value("Shift", shift.name, "status", "Completed", update_modified=False)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2095-03-02 12:00:00",
			to_time="2095-03-02 13:00:00",
			shift_name=None,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2095-03-02", "to_date": "2095-03-02"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertAlmostEqual(float(rows[0]["avl_time_hrs"]), 7.5, places=2)
		self.assertEqual(float(rows[0]["machine_downtime"]), 1.0)

	def test_production_oee_report_unlinked_downtime_skips_minutes_of_a_production_shift(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift_a = self._create_shift_for_label("2095-03-03", "1", clear_planned_losses=True)
		shift_b = self._create_shift_for_label(
			"2095-03-03", "1", clear_planned_losses=True, department="Test Department B"
		)
		frappe.db.set_value("Shift", shift_b.name, "status", "Completed", update_modified=False)
		self._create_mock_submitted_entry(
			posting_date="2095-03-03",
			planned_start="2095-03-03 08:00:00",
			planned_end="2095-03-03 09:00:00",
			actual_start="2095-03-03 08:00:00",
			actual_end="2095-03-03 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift_a.name,
		)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2095-03-03 12:00:00",
			to_time="2095-03-03 13:00:00",
			shift_name=None,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2095-03-03", "to_date": "2095-03-03"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["avl_time_hrs"]), 8.0)
		self.assertEqual(float(rows[0]["machine_downtime"]), 1.0)
		self.assertEqual(float(rows[0]["running_time"]), 7.0)

	def test_production_oee_report_merges_same_reason_losses_across_midnight(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		# 20:00-04:00, so both losses fall inside the shift window on either side of midnight.
		shift_2 = self._create_shift_for_label(
			"2095-03-04", "2", clear_planned_losses=True, planned_start_time="20:00:00"
		)
		self._create_mock_submitted_entry(
			posting_date="2095-03-04",
			planned_start="2095-03-04 20:00:00",
			planned_end="2095-03-05 04:00:00",
			actual_start="2095-03-04 20:00:00",
			actual_end="2095-03-05 04:00:00",
			fg_qty=100,
			rejection_qty=0,
			shift_name=shift_2.name,
			unplanned_losses=[
				{"downtime_reason": "00", "start_time": "23:30:00", "end_time": "00:30:00"},
				{"downtime_reason": "00", "start_time": "00:10:00", "end_time": "00:40:00"},
			],
		)

		_, rows, *_ = execute({"from_date": "2095-03-04", "to_date": "2095-03-04", "downtime_reason": ["00"]})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertAlmostEqual(float(rows[0]["reason_00_2nd"]), 70 / 60, places=4)
		self.assertAlmostEqual(float(rows[0]["total_loss_time"]), 70 / 60, places=4)

	# --- end #259 ---

	def test_production_oee_report_ignores_downtime_linked_to_another_shift(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift_1 = self._create_shift_for_label("2026-07-07", "1", clear_planned_losses=True)
		shift_2 = self._create_shift_for_label("2026-07-07", "2", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-07-07",
			planned_start="2026-07-07 08:00:00",
			planned_end="2026-07-07 09:00:00",
			actual_start="2026-07-07 08:00:00",
			actual_end="2026-07-07 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift_1.name,
		)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-07 12:00:00",
			to_time="2026-07-07 13:00:00",
			shift_name=shift_2.name,
			downtime_reason="00",
		)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-07 14:00:00",
			to_time="2026-07-07 14:30:00",
			shift_name=None,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2026-07-07", "to_date": "2026-07-07"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["machine_downtime"]), 0.5)

	def test_production_oee_report_ignores_cancelled_downtime_entries(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-08", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-07-08",
			planned_start="2026-07-08 08:00:00",
			planned_end="2026-07-08 09:00:00",
			actual_start="2026-07-08 08:00:00",
			actual_end="2026-07-08 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
		)
		cancelled = self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-08 12:00:00",
			to_time="2026-07-08 13:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)
		frappe.db.set_value("Downtime Entry", cancelled, "docstatus", 2, update_modified=False)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-08 14:00:00",
			to_time="2026-07-08 14:30:00",
			shift_name=shift.name,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2026-07-08", "to_date": "2026-07-08"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["machine_downtime"]), 0.5)

	def test_production_oee_report_ignores_downtime_on_another_workstation(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		other_workstation = self._ensure_oee_alt_workstation()
		shift = self._create_shift_for_label("2026-07-09", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-07-09",
			planned_start="2026-07-09 08:00:00",
			planned_end="2026-07-09 09:00:00",
			actual_start="2026-07-09 08:00:00",
			actual_end="2026-07-09 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
		)
		self._create_downtime_entry(
			workstation=other_workstation,
			from_time="2026-07-09 12:00:00",
			to_time="2026-07-09 13:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2026-07-09", "to_date": "2026-07-09"})
		production_row = next(row for row in rows if row["workstation"] == "Report Workstation")
		self.assertEqual(float(production_row["machine_downtime"]), 0.0)
		self.assertEqual(float(production_row["running_time"]), 8.0)
		other_row = next(row for row in rows if row["workstation"] == other_workstation)
		self.assertEqual(float(other_row["machine_downtime"]), 1.0)
		self.assertEqual(float(other_row["running_time"]), 0.0)

	def test_production_oee_report_keeps_machine_downtime_when_filtered_by_operation(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		operation = ensure_operation("Shearing")
		self._ensure_manufacture_operation_stock_entry_type(operation)
		shift = self._create_shift_for_label("2026-07-10", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-07-10",
			planned_start="2026-07-10 08:00:00",
			planned_end="2026-07-10 09:00:00",
			actual_start="2026-07-10 08:00:00",
			actual_end="2026-07-10 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
			stock_entry_type=operation,
		)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-10 12:00:00",
			to_time="2026-07-10 13:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)

		_, rows, *_ = execute(
			{
				"from_date": "2026-07-10",
				"to_date": "2026-07-10",
				"custom_pea_operation": operation,
			}
		)
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["machine_downtime"]), 1.0)
		self.assertEqual(float(rows[0]["running_time"]), 7.0)

	def test_production_oee_report_adds_a_row_for_machine_downtime_without_production(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-13", "1", clear_planned_losses=True)
		frappe.db.set_value("Shift", shift.name, "status", "Completed", update_modified=False)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-13 12:00:00",
			to_time="2026-07-13 13:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)

		columns, rows, *_ = execute({"from_date": "2026-07-13", "to_date": "2026-07-13"})
		downtime_fieldnames = [
			column.get("fieldname")
			for column in columns
			if "downtime" in str(column.get("fieldname")) or "gap" in str(column.get("fieldname"))
		]
		self.assertEqual(downtime_fieldnames, ["machine_downtime"])
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		row = rows[0]
		self.assertEqual(row["day"], "2026-07-13")
		self.assertEqual(row["workstation"], "Report Workstation")
		self.assertEqual(float(row["avl_time_hrs"]), 8.0)
		self.assertEqual(float(row["machine_downtime"]), 1.0)
		self.assertEqual(float(row["total_loss_time"]), 1.0)
		self.assertEqual(float(row["running_time"]), 0.0)
		self.assertEqual(float(row["total_strokes"]), 0.0)
		self.assertEqual(float(row["first_shift_strokes"]), 0.0)
		self.assertEqual(float(row["second_shift_strokes"]), 0.0)
		self.assertEqual(float(row["stroke_required"]), 0.0)
		self.assertEqual(float(row["rejection"]), 0.0)
		self.assertEqual(float(row["quality_pct"]), 0.0)
		self.assertEqual(float(row["std_spm"]), 2.0)
		self.assertEqual(float(row["act_spm"]), 0.0)
		self.assertEqual(float(row["productivity_pct"]), 0.0)
		self.assertEqual(float(row["availability_pct"]), 0.0)
		self.assertEqual(float(row["oee_mult_pct"]), 0.0)

	def test_production_oee_report_merges_overlapping_loss_entries_within_reason(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		ensure_downtime_reason("01")
		shift = self._create_shift_for_label("2026-06-18", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-18",
			planned_start="2026-06-18 08:00:00",
			planned_end="2026-06-18 12:00:00",
			actual_start="2026-06-18 08:00:00",
			actual_end="2026-06-18 12:00:00",
			fg_qty=100,
			rejection_qty=0,
			shift_name=shift.name,
			unplanned_losses=[
				{"downtime_reason": "01", "start_time": "10:00:00", "end_time": "11:00:00"},
				{"downtime_reason": "01", "start_time": "10:30:00", "end_time": "11:30:00"},
			],
		)

		_, rows, *_ = execute({"from_date": "2026-06-18", "to_date": "2026-06-18", "downtime_reason": ["01"]})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		row = rows[0]
		self.assertEqual(float(row["reason_01_1st"]), 1.5)
		self.assertEqual(float(row["total_loss_time"]), 1.5)
		self.assertEqual(float(row["running_time"]), 6.5)

	def test_production_oee_report_hides_downtime_only_rows_when_filtered_by_operation(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		operation = ensure_operation("Shearing")
		shift = self._create_shift_for_label("2026-07-14", "1", clear_planned_losses=True)
		frappe.db.set_value("Shift", shift.name, "status", "Completed", update_modified=False)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-14 12:00:00",
			to_time="2026-07-14 13:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)

		_, rows, *_ = execute(
			{
				"from_date": "2026-07-14",
				"to_date": "2026-07-14",
				"custom_pea_operation": operation,
			}
		)
		self.assertEqual(rows, [])

	def test_production_oee_report_downtime_only_row_uses_shift_minus_planned_losses(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-15", "1")
		frappe.db.set_value("Shift", shift.name, "status", "Completed", update_modified=False)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-15 12:00:00",
			to_time="2026-07-15 13:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2026-07-15", "to_date": "2026-07-15"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertAlmostEqual(float(rows[0]["avl_time_hrs"]), 7.5, places=2)
		self.assertEqual(float(rows[0]["machine_downtime"]), 1.0)
		self.assertEqual(float(rows[0]["running_time"]), 0.0)

	def test_production_oee_report_downtime_only_available_time_uses_joined_shifts_only(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift_1 = self._create_shift_for_label("2026-07-21", "1", clear_planned_losses=True)
		shift_2 = self._create_shift_for_label("2026-07-21", "2", clear_planned_losses=True)
		frappe.db.set_value("Shift", shift_1.name, "status", "Completed", update_modified=False)
		frappe.db.set_value("Shift", shift_2.name, "status", "Completed", update_modified=False)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-21 12:00:00",
			to_time="2026-07-21 13:00:00",
			shift_name=None,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2026-07-21", "to_date": "2026-07-21"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["avl_time_hrs"]), 8.0)
		self.assertEqual(float(rows[0]["machine_downtime"]), 1.0)
		self.assertEqual(float(rows[0]["running_time"]), 0.0)

	def test_production_oee_report_workstation_filter_limits_downtime_only_rows(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		other_workstation = self._ensure_oee_alt_workstation()
		shift = self._create_shift_for_label("2026-07-16", "1", clear_planned_losses=True)
		frappe.db.set_value("Shift", shift.name, "status", "Completed", update_modified=False)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-16 12:00:00",
			to_time="2026-07-16 13:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)
		self._create_downtime_entry(
			workstation=other_workstation,
			from_time="2026-07-16 14:00:00",
			to_time="2026-07-16 16:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)

		_, rows, *_ = execute(
			{
				"from_date": "2026-07-16",
				"to_date": "2026-07-16",
				"custom_pea_workstation": "Report Workstation",
			}
		)
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(rows[0]["workstation"], "Report Workstation")
		self.assertEqual(float(rows[0]["machine_downtime"]), 1.0)

	def test_production_oee_report_downtime_on_another_workstation_leaves_the_row_unchanged(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		other_workstation = self._ensure_oee_alt_workstation()
		shift = self._create_shift_for_label("2026-07-17", "1", clear_planned_losses=True)
		frappe.db.set_value("Shift", shift.name, "status", "Completed", update_modified=False)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-17 12:00:00",
			to_time="2026-07-17 13:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)
		self._create_downtime_entry(
			workstation=other_workstation,
			from_time="2026-07-17 12:00:00",
			to_time="2026-07-17 15:00:00",
			shift_name=shift.name,
			downtime_reason="00",
		)

		_, rows, *_ = execute({"from_date": "2026-07-17", "to_date": "2026-07-17"})
		row = next(item for item in rows if item["workstation"] == "Report Workstation")
		self.assertEqual(float(row["machine_downtime"]), 1.0)
		self.assertEqual(float(row["avl_time_hrs"]), 8.0)

	def test_production_oee_report_omits_a_workstation_with_neither_production_nor_downtime(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-18", "1", clear_planned_losses=True)
		frappe.db.set_value("Shift", shift.name, "status", "Completed", update_modified=False)

		_, rows, *_ = execute({"from_date": "2026-07-18", "to_date": "2026-07-18"})
		self.assertEqual(rows, [])

	def test_production_oee_report_ignores_downtime_on_a_running_or_draft_shift(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		running_shift = self._create_shift_for_label("2026-07-19", "1", clear_planned_losses=True)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-19 12:00:00",
			to_time="2026-07-19 13:00:00",
			shift_name=running_shift.name,
			downtime_reason="00",
		)
		draft_shift = self._create_shift_for_label("2026-07-20", "1", clear_planned_losses=True)
		frappe.db.set_value("Shift", draft_shift.name, "status", "Draft", update_modified=False)
		self._create_downtime_entry(
			workstation="Report Workstation",
			from_time="2026-07-20 12:00:00",
			to_time="2026-07-20 13:00:00",
			shift_name=draft_shift.name,
			downtime_reason="00",
		)

		_, running_rows, *_ = execute({"from_date": "2026-07-19", "to_date": "2026-07-19"})
		_, draft_rows, *_ = execute({"from_date": "2026-07-20", "to_date": "2026-07-20"})
		self.assertEqual(running_rows, [])
		self.assertEqual(draft_rows, [])

	def test_production_oee_report_availability_uses_shift_duration_hours(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-03", "1", clear_planned_losses=True)
		self._create_shift_for_label("2026-06-03", "2", clear_planned_losses=True)
		# Shift-2 is intentionally left without linked stock entries for this workstation group,
		# so availability must include only linked shift hours (Shift-1 => 8h).
		self._create_mock_submitted_entry(
			posting_date="2026-06-03",
			planned_start="2026-06-03 08:00:00",
			planned_end="2026-06-03 14:00:00",
			actual_start="2026-06-03 08:00:00",
			actual_end="2026-06-03 14:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
			unplanned_losses=[{"downtime_reason": "00", "start_time": "12:00:00", "end_time": "14:00:00"}],
		)

		_, rows, *_ = execute({"from_date": "2026-06-03", "to_date": "2026-06-03"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["avl_time_hrs"]), 8.0)
		self.assertEqual(float(rows[0]["running_time"]), 6.0)
		self.assertEqual(float(rows[0]["availability_pct"]), 75.0)

	def test_production_oee_report_preserves_raw_runtime_values(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-13", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-13",
			planned_start="2026-06-13 08:00:00",
			planned_end="2026-06-13 10:00:20",
			actual_start="2026-06-13 08:00:00",
			actual_end="2026-06-13 10:00:20",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
			unplanned_losses=[{"downtime_reason": "00", "start_time": "10:00:00", "end_time": "10:00:20"}],
		)

		_, rows, *_ = execute({"from_date": "2026-06-13", "to_date": "2026-06-13"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		row = rows[0]
		expected_total_loss_time = (20 / 60) / 60
		expected_running_time = 8 - expected_total_loss_time
		expected_availability_pct = (expected_running_time / 8) * 100
		derived_abs_tol = 1e-6
		self.assertAlmostEqual(float(row["total_loss_time"]), expected_total_loss_time, delta=derived_abs_tol)
		self.assertAlmostEqual(float(row["running_time"]), expected_running_time, delta=derived_abs_tol)
		self.assertAlmostEqual(
			float(row["availability_pct"]), expected_availability_pct, delta=derived_abs_tol
		)

	def test_production_oee_report_availability_includes_all_linked_shifts_for_a_workstation(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift_1 = self._create_shift_for_label("2026-08-10", "1", clear_planned_losses=True)
		shift_2 = self._create_shift_for_label("2026-08-10", "2", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-08-10",
			planned_start="2026-08-10 08:00:00",
			planned_end="2026-08-10 09:00:00",
			actual_start="2026-08-10 08:00:00",
			actual_end="2026-08-10 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift_1.name,
		)
		self._create_mock_submitted_entry(
			posting_date="2026-08-10",
			planned_start="2026-08-10 16:00:00",
			planned_end="2026-08-10 17:00:00",
			actual_start="2026-08-10 16:00:00",
			actual_end="2026-08-10 17:00:00",
			fg_qty=100,
			rejection_qty=0,
			shift_name=shift_2.name,
		)

		_, rows, *_ = execute({"from_date": "2026-08-10", "to_date": "2026-08-10"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["avl_time_hrs"]), 16.0)

	def test_production_oee_report_availability_scopes_to_workstation_linked_shifts(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		other_workstation = self._ensure_oee_alt_workstation()

		shift_1 = self._create_shift_for_label("2026-08-11", "1", clear_planned_losses=True)
		shift_2 = self._create_shift_for_label("2026-08-11", "2", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-08-11",
			planned_start="2026-08-11 08:00:00",
			planned_end="2026-08-11 09:00:00",
			actual_start="2026-08-11 08:00:00",
			actual_end="2026-08-11 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift_1.name,
			workstation="Report Workstation",
		)
		self._create_mock_submitted_entry(
			posting_date="2026-08-11",
			planned_start="2026-08-11 16:00:00",
			planned_end="2026-08-11 17:00:00",
			actual_start="2026-08-11 16:00:00",
			actual_end="2026-08-11 17:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift_2.name,
			workstation=other_workstation,
		)

		_, rows, *_ = execute({"from_date": "2026-08-11", "to_date": "2026-08-11"})
		self.assertEqual(len(rows), 3)  # data rows + Overall Row
		by_workstation = {row["workstation"]: row for row in rows}
		self.assertEqual(float(by_workstation["Report Workstation"]["avl_time_hrs"]), 8.0)
		self.assertEqual(float(by_workstation[other_workstation]["avl_time_hrs"]), 8.0)

	def test_production_oee_report_planned_loss_does_not_leak_from_unlinked_shift(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift_1 = self._create_shift_for_label("2026-08-12", "1", clear_planned_losses=True)
		self._create_shift_for_label("2026-08-12", "2")
		self._create_mock_submitted_entry(
			posting_date="2026-08-12",
			planned_start="2026-08-12 08:00:00",
			planned_end="2026-08-12 09:00:00",
			actual_start="2026-08-12 08:00:00",
			actual_end="2026-08-12 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift_1.name,
		)

		_, rows, *_ = execute({"from_date": "2026-08-12", "to_date": "2026-08-12"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["avl_time_hrs"]), 8.0)

	def test_production_oee_report_deducts_shift_planned_losses_from_availability(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-12", "1")
		self._create_mock_submitted_entry(
			posting_date="2026-06-12",
			planned_start="2026-06-12 08:00:00",
			planned_end="2026-06-12 09:00:00",
			actual_start="2026-06-12 08:00:00",
			actual_end="2026-06-12 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
		)

		_, rows, *_ = execute({"from_date": "2026-06-12", "to_date": "2026-06-12"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		# 8-hour shift with default planned losses totaling 30 minutes.
		self.assertAlmostEqual(float(rows[0]["avl_time_hrs"]), 7.5, places=2)
		self.assertAlmostEqual(float(rows[0]["running_time"]), 7.5, places=2)
		self.assertAlmostEqual(float(rows[0]["availability_pct"]), 100.0, places=2)

	def test_production_oee_report_availability_ignores_draft_shifts(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-10", "1", clear_planned_losses=True)
		draft_shift = self._create_shift_for_label("2026-06-10", "2", clear_planned_losses=True)
		frappe.db.set_value("Shift", draft_shift.name, "status", "Draft", update_modified=False)
		self._create_mock_submitted_entry(
			posting_date="2026-06-10",
			planned_start="2026-06-10 08:00:00",
			planned_end="2026-06-10 09:00:00",
			actual_start="2026-06-10 08:00:00",
			actual_end="2026-06-10 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
		)

		_, rows, *_ = execute({"from_date": "2026-06-10", "to_date": "2026-06-10"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["avl_time_hrs"]), 8.0)

	def test_production_oee_report_excludes_entries_without_a_shift(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		self._create_mock_submitted_entry(
			posting_date="2026-06-11",
			planned_start="2026-06-11 08:00:00",
			planned_end="2026-06-11 09:00:00",
			actual_start="2026-06-11 08:00:00",
			actual_end="2026-06-11 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name="",
		)

		_, rows, *_ = execute({"from_date": "2026-06-11", "to_date": "2026-06-11"})
		self.assertEqual(rows, [])

	def test_production_oee_report_zero_production_time_uses_workstation_standard_spm(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		frappe.db.set_value("Workstation", "Report Workstation", "custom_pea_standard_spm", 2)
		shift = self._create_shift_for_label("2026-06-04", "1", clear_planned_losses=True)
		entry = self._create_mock_submitted_entry(
			posting_date="2026-06-04",
			planned_start="2026-06-04 08:00:00",
			planned_end="2026-06-04 08:00:00",
			actual_start="2026-06-04 08:00:00",
			actual_end="2026-06-04 08:00:00",
			fg_qty=120,
			rejection_qty=0,
			standard_spm=2,
			shift_name=shift.name,
		)
		# Entry rate differs from Workstation but has no production minutes — use Workstation SPM.
		frappe.db.set_value("Stock Entry", entry.name, "custom_pea_standard_spm", 9, update_modified=False)
		frappe.db.set_value(
			"Stock Entry",
			entry.name,
			{"custom_pea_production_time_mins": 0, "custom_pea_actual_duration_mins": 0},
			update_modified=False,
		)
		_, rows, *_ = execute({"from_date": "2026-06-04", "to_date": "2026-06-04"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["std_spm"]), 2.0)
		self.assertEqual(float(rows[0]["productivity_pct"]), 12.5)

	def test_production_oee_report_weights_standard_spm_by_production_time(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-12", "1", clear_planned_losses=True)
		first_entry = self._create_mock_submitted_entry(
			posting_date="2026-06-12",
			planned_start="2026-06-12 08:00:00",
			planned_end="2026-06-12 08:30:00",
			actual_start="2026-06-12 08:00:00",
			actual_end="2026-06-12 08:30:00",
			fg_qty=60,
			rejection_qty=0,
			standard_spm=2,
			shift_name=shift.name,
		)
		second_entry = self._create_mock_submitted_entry(
			posting_date="2026-06-12",
			planned_start="2026-06-12 09:00:00",
			planned_end="2026-06-12 09:30:00",
			actual_start="2026-06-12 09:00:00",
			actual_end="2026-06-12 09:30:00",
			fg_qty=60,
			rejection_qty=0,
			standard_spm=2,
			shift_name=shift.name,
		)
		# fetch_from copies Workstation SPM on save; pin distinct historical rates for weighting.
		frappe.db.set_value(
			"Stock Entry", first_entry.name, "custom_pea_standard_spm", 2, update_modified=False
		)
		frappe.db.set_value(
			"Stock Entry", second_entry.name, "custom_pea_standard_spm", 9, update_modified=False
		)

		_, rows, *_ = execute({"from_date": "2026-06-12", "to_date": "2026-06-12"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		# Equal 30-minute production windows: (2*30 + 9*30) / 60 = 5.5
		self.assertEqual(float(rows[0]["std_spm"]), 5.5)

	def test_production_oee_report_uses_completed_shift_extension(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-01", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-07-01",
			planned_start="2026-07-01 08:00:00",
			planned_end="2026-07-01 09:00:00",
			actual_start="2026-07-01 08:00:00",
			actual_end="2026-07-01 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
			complete_shift=False,
		)

		_, rows, *_ = execute({"from_date": "2026-07-01", "to_date": "2026-07-01"})
		self.assertEqual(rows, [])

		running_doc = frappe.get_doc("Shift", shift.name)
		running_doc.shift_duration = "10"
		running_doc.flags.ignore_links = True
		running_doc.save()
		frappe.db.delete("Loss Entry", {"parenttype": "Shift", "parent": shift.name})
		frappe.db.set_value("Shift", shift.name, "status", "Completed", update_modified=False)

		_, rows, *_ = execute({"from_date": "2026-07-01", "to_date": "2026-07-01"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["avl_time_hrs"]), 10.0)

	def test_production_oee_shift_label_cache_reuses_loaded_shift_labels(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			_get_shift_labels,
		)

		shift_label_cache = {"SHIFT-1": "1"}
		with patch(
			"production_entry_app.production_entry_app.report.production_oee_report.production_oee_report.get_report_rows",
			return_value=[{"name": "SHIFT-2", "shift_label": "2"}],
		) as get_report_rows:
			labels = _get_shift_labels(["SHIFT-1", "SHIFT-2"], shift_label_cache)

		self.assertEqual(labels, {"SHIFT-1": "1", "SHIFT-2": "2"})
		get_report_rows.assert_called_once_with(
			"Shift",
			filters={"name": ["in", ["SHIFT-2"]]},
			fields=["name", "shift_label"],
			limit_page_length=0,
		)

		with patch(
			"production_entry_app.production_entry_app.report.production_oee_report.production_oee_report.get_report_rows",
		) as get_report_rows:
			labels = _get_shift_labels(["SHIFT-1", "SHIFT-2"], shift_label_cache)

		self.assertEqual(labels, {"SHIFT-1": "1", "SHIFT-2": "2"})
		get_report_rows.assert_not_called()

	def test_operator_efficiency_report_groups_by_operator(self) -> None:
		from production_entry_app.production_entry_app.report.operator_efficiency_report.operator_efficiency_report import (
			execute,
		)

		first_shift = self._create_shift_for_label("2026-06-02", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-02",
			planned_start="2026-06-02 08:00:00",
			planned_end="2026-06-02 09:00:00",
			actual_start="2026-06-02 08:00:00",
			actual_end="2026-06-02 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=first_shift.name,
			complete_shift=False,
		)
		self._create_mock_submitted_entry(
			posting_date="2026-06-02",
			planned_start="2026-06-02 10:00:00",
			planned_end="2026-06-02 11:00:00",
			actual_start="2026-06-02 10:00:00",
			actual_end="2026-06-02 11:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=first_shift.name,
		)

		_, rows = execute({"from_date": "2026-06-02", "to_date": "2026-06-02"})
		self.assertEqual(len(rows), 2)  # group + Overall Row
		self.assertEqual(rows[0]["operator"], "Report Operator")
		self.assertEqual(int(rows[0]["entries"]), 2)
		self.assertEqual(float(rows[0]["total_units"]), 240.0)
		self.assertEqual(float(rows[0]["operator_efficiency_pct"]), 100.0)
		self.assertEqual(rows[-1]["operator"], "Overall")
		self.assertEqual(rows[-1]["bold"], 1)
		self.assertEqual(int(rows[-1]["entries"]), 2)
		self.assertEqual(float(rows[-1]["total_units"]), 240.0)
		self.assertEqual(float(rows[-1]["operator_efficiency_pct"]), 100.0)

	def test_operator_efficiency_report_filters_by_operation_stock_entry_type(self) -> None:
		from production_entry_app.production_entry_app.report.operator_efficiency_report.operator_efficiency_report import (
			execute,
		)

		shearing = ensure_operation("Shearing")
		blanking = ensure_operation("Blanking")
		self._ensure_manufacture_operation_stock_entry_type(shearing)
		self._ensure_manufacture_operation_stock_entry_type(blanking)
		shift = self._create_shift_for_label("2090-10-01", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2090-10-01",
			planned_start="2090-10-01 08:00:00",
			planned_end="2090-10-01 09:00:00",
			actual_start="2090-10-01 08:00:00",
			actual_end="2090-10-01 09:00:00",
			fg_qty=40,
			rejection_qty=0,
			total_strokes=41,
			shift_name=shift.name,
			stock_entry_type=shearing,
		)
		self._create_mock_submitted_entry(
			posting_date="2090-10-01",
			planned_start="2090-10-01 10:00:00",
			planned_end="2090-10-01 11:00:00",
			actual_start="2090-10-01 10:00:00",
			actual_end="2090-10-01 11:00:00",
			fg_qty=55,
			rejection_qty=0,
			total_strokes=56,
			shift_name=shift.name,
			stock_entry_type=blanking,
		)

		_, rows = execute(
			{
				"from_date": "2090-10-01",
				"to_date": "2090-10-01",
				"custom_pea_operation": blanking,
			}
		)
		self.assertEqual(len(rows), 2)  # group + Overall Row
		self.assertEqual(int(rows[0]["entries"]), 1)
		self.assertEqual(float(rows[0]["total_units"]), 55.0)

	def test_efficiency_reports_use_strokes_for_speed_and_parts_for_quality_quantities(self) -> None:
		from production_entry_app.production_entry_app.report.operator_efficiency_report.operator_efficiency_report import (
			execute as operator_execute,
		)
		from production_entry_app.production_entry_app.report.workstation_efficiency_report.workstation_efficiency_report import (
			execute as workstation_execute,
		)

		shift = self._create_shift_for_label("2026-06-16", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-16",
			planned_start="2026-06-16 08:00:00",
			planned_end="2026-06-16 09:00:00",
			actual_start="2026-06-16 08:00:00",
			actual_end="2026-06-16 09:00:00",
			fg_qty=120,
			rejection_qty=20,
			total_strokes=60,
			standard_spm=2,
			shift_name=shift.name,
		)

		for execute, efficiency_field in (
			(operator_execute, "operator_efficiency_pct"),
			(workstation_execute, "workstation_efficiency_pct"),
		):
			with self.subTest(report=efficiency_field):
				_, rows, *_ = execute({"from_date": "2026-06-16", "to_date": "2026-06-16"})
				self.assertEqual(len(rows), 2)  # group + Overall Row
				self.assertEqual(float(rows[0]["good_qty"]), 100.0)
				self.assertEqual(float(rows[0]["rejection_qty"]), 20.0)
				self.assertEqual(float(rows[0]["total_units"]), 120.0)
				self.assertEqual(float(rows[0]["actual_spm"]), 1.0)
				self.assertEqual(float(rows[0][efficiency_field]), 50.0)

	def test_operator_efficiency_report_uses_fixed_group_standard_spm(self) -> None:
		from production_entry_app.production_entry_app.report.operator_efficiency_report.operator_efficiency_report import (
			execute,
		)

		frappe.db.set_value("Workstation", "Report Workstation", "custom_pea_standard_spm", 4)

		first_shift = self._create_shift_for_label("2026-06-02", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-02",
			planned_start="2026-06-02 08:00:00",
			planned_end="2026-06-02 08:10:00",
			actual_start="2026-06-02 08:00:00",
			actual_end="2026-06-02 08:10:00",
			fg_qty=100,
			rejection_qty=0,
			standard_spm=4,
			shift_name=first_shift.name,
			complete_shift=False,
		)
		self._create_mock_submitted_entry(
			posting_date="2026-06-02",
			planned_start="2026-06-02 09:00:00",
			planned_end="2026-06-02 09:50:00",
			actual_start="2026-06-02 09:00:00",
			actual_end="2026-06-02 09:50:00",
			fg_qty=100,
			rejection_qty=0,
			standard_spm=4,
			shift_name=first_shift.name,
		)

		_, rows = execute({"from_date": "2026-06-02", "to_date": "2026-06-02"})
		self.assertEqual(len(rows), 2)  # group + Overall Row
		self.assertAlmostEqual(float(rows[0]["actual_spm"]), 3.333, places=3)
		self.assertEqual(float(rows[0]["standard_spm"]), 4.0)
		self.assertAlmostEqual(float(rows[0]["operator_efficiency_pct"]), 83.33, delta=0.02)

	def test_operator_efficiency_report_subtracts_setup_and_loss_time(self) -> None:
		from production_entry_app.production_entry_app.report.operator_efficiency_report.operator_efficiency_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-14", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-14",
			planned_start="2026-06-14 08:00:00",
			planned_end="2026-06-14 09:00:00",
			actual_start="2026-06-14 08:00:00",
			actual_end="2026-06-14 09:00:00",
			fg_qty=60,
			rejection_qty=0,
			standard_spm=2,
			shift_name=shift.name,
			unplanned_losses=[
				{"downtime_reason": "01", "start_time": "08:00:00", "end_time": "08:30:00"},
				{"downtime_reason": "05", "start_time": "08:30:00", "end_time": "08:45:00"},
			],
		)

		_, rows = execute({"from_date": "2026-06-14", "to_date": "2026-06-14"})
		self.assertEqual(len(rows), 2)  # group + Overall Row
		# 60 strokes over 15 minutes production time => 4 SPM, standard=2 => 200% efficiency.
		self.assertAlmostEqual(float(rows[0]["actual_spm"]), 4.0, places=3)
		self.assertAlmostEqual(float(rows[0]["standard_spm"]), 2.0, places=3)
		self.assertAlmostEqual(float(rows[0]["operator_efficiency_pct"]), 200.0, places=2)

	def test_operator_efficiency_report_uses_shift_planned_break_deduction(self) -> None:
		from production_entry_app.production_entry_app.report.operator_efficiency_report.operator_efficiency_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-14", "1")
		self._create_mock_submitted_entry(
			posting_date="2026-06-14",
			planned_start="2026-06-14 08:00:00",
			planned_end="2026-06-14 16:00:00",
			actual_start="2026-06-14 08:50:00",
			actual_end="2026-06-14 09:20:00",
			fg_qty=30,
			rejection_qty=0,
			standard_spm=1,
			shift_name=shift.name,
		)

		_, rows = execute({"from_date": "2026-06-14", "to_date": "2026-06-14"})
		self.assertEqual(len(rows), 2)  # group + Overall Row
		# Tea Break (09:00-09:10) is deducted from the 30 min window => 20 min production.
		self.assertAlmostEqual(float(rows[0]["actual_spm"]), 1.5, places=3)

	def test_workstation_efficiency_report_groups_by_workstation(self) -> None:
		from production_entry_app.production_entry_app.report.workstation_efficiency_report.workstation_efficiency_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-03", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-03",
			planned_start="2026-06-03 08:00:00",
			planned_end="2026-06-03 09:00:00",
			actual_start="2026-06-03 08:00:00",
			actual_end="2026-06-03 09:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
		)

		_, rows, *_ = execute({"from_date": "2026-06-03", "to_date": "2026-06-03"})
		self.assertEqual(len(rows), 2)  # group + Overall Row
		self.assertEqual(rows[0]["workstation"], "Report Workstation")
		self.assertEqual(int(rows[0]["entries"]), 1)
		self.assertEqual(float(rows[0]["actual_spm"]), 2.0)
		self.assertEqual(float(rows[0]["workstation_efficiency_pct"]), 100.0)

	def test_workstation_efficiency_report_subtracts_setup_and_loss_time(self) -> None:
		from production_entry_app.production_entry_app.report.workstation_efficiency_report.workstation_efficiency_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-15", "1", clear_planned_losses=True)
		frappe.db.set_value("Workstation", "Report Workstation", "custom_pea_standard_spm", 3)
		self._create_mock_submitted_entry(
			posting_date="2026-06-15",
			planned_start="2026-06-15 08:00:00",
			planned_end="2026-06-15 09:00:00",
			actual_start="2026-06-15 08:00:00",
			actual_end="2026-06-15 09:00:00",
			fg_qty=90,
			rejection_qty=0,
			standard_spm=3,
			shift_name=shift.name,
			unplanned_losses=[
				{"downtime_reason": "01", "start_time": "08:00:00", "end_time": "08:20:00"},
				{"downtime_reason": "05", "start_time": "08:20:00", "end_time": "08:30:00"},
			],
		)

		_, rows, *_ = execute({"from_date": "2026-06-15", "to_date": "2026-06-15"})
		self.assertEqual(len(rows), 2)  # group + Overall Row
		# 90 strokes over 30 minutes production time => 3 SPM, standard=3 => 100% efficiency.
		self.assertAlmostEqual(float(rows[0]["actual_spm"]), 3.0, places=3)
		self.assertAlmostEqual(float(rows[0]["standard_spm"]), 3.0, places=3)
		self.assertAlmostEqual(float(rows[0]["workstation_efficiency_pct"]), 100.0, places=2)

	def test_workstation_efficiency_report_uses_fixed_group_standard_spm(self) -> None:
		from production_entry_app.production_entry_app.report.workstation_efficiency_report.workstation_efficiency_report import (
			execute,
		)

		frappe.db.set_value("Workstation", "Report Workstation", "custom_pea_standard_spm", 4)
		shift = self._create_shift_for_label("2026-06-15", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-06-15",
			planned_start="2026-06-15 08:00:00",
			planned_end="2026-06-15 08:10:00",
			actual_start="2026-06-15 08:00:00",
			actual_end="2026-06-15 08:10:00",
			fg_qty=100,
			rejection_qty=0,
			standard_spm=4,
			shift_name=shift.name,
			complete_shift=False,
		)
		self._create_mock_submitted_entry(
			posting_date="2026-06-15",
			planned_start="2026-06-15 09:00:00",
			planned_end="2026-06-15 09:50:00",
			actual_start="2026-06-15 09:00:00",
			actual_end="2026-06-15 09:50:00",
			fg_qty=100,
			rejection_qty=0,
			standard_spm=4,
			shift_name=shift.name,
		)

		_, rows, *_ = execute({"from_date": "2026-06-15", "to_date": "2026-06-15"})
		self.assertEqual(len(rows), 2)  # group + Overall Row
		self.assertAlmostEqual(float(rows[0]["actual_spm"]), 3.333, places=3)
		self.assertEqual(float(rows[0]["standard_spm"]), 4.0)
		self.assertAlmostEqual(float(rows[0]["workstation_efficiency_pct"]), 83.33, delta=0.02)

	def test_efficiency_reports_use_weighted_standard_spm(self) -> None:
		from production_entry_app.production_entry_app.report.operator_efficiency_report.operator_efficiency_report import (
			execute as execute_operator,
		)
		from production_entry_app.production_entry_app.report.workstation_efficiency_report.workstation_efficiency_report import (
			execute as execute_workstation,
		)

		shift = self._create_shift_for_label("2026-06-20", "1", clear_planned_losses=True)
		# Entry Standard SPM is fetched from the Workstation on save; change the
		# workstation rate between entries to simulate a master change over time.
		frappe.db.set_value("Workstation", "Report Workstation", "custom_pea_standard_spm", 10)
		self._create_mock_submitted_entry(
			posting_date="2026-06-20",
			planned_start="2026-06-20 08:00:00",
			planned_end="2026-06-20 09:00:00",
			actual_start="2026-06-20 08:00:00",
			actual_end="2026-06-20 09:00:00",
			fg_qty=600,
			rejection_qty=0,
			standard_spm=10,
			shift_name=shift.name,
			complete_shift=False,
		)
		frappe.db.set_value("Workstation", "Report Workstation", "custom_pea_standard_spm", 20)
		self._create_mock_submitted_entry(
			posting_date="2026-06-20",
			planned_start="2026-06-20 09:00:00",
			planned_end="2026-06-20 10:00:00",
			actual_start="2026-06-20 09:00:00",
			actual_end="2026-06-20 10:00:00",
			fg_qty=1200,
			rejection_qty=0,
			standard_spm=20,
			shift_name=shift.name,
		)

		filters = {"from_date": "2026-06-20", "to_date": "2026-06-20"}
		for execute, efficiency_field in (
			(execute_operator, "operator_efficiency_pct"),
			(execute_workstation, "workstation_efficiency_pct"),
		):
			with self.subTest(efficiency_field=efficiency_field):
				_, rows, *_ = execute(filters)
				self.assertEqual(len(rows), 2)  # group + Overall Row
				self.assertAlmostEqual(float(rows[0]["actual_spm"]), 15.0, places=3)
				self.assertAlmostEqual(float(rows[0]["standard_spm"]), 15.0, places=3)
				self.assertAlmostEqual(float(rows[0][efficiency_field]), 100.0, places=2)

	def test_aggregate_efficiency_ignores_raw_duration_when_production_time_is_zero(self) -> None:
		from production_entry_app.production_entry_app.report.report_utils import (
			aggregate_efficiency_by_field,
			build_efficiency_rows,
		)

		entries = [
			{
				"custom_pea_operator": "Report Operator",
				"_good_qty": 0,
				"_rejection_qty": 0,
				"_rework_qty": 0,
				"_total_strokes": 0,
				"_production_time_mins": 0,
				"_duration_mins": 60,
				"custom_pea_standard_spm": 2,
				"custom_pea_actual_spm": 0,
			},
			{
				"custom_pea_operator": "Report Operator",
				"_good_qty": 60,
				"_rejection_qty": 0,
				"_rework_qty": 0,
				"_total_strokes": 60,
				"_production_time_mins": 30,
				"_duration_mins": 30,
				"custom_pea_standard_spm": 2,
				"custom_pea_actual_spm": 2,
			},
		]

		aggregates = aggregate_efficiency_by_field(entries, "custom_pea_operator")
		self.assertEqual(flt(aggregates["Report Operator"]["duration_mins"]), 30.0)

		rows = build_efficiency_rows(aggregates, "operator", "operator_efficiency_pct")
		self.assertEqual(len(rows), 1)
		self.assertAlmostEqual(float(rows[0]["actual_spm"]), 2.0, places=3)
		self.assertAlmostEqual(float(rows[0]["standard_spm"]), 2.0, places=3)

	def test_efficiency_overall_row_recomputes_spm_and_efficiency_from_summed_bases(self) -> None:
		from production_entry_app.production_entry_app.report.report_utils import (
			aggregate_efficiency_by_field,
			build_efficiency_rows_with_overall,
		)

		def make_entry(operator: str, units: float, strokes: float, mins: float, std_spm: float) -> dict:
			return {
				"custom_pea_operator": operator,
				"_good_qty": units,
				"_rejection_qty": 0,
				"_rework_qty": 1,
				"_total_strokes": strokes,
				"_production_time_mins": mins,
				"_duration_mins": mins,
				"custom_pea_standard_spm": std_spm,
				"custom_pea_actual_spm": 0,
			}

		aggregates = aggregate_efficiency_by_field(
			[make_entry("A", 100, 600, 60, 2), make_entry("B", 300, 1800, 60, 10)], "custom_pea_operator"
		)

		rows = build_efficiency_rows_with_overall(aggregates, "operator", "operator_efficiency_pct")

		self.assertEqual([row["operator"] for row in rows], ["A", "B", "Overall"])
		overall = rows[-1]
		self.assertEqual(overall["bold"], 1)
		self.assertEqual(overall["entries"], 2)
		self.assertEqual(overall["good_qty"], 400)
		self.assertEqual(overall["rework_qty"], 2)
		self.assertEqual(overall["total_units"], 402)  # good + rejection + rework
		# 2400 strokes / 120 mins, not the mean of 10 and 30.
		self.assertAlmostEqual(overall["actual_spm"], 20.0, places=6)
		# Standard SPM is production-time weighted: (2*60 + 10*60) / 120.
		self.assertAlmostEqual(overall["standard_spm"], 6.0, places=6)
		self.assertAlmostEqual(overall["operator_efficiency_pct"], 20 / 6 * 100, places=6)

	def test_efficiency_overall_row_is_omitted_without_data(self) -> None:
		from production_entry_app.production_entry_app.report.report_utils import (
			build_efficiency_rows_with_overall,
			new_efficiency_aggregates,
		)

		self.assertEqual(
			build_efficiency_rows_with_overall(new_efficiency_aggregates(), "operator", "pct"), []
		)

	def test_aggregate_efficiency_uses_weighted_standard_spm(self) -> None:
		from production_entry_app.production_entry_app.report.report_utils import (
			aggregate_efficiency_by_field,
			build_efficiency_rows,
		)

		def make_entry(strokes: float, mins: float, standard_spm: float) -> dict:
			return {
				"custom_pea_operator": "Report Operator",
				"custom_pea_workstation": "Report Workstation",
				"_good_qty": strokes,
				"_rejection_qty": 0,
				"_rework_qty": 0,
				"_total_strokes": strokes,
				"_production_time_mins": mins,
				"_duration_mins": mins,
				"custom_pea_standard_spm": standard_spm,
				"custom_pea_actual_spm": 0,
			}

		base_entries = [
			make_entry(600, 60, 10),
			make_entry(1200, 60, 20),
		]
		for entries in (base_entries, list(reversed(base_entries))):
			with self.subTest(first_standard_spm=entries[0]["custom_pea_standard_spm"]):
				aggregates = aggregate_efficiency_by_field(entries, "custom_pea_operator")
				rows = build_efficiency_rows(aggregates, "operator", "operator_efficiency_pct")
				self.assertEqual(len(rows), 1)
				self.assertAlmostEqual(float(rows[0]["actual_spm"]), 15.0, places=3)
				self.assertAlmostEqual(float(rows[0]["standard_spm"]), 15.0, places=3)
				self.assertAlmostEqual(float(rows[0]["operator_efficiency_pct"]), 100.0, places=2)

		# Workstation grouping shares the same weighted aggregation.
		aggregates = aggregate_efficiency_by_field(base_entries, "custom_pea_workstation")
		rows = build_efficiency_rows(aggregates, "workstation", "workstation_efficiency_pct")
		self.assertAlmostEqual(float(rows[0]["standard_spm"]), 15.0, places=3)
		self.assertAlmostEqual(float(rows[0]["workstation_efficiency_pct"]), 100.0, places=2)

		# Entries without positive production minutes and Standard SPM stay out of the weight.
		entries = [*base_entries, make_entry(0, 0, 50), make_entry(100, 10, 0)]
		aggregates = aggregate_efficiency_by_field(entries, "custom_pea_operator")
		rows = build_efficiency_rows(aggregates, "operator", "operator_efficiency_pct")
		self.assertAlmostEqual(float(rows[0]["standard_spm"]), 15.0, places=3)

		# No eligible entries: zero standard and efficiency, no division by zero.
		aggregates = aggregate_efficiency_by_field([make_entry(0, 0, 5)], "custom_pea_operator")
		rows = build_efficiency_rows(aggregates, "operator", "operator_efficiency_pct")
		self.assertEqual(float(rows[0]["standard_spm"]), 0.0)
		self.assertEqual(float(rows[0]["operator_efficiency_pct"]), 0.0)

	def test_parent_quantity_metrics_split_rejection_and_rework(self) -> None:
		from production_entry_app.production_entry_app.report.report_utils import get_parent_quantity_metrics

		shift = self._create_shift_for_label("2094-06-06", "1")
		entry = self._create_mock_submitted_entry_with_breakup(
			posting_date="2094-06-06",
			planned_start="2094-06-06 08:00:00",
			planned_end="2094-06-06 09:00:00",
			actual_start="2094-06-06 08:00:00",
			actual_end="2094-06-06 09:00:00",
			fg_qty=100,
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Burr", "qty": 3, "is_rework": 1},
				{"rejection_reason": "Crack", "qty": 2, "is_rework": 0},
			],
		)
		finished_row = frappe.db.get_value(
			"Stock Entry Detail",
			{"parent": entry.name, "is_finished_item": 1, "custom_pea_is_rejection_item": 0},
			"name",
		)
		frappe.db.set_value(
			"Stock Entry Detail",
			finished_row,
			{"qty": 47.5, "conversion_factor": 2, "transfer_qty": 95},
			update_modified=False,
		)

		metrics = get_parent_quantity_metrics([entry.name], include_rework=True)[entry.name]
		self.assertEqual(float(metrics["good_qty"]), 95.0)
		self.assertEqual(float(metrics["rejection_qty"]), 2.0)
		self.assertEqual(float(metrics["rework_qty"]), 3.0)
		self.assertEqual(float(metrics["total_rejected_qty"]), 5.0)

	def test_get_entry_raw_duration_minutes_falls_back_to_datetime_delta(self) -> None:
		from production_entry_app.production_entry_app.report.report_utils import (
			get_entry_raw_duration_minutes,
		)

		entry = {
			"custom_pea_actual_duration_mins": 0,
			"custom_pea_actual_start_date": "2026-08-20 08:00:00",
			"custom_pea_actual_end_date": "2026-08-20 08:45:00",
		}
		self.assertEqual(float(get_entry_raw_duration_minutes(entry)), 45.0)

	def test_efficiency_oee_and_daily_reports_include_rework_values(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute as daily_execute,
		)
		from production_entry_app.production_entry_app.report.operator_efficiency_report.operator_efficiency_report import (
			execute as operator_execute,
		)
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute as oee_execute,
		)
		from production_entry_app.production_entry_app.report.workstation_efficiency_report.workstation_efficiency_report import (
			execute as workstation_execute,
		)

		shift = self._create_shift_for_label("2094-06-07", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2094-06-07",
			planned_start="2094-06-07 08:00:00",
			planned_end="2094-06-07 09:00:00",
			actual_start="2094-06-07 08:00:00",
			actual_end="2094-06-07 09:00:00",
			fg_qty=100,
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Burr", "qty": 3, "is_rework": 1},
				{"rejection_reason": "Crack", "qty": 2, "is_rework": 0},
			],
		)

		operator_columns, operator_rows = operator_execute(
			{"from_date": "2094-06-07", "to_date": "2094-06-07"}
		)
		workstation_columns, workstation_rows, *_ = workstation_execute(
			{"from_date": "2094-06-07", "to_date": "2094-06-07"}
		)
		_, oee_rows, *_ = oee_execute({"from_date": "2094-06-07", "to_date": "2094-06-07"})
		daily_columns, daily_rows, *_ = daily_execute(
			{
				"from_date": "2094-06-07",
				"to_date": "2094-06-07",
				"custom_pea_operator": "Report Operator",
			}
		)

		self.assertIn("rework_qty", [c.get("fieldname") for c in operator_columns])
		self.assertIn("rework_qty", [c.get("fieldname") for c in workstation_columns])
		self.assertIn("rework", [c.get("fieldname") for c in daily_columns])
		self.assertEqual(float(operator_rows[0]["rejection_qty"]), 2.0)
		self.assertEqual(float(operator_rows[0]["rework_qty"]), 3.0)
		self.assertEqual(float(workstation_rows[0]["rejection_qty"]), 2.0)
		self.assertEqual(float(workstation_rows[0]["rework_qty"]), 3.0)
		self.assertEqual(float(operator_rows[0]["total_units"]), 100.0)  # fg_completed_qty
		self.assertEqual(float(operator_rows[-1]["total_units"]), 100.0)  # fg_completed_qty
		self.assertEqual(float(workstation_rows[0]["total_units"]), 100.0)  # fg_completed_qty
		self.assertEqual(float(workstation_rows[-1]["total_units"]), 100.0)  # fg_completed_qty
		self.assertEqual(float(oee_rows[0]["rejection"]), 5.0)
		self.assertEqual(float(oee_rows[0]["quality_pct"]), 95.0)
		self.assertEqual(float(daily_rows[0]["rejection"]), 2.0)
		self.assertEqual(float(daily_rows[0]["rework"]), 3.0)

	def test_die_tool_stroke_report_uses_counter_and_maintenance(self) -> None:
		from production_entry_app.production_entry_app.report.die_tool_stroke_and_maintenance_report.die_tool_stroke_and_maintenance_report import (
			execute,
		)

		frappe.get_doc(
			{
				"doctype": "Die Tool Counter",
				"die_tool_item": self.fg_item,
				"current_stroke_count": 500,
				"stroke_capacity": 1000,
				"warning_threshold_pct": 90,
			}
		).insert(ignore_permissions=True)

		maintenance = frappe.get_doc(
			{
				"doctype": "Die Tool Maintenance Log",
				"die_tool_item": self.fg_item,
				"maintenance_date": "2026-06-04 12:00:00",
				"remarks": "Routine maintenance",
			}
		).insert(ignore_permissions=True)
		maintenance.submit()

		_, rows = execute({"item_code": self.fg_item})
		self.assertEqual(len(rows), 2)  # counter + Overall Row
		self.assertEqual(rows[-1]["die_tool_item"], "Overall")
		self.assertEqual(rows[0]["die_tool_item"], self.fg_item)
		self.assertEqual(float(rows[0]["current_stroke_count"]), 0.0)
		self.assertEqual(float(rows[0]["stroke_capacity"]), 1000.0)
		self.assertEqual(float(rows[0]["utilization_pct"]), 0.0)
		self.assertEqual(int(rows[0]["maintenance_due"]), 0)
		self.assertEqual(str(rows[0]["last_maintenance_date"]), "2026-06-04 12:00:00")
		self.assertEqual(int(rows[0]["maintenance_count"]), 1)

	def test_die_tool_stroke_report_preserves_raw_health_metrics(self) -> None:
		from production_entry_app.production_entry_app.report.die_tool_stroke_and_maintenance_report.die_tool_stroke_and_maintenance_report import (
			execute,
		)

		item_code = _get_or_create_item("_Test FG Item For Reports Die Tool Raw")
		frappe.get_doc(
			{
				"doctype": "Die Tool Counter",
				"die_tool_item": item_code,
				"current_stroke_count": 1,
				"stroke_capacity": 3,
				"warning_threshold_pct": 100 / 3,
			}
		).insert(ignore_permissions=True)

		_, rows = execute({"item_code": item_code})
		self.assertEqual(len(rows), 2)  # counter + Overall Row
		derived_abs_tol = 1e-6
		self.assertAlmostEqual(float(rows[0]["utilization_pct"]), 100 / 3, delta=derived_abs_tol)
		# warning_threshold_pct is read from DB where field precision may round it;
		# the report no longer rewrites this value — it stays at the stored value.
		db_threshold = float(
			frappe.db.get_value("Die Tool Counter", {"die_tool_item": item_code}, "warning_threshold_pct")
			or 0
		)
		self.assertAlmostEqual(float(rows[0]["warning_threshold_pct"]), db_threshold, delta=derived_abs_tol)
		self.assertEqual(int(rows[0]["maintenance_due"]), 1)

	def test_die_tool_overall_row_leaves_utilization_blank_when_no_tool_has_a_limit(self) -> None:
		from production_entry_app.production_entry_app.report.die_tool_stroke_and_maintenance_report.die_tool_stroke_and_maintenance_report import (
			_get_overall_row,
		)

		overall = _get_overall_row(
			[{"die_tool_item": "A", "current_stroke_count": 40, "stroke_capacity": 0, "maintenance_count": 0}]
		)

		self.assertEqual(overall["current_stroke_count"], 40)
		self.assertIsNone(overall["utilization_pct"])

	def test_die_tool_overall_row_uses_capacity_weighted_utilization(self) -> None:
		from production_entry_app.production_entry_app.report.die_tool_stroke_and_maintenance_report.die_tool_stroke_and_maintenance_report import (
			_get_overall_row,
		)

		rows = [
			{
				"die_tool_item": "A",
				"current_stroke_count": 500,
				"stroke_capacity": 1000,
				"maintenance_due": 0,
				"last_maintenance_date": "2026-06-04 12:00:00",
				"maintenance_count": 2,
				"last_reset_on": "2026-05-01 08:00:00",
			},
			{
				"die_tool_item": "B",
				"current_stroke_count": 950,
				"stroke_capacity": 1000,
				"maintenance_due": 1,
				"last_maintenance_date": "2026-06-10 09:00:00",
				"maintenance_count": 1,
				"last_reset_on": "2026-04-01 08:00:00",
			},
			{
				# Capacity 0 means "no limit set": counts toward strokes, not toward utilization.
				"die_tool_item": "C",
				"current_stroke_count": 40,
				"stroke_capacity": 0,
				"maintenance_due": 0,
				"last_maintenance_date": None,
				"maintenance_count": 0,
				"last_reset_on": None,
			},
		]

		overall = _get_overall_row(rows)

		self.assertEqual(overall["die_tool_item"], "Overall")
		self.assertEqual(overall["bold"], 1)
		self.assertEqual(overall["current_stroke_count"], 1490)
		self.assertEqual(overall["stroke_capacity"], 2000)
		# (500 + 950) / 2000, excluding the unlimited tool; not the mean of 50% and 95%.
		self.assertAlmostEqual(overall["utilization_pct"], 72.5, places=6)
		self.assertEqual(overall["maintenance_due"], 1)
		self.assertEqual(overall["maintenance_count"], 3)
		self.assertEqual(overall["last_maintenance_date"], "2026-06-10 09:00:00")
		self.assertEqual(overall["last_reset_on"], "2026-05-01 08:00:00")
		# Per-tool settings and identities have no overall meaning.
		self.assertIsNone(overall.get("warning_threshold_pct"))
		self.assertIsNone(overall.get("last_reset_by"))

	def test_die_tool_stroke_report_groups_maintenance_history_in_database(self) -> None:
		from production_entry_app.production_entry_app.compat import IS_V15
		from production_entry_app.production_entry_app.report.die_tool_stroke_and_maintenance_report import (
			die_tool_stroke_and_maintenance_report as report,
		)

		with patch.object(
			report,
			"get_report_rows",
			side_effect=[
				[
					frappe._dict(
						die_tool_item="DIE-001",
						current_stroke_count=100,
						stroke_capacity=1000,
						warning_threshold_pct=90,
					)
				],
				[
					frappe._dict(
						die_tool_item="DIE-001",
						maintenance_count=3,
						last_maintenance_date="2026-08-16 12:00:00",
					)
				],
			],
		) as get_rows:
			rows = report._get_rows({})

		self.assertEqual(rows[0]["maintenance_count"], 3)
		self.assertEqual(rows[0]["last_maintenance_date"], "2026-08-16 12:00:00")
		self.assertEqual(
			get_rows.call_args_list[1].kwargs,
			{
				"filters": {"docstatus": 1},
				"fields": (
					[
						"die_tool_item",
						"count(name) as maintenance_count",
						"max(maintenance_date) as last_maintenance_date",
					]
					if IS_V15
					else [
						"die_tool_item",
						{"COUNT": "name", "as": "maintenance_count"},
						{"MAX": "maintenance_date", "as": "last_maintenance_date"},
					]
				),
				"group_by": "die_tool_item",
				"order_by": None,
				"limit_page_length": 0,
			},
		)

	def test_reports_return_empty_when_no_matching_entries(self) -> None:
		from production_entry_app.production_entry_app.report.operator_efficiency_report.operator_efficiency_report import (
			execute as operator_execute,
		)
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute as oee_execute,
		)
		from production_entry_app.production_entry_app.report.workstation_efficiency_report.workstation_efficiency_report import (
			execute as workstation_execute,
		)

		_, oee_rows, *_ = oee_execute({"from_date": "2026-07-01", "to_date": "2026-07-01"})
		_, operator_rows = operator_execute({"from_date": "2026-07-01", "to_date": "2026-07-01"})
		_, workstation_rows, *_ = workstation_execute({"from_date": "2026-07-01", "to_date": "2026-07-01"})
		self.assertEqual(oee_rows, [])
		self.assertEqual(operator_rows, [])
		self.assertEqual(workstation_rows, [])

	def test_dated_reports_reject_undated_runs(self) -> None:
		report_root = Path(__file__).parent
		undated = {
			"pending_rework",
			"die_tool_stroke_and_maintenance_report",
			"monthly_production_oee_report",
		}
		for report_dir in sorted(p for p in report_root.iterdir() if (p / "__init__.py").is_file()):
			if report_dir.name in undated:
				continue
			module = importlib.import_module(
				f"production_entry_app.production_entry_app.report.{report_dir.name}.{report_dir.name}"
			)
			with self.subTest(report=report_dir.name):
				with self.assertRaises(frappe.MandatoryError):
					module.execute({})
				with self.assertRaises(frappe.MandatoryError):
					module.execute({"from_date": "2026-01-01"})

	def test_reports_support_fg_item_filter_for_operator_and_workstation(self) -> None:
		from production_entry_app.production_entry_app.report.operator_efficiency_report.operator_efficiency_report import (
			execute as operator_execute,
		)
		from production_entry_app.production_entry_app.report.workstation_efficiency_report.workstation_efficiency_report import (
			execute as workstation_execute,
		)

		other_fg_item = _get_or_create_item("_Test FG Item For Reports Filter")
		shift = self._create_shift_for_label("2026-06-05", "1")
		self._create_mock_submitted_entry(
			posting_date="2026-06-05",
			planned_start="2026-06-05 08:00:00",
			planned_end="2026-06-05 09:00:00",
			actual_start="2026-06-05 08:00:00",
			actual_end="2026-06-05 09:00:00",
			fg_qty=100,
			rejection_qty=0,
			fg_item=self.fg_item,
			shift_name=shift.name,
			complete_shift=False,
		)
		self._create_mock_submitted_entry(
			posting_date="2026-06-05",
			planned_start="2026-06-05 10:00:00",
			planned_end="2026-06-05 11:00:00",
			actual_start="2026-06-05 10:00:00",
			actual_end="2026-06-05 11:00:00",
			fg_qty=100,
			rejection_qty=0,
			fg_item=other_fg_item,
			shift_name=shift.name,
		)

		filters = {"from_date": "2026-06-05", "to_date": "2026-06-05", "fg_item": self.fg_item}
		_, operator_rows = operator_execute(filters)
		_, workstation_rows, *_ = workstation_execute(filters)
		self.assertEqual(len(operator_rows), 2)  # group + Overall Row
		self.assertEqual(float(operator_rows[0]["total_units"]), 100.0)
		self.assertEqual(len(workstation_rows), 2)  # group + Overall Row
		self.assertEqual(float(workstation_rows[0]["total_units"]), 100.0)

	def test_operator_and_workstation_reports_group_unassigned(self) -> None:
		from production_entry_app.production_entry_app.report.operator_efficiency_report.operator_efficiency_report import (
			execute as operator_execute,
		)
		from production_entry_app.production_entry_app.report.workstation_efficiency_report.workstation_efficiency_report import (
			execute as workstation_execute,
		)

		shift = self._create_shift_for_label("2026-06-06", "1")
		self._create_mock_submitted_entry(
			posting_date="2026-06-06",
			planned_start="2026-06-06 08:00:00",
			planned_end="2026-06-06 09:00:00",
			actual_start="2026-06-06 08:00:00",
			actual_end="2026-06-06 09:00:00",
			fg_qty=100,
			rejection_qty=0,
			operator="",
			workstation="",
			shift_name=shift.name,
		)

		filters = {"from_date": "2026-06-06", "to_date": "2026-06-06"}
		_, operator_rows = operator_execute(filters)
		_, workstation_rows, *_ = workstation_execute(filters)
		self.assertEqual(len(operator_rows), 2)  # group + Overall Row
		self.assertEqual(operator_rows[0]["operator"], "Unassigned")
		self.assertEqual(len(workstation_rows), 2)  # group + Overall Row
		self.assertEqual(workstation_rows[0]["workstation"], "Unassigned")

	def test_rejection_pareto_report_aggregates_and_sorts_reasons(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_pareto_report.rejection_pareto_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-10", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-10",
			planned_start="2026-06-10 08:00:00",
			planned_end="2026-06-10 09:00:00",
			actual_start="2026-06-10 08:00:00",
			actual_end="2026-06-10 09:00:00",
			fg_qty=120,
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 4},
				{"rejection_reason": "Burr", "qty": 1},
			],
		)
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-10",
			planned_start="2026-06-10 10:00:00",
			planned_end="2026-06-10 11:00:00",
			actual_start="2026-06-10 10:00:00",
			actual_end="2026-06-10 11:00:00",
			fg_qty=100,
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 2},
				{"rejection_reason": "Blank Cut", "qty": 3},
			],
		)

		_, rows, _, chart = execute({"from_date": "2026-06-10", "to_date": "2026-06-10"})
		self.assertEqual([row["rejection_reason"] for row in rows], ["Crack", "Blank Cut", "Burr"])
		self.assertEqual(float(rows[0]["rejection_qty"]), 6.0)
		self.assertEqual(float(rows[1]["rejection_qty"]), 3.0)
		self.assertEqual(float(rows[2]["rejection_qty"]), 1.0)
		self.assertEqual(float(rows[0]["rejection_pct"]), 60.0)
		self.assertEqual(float(rows[0]["cumulative_pct"]), 60.0)
		self.assertEqual(float(rows[1]["cumulative_pct"]), 90.0)
		self.assertEqual(float(rows[2]["cumulative_pct"]), 100.0)
		self.assertEqual(int(rows[0]["entries"]), 2)
		self.assertEqual(int(rows[0]["shifts"]), 1)
		self.assertEqual(chart.get("type"), "axis-mixed")
		self.assertEqual(chart.get("data", {}).get("labels"), ["Crack", "Blank Cut", "Burr"])
		# Share %, not quantity: the chart has one y-axis, shared with the cumulative % line.
		self.assertEqual(chart["data"]["datasets"][0]["values"], [60.0, 30.0, 10.0])
		self.assertEqual(chart["data"]["datasets"][1]["values"], [60.0, 90.0, 100.0])

	def test_rejection_pareto_report_filters_workstation(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_pareto_report.rejection_pareto_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-11", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-11",
			planned_start="2026-06-11 08:00:00",
			planned_end="2026-06-11 09:00:00",
			actual_start="2026-06-11 08:00:00",
			actual_end="2026-06-11 09:00:00",
			fg_qty=80,
			workstation="Report Workstation",
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Crack", "qty": 5}],
		)
		other_workstation = "Report Workstation 2"
		if not frappe.db.exists("Workstation", other_workstation):
			frappe.get_doc(
				{
					"doctype": "Workstation",
					"workstation_name": other_workstation,
					"production_capacity": 1,
					"hour_rate": 100,
					"custom_pea_standard_spm": 2,
				}
			).insert(ignore_permissions=True)
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-11",
			planned_start="2026-06-11 10:00:00",
			planned_end="2026-06-11 11:00:00",
			actual_start="2026-06-11 10:00:00",
			actual_end="2026-06-11 11:00:00",
			fg_qty=80,
			workstation=other_workstation,
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Burr", "qty": 4}],
		)

		_, rows, _, _chart = execute(
			{
				"from_date": "2026-06-11",
				"to_date": "2026-06-11",
				"custom_pea_workstation": "Report Workstation",
			}
		)
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0]["rejection_reason"], "Crack")
		self.assertEqual(float(rows[0]["rejection_qty"]), 5.0)

	def test_rejection_pareto_report_merges_duplicate_reason_rows_per_entry(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_pareto_report.rejection_pareto_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-11", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-11",
			planned_start="2026-06-11 12:00:00",
			planned_end="2026-06-11 13:00:00",
			actual_start="2026-06-11 12:00:00",
			actual_end="2026-06-11 13:00:00",
			fg_qty=90,
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 2},
				{"rejection_reason": "Crack", "qty": 3},
				{"rejection_reason": "Burr", "qty": 1},
			],
		)

		_, rows, _, _chart = execute({"from_date": "2026-06-11", "to_date": "2026-06-11"})
		self.assertEqual([row["rejection_reason"] for row in rows], ["Crack", "Burr"])
		self.assertEqual(float(rows[0]["rejection_qty"]), 5.0)
		self.assertEqual(int(rows[0]["entries"]), 1)

	def test_rejection_pareto_report_preserves_raw_cumulative_pct_until_final_clamp(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_pareto_report.rejection_pareto_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-12", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-12",
			planned_start="2026-06-12 14:00:00",
			planned_end="2026-06-12 15:00:00",
			actual_start="2026-06-12 14:00:00",
			actual_end="2026-06-12 15:00:00",
			fg_qty=30,
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 1},
				{"rejection_reason": "Blank Cut", "qty": 1},
				{"rejection_reason": "Burr", "qty": 1},
			],
		)

		_, rows, _, chart = execute({"from_date": "2026-06-12", "to_date": "2026-06-12"})
		expected_pct = 100 / 3
		derived_abs_tol = 1e-6
		self.assertEqual([row["rejection_reason"] for row in rows], ["Blank Cut", "Burr", "Crack"])
		self.assertAlmostEqual(float(rows[0]["rejection_pct"]), expected_pct, delta=derived_abs_tol)
		self.assertAlmostEqual(float(rows[0]["cumulative_pct"]), expected_pct, delta=derived_abs_tol)
		self.assertAlmostEqual(float(rows[1]["cumulative_pct"]), expected_pct * 2, delta=derived_abs_tol)
		self.assertEqual(float(rows[2]["cumulative_pct"]), 100.0)
		self.assertEqual(chart.get("type"), "axis-mixed")
		self.assertAlmostEqual(
			float(chart["data"]["datasets"][1]["values"][0]), expected_pct, delta=derived_abs_tol
		)
		self.assertAlmostEqual(
			float(chart["data"]["datasets"][1]["values"][1]), expected_pct * 2, delta=derived_abs_tol
		)
		self.assertEqual(float(chart["data"]["datasets"][1]["values"][2]), 100.0)

	def test_rejection_reports_exclude_rework_rows(self) -> None:
		from production_entry_app.production_entry_app.report.item_bom_rejection_hotspots.item_bom_rejection_hotspots import (
			execute as rejection_hotspots_execute,
		)
		from production_entry_app.production_entry_app.report.operator_rejection_performance.operator_rejection_performance import (
			execute as operator_rejection_execute,
		)
		from production_entry_app.production_entry_app.report.rejection_pareto_report.rejection_pareto_report import (
			execute as rejection_pareto_execute,
		)
		from production_entry_app.production_entry_app.report.rejection_ppm_report.rejection_ppm_report import (
			execute as rejection_ppm_execute,
		)
		from production_entry_app.production_entry_app.report.rejection_trend_report.rejection_trend_report import (
			execute as rejection_trend_execute,
		)
		from production_entry_app.production_entry_app.report.workstation_rejection_reason_matrix.workstation_rejection_reason_matrix import (
			execute as rejection_matrix_execute,
		)

		shift = self._create_shift_for_label("2026-07-10", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-07-10",
			planned_start="2026-07-10 08:00:00",
			planned_end="2026-07-10 09:00:00",
			actual_start="2026-07-10 08:00:00",
			actual_end="2026-07-10 09:00:00",
			fg_qty=100,
			operator="Report Operator",
			workstation="Report Workstation",
			fg_item=self.fg_item,
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 4, "is_rework": 0},
				{"rejection_reason": "Burr", "qty": 6, "is_rework": 1},
			],
		)

		_, pareto_rows, _, _ = rejection_pareto_execute({"from_date": "2026-07-10", "to_date": "2026-07-10"})
		_, trend_rows, _, _ = rejection_trend_execute({"from_date": "2026-07-10", "to_date": "2026-07-10"})
		_, ppm_rows, _, _ = rejection_ppm_execute({"from_date": "2026-07-10", "to_date": "2026-07-10"})
		_, operator_rows = operator_rejection_execute({"from_date": "2026-07-10", "to_date": "2026-07-10"})
		_, hotspot_rows, *_ = rejection_hotspots_execute({"from_date": "2026-07-10", "to_date": "2026-07-10"})
		_, matrix_rows, *_ = rejection_matrix_execute({"from_date": "2026-07-10", "to_date": "2026-07-10"})

		self.assertEqual(len(pareto_rows), 1)
		self.assertEqual(pareto_rows[0]["rejection_reason"], "Crack")
		self.assertEqual(float(pareto_rows[0]["rejection_qty"]), 4.0)
		self.assertEqual(float(trend_rows[0]["rejection_qty"]), 4.0)
		self.assertEqual(float(trend_rows[0]["ok_qty"]), 96.0)
		self.assertEqual(float(ppm_rows[0]["rejection_qty"]), 4.0)
		self.assertEqual(float(ppm_rows[0]["ppm"]), 40_000.0)
		self.assertEqual(float(operator_rows[0]["rejection_qty"]), 4.0)
		self.assertIn("Crack (4", operator_rows[0]["top_3_reasons"])
		self.assertNotIn("Burr", operator_rows[0]["top_3_reasons"])
		self.assertEqual(float(hotspot_rows[0]["rejection_qty"]), 4.0)
		self.assertIn("Crack (4", hotspot_rows[0]["dominant_reason"])
		self.assertEqual(float(matrix_rows[0]["total_rejection_qty"]), 4.0)
		self.assertEqual(float(matrix_rows[0]["reason_1"]), 4.0)

	def test_rejection_trend_report_daily_aggregation(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_trend_report.rejection_trend_report import (
			execute,
		)

		shift_day_1 = self._create_shift_for_label("2026-06-12", "1")
		shift_day_2 = self._create_shift_for_label("2026-06-13", "1")
		self._create_mock_submitted_entry(
			posting_date="2026-06-12",
			planned_start="2026-06-12 08:00:00",
			planned_end="2026-06-12 09:00:00",
			actual_start="2026-06-12 08:00:00",
			actual_end="2026-06-12 09:00:00",
			fg_qty=100,
			rejection_qty=10,
			shift_name=shift_day_1.name,
		)
		self._create_mock_submitted_entry(
			posting_date="2026-06-13",
			planned_start="2026-06-13 08:00:00",
			planned_end="2026-06-13 09:00:00",
			actual_start="2026-06-13 08:00:00",
			actual_end="2026-06-13 09:00:00",
			fg_qty=80,
			rejection_qty=8,
			shift_name=shift_day_2.name,
		)

		_, rows, _, chart = execute(
			{"from_date": "2026-06-12", "to_date": "2026-06-13", "time_grain": "Daily"}
		)
		self.assertEqual(len(rows), 3)  # two periods + Overall Row
		self.assertEqual(rows[0]["period"], "2026-06-12")
		self.assertEqual(float(rows[0]["total_qty"]), 100.0)
		self.assertEqual(float(rows[0]["rejection_qty"]), 10.0)
		self.assertEqual(float(rows[0]["ok_qty"]), 90.0)
		self.assertEqual(float(rows[0]["rejection_rate_pct"]), 10.0)
		self.assertEqual(rows[1]["period"], "2026-06-13")
		self.assertEqual(float(rows[1]["rejection_rate_pct"]), 10.0)
		self.assertEqual(chart.get("type"), "bar")
		self.assertEqual(chart.get("data", {}).get("labels"), ["2026-06-12", "2026-06-13"])

	def test_rejection_trend_report_ends_with_overall_row_recomputed_from_totals(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_trend_report.rejection_trend_report import (
			execute,
		)

		for day, fg_qty, rejection_qty in (("2026-06-14", 100, 10), ("2026-06-15", 300, 0)):
			shift = self._create_shift_for_label(day, "1")
			self._create_mock_submitted_entry(
				posting_date=day,
				planned_start=f"{day} 08:00:00",
				planned_end=f"{day} 09:00:00",
				actual_start=f"{day} 08:00:00",
				actual_end=f"{day} 09:00:00",
				fg_qty=fg_qty,
				rejection_qty=rejection_qty,
				shift_name=shift.name,
			)

		_, rows, _, chart = execute(
			{"from_date": "2026-06-14", "to_date": "2026-06-15", "time_grain": "Daily"}
		)

		self.assertEqual(len(rows), 3)
		overall = rows[-1]
		self.assertEqual(overall["period"], "Overall")
		self.assertEqual(overall["bold"], 1)
		self.assertEqual(overall["entries"], 2)
		self.assertEqual(float(overall["total_qty"]), 400.0)
		self.assertEqual(float(overall["rejection_qty"]), 10.0)
		self.assertEqual(float(overall["ok_qty"]), 390.0)
		# 10 / 400, not the mean of the period rates (10% and 0%).
		self.assertEqual(float(overall["rejection_rate_pct"]), 2.5)
		self.assertEqual(chart["data"]["labels"], ["2026-06-14", "2026-06-15"])

	def test_rejection_trend_report_chart_plots_unrounded_ppm(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_trend_report.rejection_trend_report import (
			execute,
		)

		shift_day_1 = self._create_shift_for_label("2026-06-14", "1")
		shift_day_2 = self._create_shift_for_label("2026-06-15", "1")
		self._create_mock_submitted_entry(
			posting_date="2026-06-14",
			planned_start="2026-06-14 08:00:00",
			planned_end="2026-06-14 09:00:00",
			actual_start="2026-06-14 08:00:00",
			actual_end="2026-06-14 09:00:00",
			fg_qty=3,
			rejection_qty=1,
			shift_name=shift_day_1.name,
		)
		self._create_mock_submitted_entry(
			posting_date="2026-06-15",
			planned_start="2026-06-15 08:00:00",
			planned_end="2026-06-15 09:00:00",
			actual_start="2026-06-15 08:00:00",
			actual_end="2026-06-15 09:00:00",
			fg_qty=6,
			rejection_qty=2,
			shift_name=shift_day_2.name,
		)

		_, rows, _, chart = execute(
			{"from_date": "2026-06-14", "to_date": "2026-06-15", "time_grain": "Daily"}
		)
		expected_rate = 100 / 3
		derived_abs_tol = 1e-6
		self.assertEqual(len(rows), 3)  # periods + Overall Row
		self.assertAlmostEqual(float(rows[0]["rejection_rate_pct"]), expected_rate, delta=derived_abs_tol)
		self.assertAlmostEqual(float(rows[1]["rejection_rate_pct"]), expected_rate, delta=derived_abs_tol)
		self.assertEqual(chart.get("type"), "bar")
		self.assertEqual(len(chart["data"]["datasets"]), 1)
		self.assertAlmostEqual(
			float(chart["data"]["datasets"][0]["values"][0]), expected_rate * 10_000, delta=derived_abs_tol
		)
		self.assertAlmostEqual(
			float(chart["data"]["datasets"][0]["values"][1]), expected_rate * 10_000, delta=derived_abs_tol
		)

	def test_rework_charts_keep_quantities_off_the_shared_axis(self) -> None:
		from production_entry_app.production_entry_app.report.rework_pareto_report import rework_pareto_report
		from production_entry_app.production_entry_app.report.rework_trend_report import rework_trend_report

		pareto_rows = [
			{"rejection_reason": "Crack", "rework_qty": 3000, "rework_pct": 75.0, "cumulative_pct": 75.0},
			{"rejection_reason": "Burr", "rework_qty": 1000, "rework_pct": 25.0, "cumulative_pct": 100.0},
		]
		with patch.object(rework_pareto_report, "get_reason_pareto_rows", return_value=pareto_rows):
			chart = rework_pareto_report.execute({})[3]
		self.assertEqual([d["values"] for d in chart["data"]["datasets"]], [[75.0, 25.0], [75.0, 100.0]])
		# Frappe rounds hover values only when the chart names their fieldtype.
		self.assertEqual(chart["fieldtype"], "Percent")

		trend_rows = [
			{
				"period": "2026-06",
				"entries": 1,
				"total_qty": 4000.0,
				"rework_qty": 1000.0,
				"non_rework_rejection_qty": 0.0,
				"rework_rate_pct": 25.0,
			}
		]
		with patch.object(rework_trend_report, "get_quality_trend_rows", return_value=trend_rows):
			chart = rework_trend_report.execute({})[3]
		# A one-period line chart draws nothing, so the rate is plotted as bars.
		self.assertEqual(chart["type"], "bar")
		self.assertEqual([d["values"] for d in chart["data"]["datasets"]], [[250_000.0]])
		self.assertEqual(chart["title"], "Rework PPM")
		self.assertEqual(chart["fieldtype"], "Float")

	def test_ppm_bar_chart_shortens_dates_only_when_they_would_not_fit(self) -> None:
		from production_entry_app.production_entry_app.report.report_utils import get_ppm_bar_chart

		def labels(periods: list[str]) -> list[str]:
			rows = [{"period": period, "qty": 1, "total_qty": 2} for period in periods]
			return get_ppm_bar_chart(rows, "period", "qty", "PPM")["data"]["labels"]

		days = [f"2026-10-{day:02d}" for day in range(1, 32)]
		self.assertEqual(labels(days[:7]), days[:7])
		self.assertEqual(labels(days[:8]), [f"10-{day:02d}" for day in range(1, 9)])
		self.assertEqual(labels(days[:15]), [f"10-{day:02d}" for day in range(1, 16)])
		self.assertEqual(labels(days[:16]), [f"{day:02d}" for day in range(1, 17)])
		self.assertEqual(labels(days), [f"{day:02d}" for day in range(1, 32)])

		# A week is labelled with its start date.
		weeks = [f"{day} to 2026-12-31" for day in days[:8]]
		self.assertEqual(labels(weeks[:1]), ["2026-10-01"])
		self.assertEqual(labels(weeks), [f"10-{day:02d}" for day in range(1, 9)])

		months = [f"{year}-{month:02d}" for year in (2025, 2026) for month in range(1, 13)]
		self.assertEqual(labels(months[:7]), months[:7])
		self.assertEqual(labels(months[:13])[-2:], ["25-12", "26-01"])
		self.assertEqual(labels(months)[-2:], ["11", "12"])
		self.assertIsNone(get_ppm_bar_chart([], "period", "qty", "PPM"))

	def test_rejection_trend_report_weekly_aggregation(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_trend_report.rejection_trend_report import (
			execute,
		)

		shift_day_1 = self._create_shift_for_label("2026-06-15", "1")
		shift_day_2 = self._create_shift_for_label("2026-06-16", "1")
		shift_day_3 = self._create_shift_for_label("2026-06-22", "1")
		self._create_mock_submitted_entry(
			posting_date="2026-06-15",
			planned_start="2026-06-15 08:00:00",
			planned_end="2026-06-15 09:00:00",
			actual_start="2026-06-15 08:00:00",
			actual_end="2026-06-15 09:00:00",
			fg_qty=100,
			rejection_qty=5,
			shift_name=shift_day_1.name,
		)
		self._create_mock_submitted_entry(
			posting_date="2026-06-16",
			planned_start="2026-06-16 08:00:00",
			planned_end="2026-06-16 09:00:00",
			actual_start="2026-06-16 08:00:00",
			actual_end="2026-06-16 09:00:00",
			fg_qty=60,
			rejection_qty=3,
			shift_name=shift_day_2.name,
		)
		self._create_mock_submitted_entry(
			posting_date="2026-06-22",
			planned_start="2026-06-22 08:00:00",
			planned_end="2026-06-22 09:00:00",
			actual_start="2026-06-22 08:00:00",
			actual_end="2026-06-22 09:00:00",
			fg_qty=90,
			rejection_qty=9,
			shift_name=shift_day_3.name,
		)

		_, rows, _, _chart = execute(
			{"from_date": "2026-06-15", "to_date": "2026-06-22", "time_grain": "Weekly"}
		)
		self.assertEqual(len(rows), 3)  # periods + Overall Row
		self.assertEqual(rows[0]["period"], "2026-06-15 to 2026-06-21")
		self.assertEqual(float(rows[0]["total_qty"]), 160.0)
		self.assertEqual(float(rows[0]["rejection_qty"]), 8.0)
		self.assertEqual(float(rows[1]["total_qty"]), 90.0)
		self.assertEqual(float(rows[1]["rejection_rate_pct"]), 10.0)

	def test_rejection_trend_report_monthly_aggregation(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_trend_report.rejection_trend_report import (
			execute,
		)

		shift_june = self._create_shift_for_label("2026-06-29", "1")
		shift_july = self._create_shift_for_label("2026-07-02", "1")
		fg_item = _get_or_create_item(f"_Test FG Item For Rejection Trend {frappe.generate_hash(length=8)}")
		self._create_mock_submitted_entry(
			posting_date="2026-06-29",
			planned_start="2026-06-29 08:00:00",
			planned_end="2026-06-29 09:00:00",
			actual_start="2026-06-29 08:00:00",
			actual_end="2026-06-29 09:00:00",
			fg_qty=100,
			rejection_qty=10,
			shift_name=shift_june.name,
			fg_item=fg_item,
		)
		self._create_mock_submitted_entry(
			posting_date="2026-07-02",
			planned_start="2026-07-02 08:00:00",
			planned_end="2026-07-02 09:00:00",
			actual_start="2026-07-02 08:00:00",
			actual_end="2026-07-02 09:00:00",
			fg_qty=80,
			rejection_qty=8,
			shift_name=shift_july.name,
			fg_item=fg_item,
		)

		_, rows, _, _chart = execute(
			{
				"from_date": "2026-06-01",
				"to_date": "2026-07-31",
				"time_grain": "Monthly",
				"fg_item": fg_item,
			}
		)
		self.assertEqual(len(rows), 3)  # periods + Overall Row
		self.assertEqual(rows[0]["period"], "2026-06")
		self.assertEqual(float(rows[0]["rejection_rate_pct"]), 10.0)
		self.assertEqual(rows[1]["period"], "2026-07")
		self.assertEqual(float(rows[1]["rejection_rate_pct"]), 10.0)

	def test_workstation_rejection_reason_matrix_aggregates_top_reasons(self) -> None:
		from production_entry_app.production_entry_app.report.workstation_rejection_reason_matrix.workstation_rejection_reason_matrix import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-23", "1")
		workstation_2 = "Report Workstation 3"
		if not frappe.db.exists("Workstation", workstation_2):
			frappe.get_doc(
				{
					"doctype": "Workstation",
					"workstation_name": workstation_2,
					"production_capacity": 1,
					"hour_rate": 100,
					"custom_pea_standard_spm": 2,
				}
			).insert(ignore_permissions=True)

		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-23",
			planned_start="2026-06-23 08:00:00",
			planned_end="2026-06-23 09:00:00",
			actual_start="2026-06-23 08:00:00",
			actual_end="2026-06-23 09:00:00",
			fg_qty=100,
			workstation="Report Workstation",
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 5},
				{"rejection_reason": "Burr", "qty": 2},
			],
		)
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-23",
			planned_start="2026-06-23 10:00:00",
			planned_end="2026-06-23 11:00:00",
			actual_start="2026-06-23 10:00:00",
			actual_end="2026-06-23 11:00:00",
			fg_qty=80,
			workstation=workstation_2,
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Blank Cut", "qty": 4}],
		)

		columns, rows, *_ = execute({"from_date": "2026-06-23", "to_date": "2026-06-23", "top_n_reasons": 2})
		column_labels = [col.get("label") for col in columns]
		self.assertIn("Crack", column_labels)
		self.assertIn("Blank Cut", column_labels)
		self.assertNotIn("Burr", column_labels)
		self.assertEqual(len(rows), 3)  # two workstations + Overall Row
		overall = rows[-1]
		rows = rows[:-1]
		row_by_workstation = {row["workstation"]: row for row in rows}
		self.assertEqual(float(row_by_workstation["Report Workstation"]["reason_1"]), 5.0)
		self.assertEqual(float(row_by_workstation[workstation_2]["reason_2"]), 4.0)
		self.assertEqual(float(row_by_workstation["Report Workstation"]["total_rejection_qty"]), 7.0)
		self.assertEqual(overall["workstation"], "Overall")
		self.assertEqual(overall["bold"], 1)
		self.assertEqual(overall["entries"], 2)
		self.assertEqual(float(overall["reason_1"]), 5.0)
		self.assertEqual(float(overall["reason_2"]), 4.0)
		# Burr is outside the top 2 reasons but still counts toward the total.
		self.assertEqual(float(overall["total_rejection_qty"]), 11.0)

	def test_workstation_rejection_reason_matrix_filters_operator(self) -> None:
		from production_entry_app.production_entry_app.report.workstation_rejection_reason_matrix.workstation_rejection_reason_matrix import (
			execute,
		)

		operator_2 = "Report Operator 2"
		if not frappe.db.exists("Operator", operator_2):
			frappe.get_doc({"doctype": "Operator", "operator_name": operator_2, "is_active": 1}).insert(
				ignore_permissions=True
			)
		shift = self._create_shift_for_label("2026-06-24", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-24",
			planned_start="2026-06-24 08:00:00",
			planned_end="2026-06-24 09:00:00",
			actual_start="2026-06-24 08:00:00",
			actual_end="2026-06-24 09:00:00",
			fg_qty=100,
			operator="Report Operator",
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Crack", "qty": 5}],
		)
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-24",
			planned_start="2026-06-24 10:00:00",
			planned_end="2026-06-24 11:00:00",
			actual_start="2026-06-24 10:00:00",
			actual_end="2026-06-24 11:00:00",
			fg_qty=90,
			operator=operator_2,
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Burr", "qty": 3}],
		)

		_, rows, *_ = execute(
			{
				"from_date": "2026-06-24",
				"to_date": "2026-06-24",
				"custom_pea_operator": "Report Operator",
			}
		)
		self.assertEqual(len(rows), 2)  # workstation + Overall Row
		self.assertEqual(rows[0]["workstation"], "Report Workstation")
		self.assertEqual(float(rows[0]["total_rejection_qty"]), 5.0)

	def test_operator_rejection_performance_metrics_and_top_reasons(self) -> None:
		from production_entry_app.production_entry_app.report.operator_rejection_performance.operator_rejection_performance import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-25", "1")
		operator_2 = "Report Operator 2"
		if not frappe.db.exists("Operator", operator_2):
			frappe.get_doc({"doctype": "Operator", "operator_name": operator_2, "is_active": 1}).insert(
				ignore_permissions=True
			)

		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-25",
			planned_start="2026-06-25 08:00:00",
			planned_end="2026-06-25 09:00:00",
			actual_start="2026-06-25 08:00:00",
			actual_end="2026-06-25 09:00:00",
			fg_qty=100,
			operator="Report Operator",
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 6},
				{"rejection_reason": "Burr", "qty": 2},
			],
		)
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-25",
			planned_start="2026-06-25 10:00:00",
			planned_end="2026-06-25 11:00:00",
			actual_start="2026-06-25 10:00:00",
			actual_end="2026-06-25 11:00:00",
			fg_qty=80,
			operator=operator_2,
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Blank Cut", "qty": 4}],
		)

		_, rows = execute({"from_date": "2026-06-25", "to_date": "2026-06-25"})
		self.assertEqual(len(rows), 3)  # operators + Overall Row
		row_by_operator = {row["operator"]: row for row in rows}
		self.assertEqual(float(row_by_operator["Report Operator"]["total_qty"]), 100.0)
		self.assertEqual(float(row_by_operator["Report Operator"]["rejection_qty"]), 8.0)
		self.assertEqual(float(row_by_operator["Report Operator"]["rejection_rate_pct"]), 8.0)
		self.assertIn("Crack (6", row_by_operator["Report Operator"]["top_3_reasons"])
		self.assertIn("Burr (2", row_by_operator["Report Operator"]["top_3_reasons"])
		self.assertEqual(float(row_by_operator[operator_2]["rejection_rate_pct"]), 5.0)

	def test_operator_rejection_performance_overall_row_recomputes_from_summed_bases(self) -> None:
		from production_entry_app.production_entry_app.report.operator_rejection_performance.operator_rejection_performance import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-26", "1", clear_planned_losses=True)
		operator_2 = "Report Operator 2"
		if not frappe.db.exists("Operator", operator_2):
			frappe.get_doc({"doctype": "Operator", "operator_name": operator_2, "is_active": 1}).insert(
				ignore_permissions=True
			)
		# Strokes equal fg_qty in the mock entry: 100 strokes in 60 min, 80 strokes in 120 min.
		for operator, start, end, fg_qty, breakup in (
			("Report Operator", "08:00:00", "09:00:00", 100, [{"rejection_reason": "Crack", "qty": 6}]),
			(operator_2, "10:00:00", "12:00:00", 80, [{"rejection_reason": "Blank Cut", "qty": 4}]),
		):
			self._create_mock_submitted_entry_with_breakup(
				posting_date="2026-06-26",
				planned_start=f"2026-06-26 {start}",
				planned_end=f"2026-06-26 {end}",
				actual_start=f"2026-06-26 {start}",
				actual_end=f"2026-06-26 {end}",
				fg_qty=fg_qty,
				operator=operator,
				shift_name=shift.name,
				breakup_rows=breakup,
			)

		_, rows = execute({"from_date": "2026-06-26", "to_date": "2026-06-26"})

		self.assertEqual(len(rows), 3)
		row_by_operator = {row["operator"]: row for row in rows}
		self.assertAlmostEqual(float(row_by_operator["Report Operator"]["actual_spm"]), 100 / 60, places=4)
		self.assertAlmostEqual(float(row_by_operator[operator_2]["actual_spm"]), 80 / 120, places=4)
		overall = rows[-1]
		self.assertEqual(overall["operator"], "Overall")
		self.assertEqual(overall["bold"], 1)
		self.assertEqual(overall["entries"], 2)
		self.assertEqual(float(overall["total_qty"]), 180.0)
		self.assertEqual(float(overall["rejection_qty"]), 10.0)
		self.assertAlmostEqual(float(overall["rejection_rate_pct"]), 10 / 180 * 100, places=6)
		# Effective SPM: 180 strokes / 180 production minutes, not the mean of the operator SPMs.
		self.assertAlmostEqual(float(overall["actual_spm"]), 1.0, places=4)
		self.assertEqual(overall["top_3_reasons"], "Crack (6), Blank Cut (4)")

	def test_operator_rejection_performance_preserves_raw_rate_and_string_summary_contract(self) -> None:
		from production_entry_app.production_entry_app.report.operator_rejection_performance.operator_rejection_performance import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-25", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-25",
			planned_start="2026-06-25 12:00:00",
			planned_end="2026-06-25 13:00:00",
			actual_start="2026-06-25 12:00:00",
			actual_end="2026-06-25 13:00:00",
			fg_qty=3,
			operator="Report Operator",
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Crack", "qty": 1}],
		)

		_, rows = execute(
			{
				"from_date": "2026-06-25",
				"to_date": "2026-06-25",
				"custom_pea_operator": "Report Operator",
			}
		)
		self.assertEqual(len(rows), 2)  # operators + Overall Row
		derived_abs_tol = 1e-6
		self.assertAlmostEqual(float(rows[0]["rejection_rate_pct"]), 100 / 3, delta=derived_abs_tol)
		self.assertIsInstance(rows[0]["top_3_reasons"], str)
		self.assertIn("Crack (1", rows[0]["top_3_reasons"])

	def test_operator_rejection_performance_filters_workstation(self) -> None:
		from production_entry_app.production_entry_app.report.operator_rejection_performance.operator_rejection_performance import (
			execute,
		)

		workstation_2 = "Report Workstation 4"
		if not frappe.db.exists("Workstation", workstation_2):
			frappe.get_doc(
				{
					"doctype": "Workstation",
					"workstation_name": workstation_2,
					"production_capacity": 1,
					"hour_rate": 100,
					"custom_pea_standard_spm": 2,
				}
			).insert(ignore_permissions=True)
		shift = self._create_shift_for_label("2026-06-26", "1")

		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-26",
			planned_start="2026-06-26 08:00:00",
			planned_end="2026-06-26 09:00:00",
			actual_start="2026-06-26 08:00:00",
			actual_end="2026-06-26 09:00:00",
			fg_qty=100,
			workstation="Report Workstation",
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Crack", "qty": 3}],
		)
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-26",
			planned_start="2026-06-26 10:00:00",
			planned_end="2026-06-26 11:00:00",
			actual_start="2026-06-26 10:00:00",
			actual_end="2026-06-26 11:00:00",
			fg_qty=100,
			workstation=workstation_2,
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Burr", "qty": 6}],
		)

		_, rows = execute(
			{
				"from_date": "2026-06-26",
				"to_date": "2026-06-26",
				"custom_pea_workstation": workstation_2,
			}
		)
		self.assertEqual(len(rows), 2)  # operators + Overall Row
		self.assertEqual(float(rows[0]["rejection_qty"]), 6.0)

	def test_item_bom_rejection_hotspots_aggregates_and_sorts(self) -> None:
		from production_entry_app.production_entry_app.report.item_bom_rejection_hotspots.item_bom_rejection_hotspots import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-27", "1")
		item_2 = _get_or_create_item("_Test FG Item For Reports 2")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-27",
			planned_start="2026-06-27 08:00:00",
			planned_end="2026-06-27 09:00:00",
			actual_start="2026-06-27 08:00:00",
			actual_end="2026-06-27 09:00:00",
			fg_qty=100,
			fg_item=self.fg_item,
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 6},
				{"rejection_reason": "Burr", "qty": 2},
			],
		)
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-27",
			planned_start="2026-06-27 10:00:00",
			planned_end="2026-06-27 11:00:00",
			actual_start="2026-06-27 10:00:00",
			actual_end="2026-06-27 11:00:00",
			fg_qty=80,
			fg_item=item_2,
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Blank Cut", "qty": 4}],
		)

		_, rows, *_ = execute({"from_date": "2026-06-27", "to_date": "2026-06-27"})
		self.assertEqual(len(rows), 3)  # two items + Overall Row
		self.assertEqual(rows[0]["item_code"], self.fg_item)
		self.assertEqual(float(rows[0]["total_qty"]), 100.0)
		self.assertEqual(float(rows[0]["rejection_qty"]), 8.0)
		self.assertEqual(float(rows[0]["rejection_rate_pct"]), 8.0)
		self.assertIn("Crack (6", rows[0]["dominant_reason"])
		self.assertEqual(float(rows[1]["rejection_qty"]), 4.0)
		overall = rows[-1]
		self.assertEqual(overall["item_code"], "Overall")
		self.assertEqual(overall["bold"], 1)
		self.assertEqual(overall["bom_no"], "")  # every column key exists on the Overall Row
		self.assertEqual(overall["entries"], 2)
		self.assertEqual(float(overall["total_qty"]), 180.0)
		self.assertEqual(float(overall["rejection_qty"]), 12.0)
		self.assertAlmostEqual(float(overall["rejection_rate_pct"]), 12 / 180 * 100, places=6)
		self.assertEqual(overall["dominant_reason"], "Crack (6)")

	def test_merge_aggregates_unions_sets_so_shared_entries_count_once(self) -> None:
		from production_entry_app.production_entry_app.report.report_utils import merge_aggregates

		merged = merge_aggregates(
			[
				{"entries": {"SE-1", "SE-2"}, "total_qty": 10, "reason_totals": {"Crack": 1}},
				{"entries": {"SE-2", "SE-3"}, "total_qty": 5, "reason_totals": {"Crack": 2, "Burr": 1}},
			]
		)

		self.assertEqual(merged["entries"], {"SE-1", "SE-2", "SE-3"})
		self.assertEqual(merged["total_qty"], 15)
		self.assertEqual(merged["reason_totals"], {"Crack": 3, "Burr": 1})

	def test_item_bom_hotspots_return_no_rows_when_bom_filter_removes_every_fact(self) -> None:
		from production_entry_app.production_entry_app.report import report_utils

		with (
			patch.object(report_utils, "iter_stock_entries_in_chunks", return_value=[[{"name": "SE-1"}]]),
			patch.object(
				report_utils,
				"get_item_bom_quality_facts",
				return_value=[{"parent": "SE-1", "item_code": "A", "bom_no": "BOM-OTHER", "total_qty": 10}],
			),
		):
			rows = report_utils.get_item_bom_quality_hotspot_rows(
				{"bom_no": "BOM-WANTED", "from_date": "2026-06-01", "to_date": "2026-06-30"},
				is_rework=False,
				quantity_field="rejection_qty",
				rate_field="rejection_rate_pct",
				timeout_guard=lambda: None,
			)

		# Nothing survives the filter: no rows, and so no Overall Row either.
		self.assertEqual(rows, [])

	def test_item_bom_rejection_hotspots_filters_fg_item(self) -> None:
		from production_entry_app.production_entry_app.report.item_bom_rejection_hotspots.item_bom_rejection_hotspots import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-28", "1")
		item_2 = _get_or_create_item("_Test FG Item For Reports 3")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-28",
			planned_start="2026-06-28 08:00:00",
			planned_end="2026-06-28 09:00:00",
			actual_start="2026-06-28 08:00:00",
			actual_end="2026-06-28 09:00:00",
			fg_qty=100,
			fg_item=self.fg_item,
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Crack", "qty": 5}],
		)
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-06-28",
			planned_start="2026-06-28 10:00:00",
			planned_end="2026-06-28 11:00:00",
			actual_start="2026-06-28 10:00:00",
			actual_end="2026-06-28 11:00:00",
			fg_qty=100,
			fg_item=item_2,
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Burr", "qty": 9}],
		)

		_, rows, *_ = execute({"from_date": "2026-06-28", "to_date": "2026-06-28", "fg_item": self.fg_item})
		self.assertEqual(len(rows), 2)  # item/BOM rows + Overall Row
		self.assertEqual(rows[0]["item_code"], self.fg_item)
		self.assertEqual(float(rows[0]["rejection_qty"]), 5.0)

	# ── Rejection PPM Report ──────────────────────────────────────────

	def test_rejection_ppm_report_columns(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_ppm_report.rejection_ppm_report import (
			execute,
		)

		columns, _, _, _ = execute({"from_date": "2090-04-01", "to_date": "2090-04-30"})
		fieldnames = [c["fieldname"] for c in columns]
		self.assertEqual(fieldnames, ["date", "entries", "total_qty", "rejection_qty", "ppm"])

	def test_rejection_ppm_report_data(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_ppm_report.rejection_ppm_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-30", "1")
		fg_item = _get_or_create_item(f"_Test FG Item For Rejection PPM {frappe.generate_hash(length=8)}")
		self._create_mock_submitted_entry(
			posting_date="2026-06-30",
			planned_start="2026-06-30 08:00:00",
			planned_end="2026-06-30 09:00:00",
			actual_start="2026-06-30 08:00:00",
			actual_end="2026-06-30 09:00:00",
			fg_qty=100,
			rejection_qty=10,
			shift_name=shift.name,
			fg_item=fg_item,
		)

		_, rows, _, _ = execute({"from_date": "2026-06-30", "to_date": "2026-06-30", "fg_item": fg_item})
		self.assertEqual(len(rows), 2)  # production date + Overall Row
		self.assertEqual(rows[0]["date"], "2026-06-30")
		self.assertEqual(float(rows[0]["total_qty"]), 100.0)
		self.assertEqual(float(rows[0]["rejection_qty"]), 10.0)
		# PPM = (10 / 100) * 1_000_000 = 100_000
		self.assertEqual(float(rows[0]["ppm"]), 100_000.0)

	def test_rejection_ppm_report_prefers_parent_rejection_field_when_present(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_ppm_report.rejection_ppm_report import (
			_get_rows,
		)

		entry_rows = [
			[
				{
					"name": "MAT-STE-TEST-0001",
					"posting_date": "2026-06-30",
					"production_date": "2026-06-30",
					"fg_completed_qty": 100,
					"custom_pea_rejection_qty": 9,
				}
			]
		]
		with (
			patch(
				"production_entry_app.production_entry_app.report.report_utils.iter_stock_entries_in_chunks",
				return_value=entry_rows,
			),
			patch(
				"production_entry_app.production_entry_app.report.report_utils.get_parent_quantity_metrics",
				return_value={"MAT-STE-TEST-0001": {"rejection_qty": 2}},
			),
		):
			rows = _get_rows({"from_date": "2026-06-30", "to_date": "2026-06-30"})

		self.assertEqual(len(rows), 1)
		self.assertEqual(float(rows[0]["rejection_qty"]), 9.0)
		self.assertEqual(float(rows[0]["ppm"]), 90_000.0)

	def test_rejection_ppm_report_keeps_parent_zero_rejection_qty(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_ppm_report.rejection_ppm_report import (
			_get_rows,
		)

		entry_rows = [
			[
				{
					"name": "MAT-STE-TEST-0002",
					"posting_date": "2026-06-30",
					"production_date": "2026-06-30",
					"fg_completed_qty": 100,
					"custom_pea_rejection_qty": 0,
				}
			]
		]
		with (
			patch(
				"production_entry_app.production_entry_app.report.report_utils.iter_stock_entries_in_chunks",
				return_value=entry_rows,
			),
			patch(
				"production_entry_app.production_entry_app.report.report_utils.get_parent_quantity_metrics",
				return_value={"MAT-STE-TEST-0002": {"rejection_qty": 7}},
			),
		):
			rows = _get_rows({"from_date": "2026-06-30", "to_date": "2026-06-30"})

		self.assertEqual(len(rows), 1)
		self.assertEqual(float(rows[0]["rejection_qty"]), 0.0)
		self.assertEqual(float(rows[0]["ppm"]), 0.0)

	def test_rejection_ppm_report_chart(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_ppm_report.rejection_ppm_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-03", "1")
		self._create_mock_submitted_entry(
			posting_date="2026-07-03",
			planned_start="2026-07-03 08:00:00",
			planned_end="2026-07-03 09:00:00",
			actual_start="2026-07-03 08:00:00",
			actual_end="2026-07-03 09:00:00",
			fg_qty=200,
			rejection_qty=5,
			shift_name=shift.name,
		)

		_, _, _, chart = execute({"from_date": "2026-07-03", "to_date": "2026-07-03"})
		self.assertIsNotNone(chart)
		self.assertEqual(chart.get("type"), "bar")
		self.assertEqual(chart.get("height"), 280)
		self.assertEqual(chart["data"]["labels"], ["2026-07-03"])
		# PPM = (5 / 200) * 1_000_000 = 25_000
		self.assertEqual(chart["data"]["datasets"][0]["values"], [25_000.0])

	def test_rejection_ppm_report_ends_with_overall_row_recomputed_from_totals(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_ppm_report.rejection_ppm_report import (
			execute,
		)

		for day, fg_qty, rejection_qty in (("2026-07-05", 100, 10), ("2026-07-06", 300, 0)):
			shift = self._create_shift_for_label(day, "1")
			self._create_mock_submitted_entry(
				posting_date=day,
				planned_start=f"{day} 08:00:00",
				planned_end=f"{day} 09:00:00",
				actual_start=f"{day} 08:00:00",
				actual_end=f"{day} 09:00:00",
				fg_qty=fg_qty,
				rejection_qty=rejection_qty,
				shift_name=shift.name,
			)

		_, rows, _, chart = execute({"from_date": "2026-07-05", "to_date": "2026-07-06"})

		self.assertEqual(len(rows), 3)
		overall = rows[-1]
		self.assertEqual(overall["date"], "Overall")
		self.assertEqual(overall["bold"], 1)
		self.assertEqual(overall["entries"], 2)
		# Entries is an Int column; a summed 2.0 would render as a decimal.
		self.assertIsInstance(overall["entries"], int)
		self.assertEqual(float(overall["total_qty"]), 400.0)
		self.assertEqual(float(overall["rejection_qty"]), 10.0)
		# 10 / 400 * 1e6, not the mean of the daily PPMs (100_000 and 0).
		self.assertEqual(float(overall["ppm"]), 25_000.0)
		# The chart plots days only.
		self.assertEqual(chart["data"]["labels"], ["2026-07-05", "2026-07-06"])

	def test_rejection_ppm_report_empty(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_ppm_report.rejection_ppm_report import (
			execute,
		)

		_, rows, _, chart = execute({"from_date": "2099-01-01", "to_date": "2099-01-31"})
		self.assertEqual(rows, [])
		self.assertIsNone(chart)

	def test_rework_pareto_report_counts_only_rework_rows(self) -> None:
		from production_entry_app.production_entry_app.report.rework_pareto_report.rework_pareto_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-04", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-07-04",
			planned_start="2026-07-04 08:00:00",
			planned_end="2026-07-04 09:00:00",
			actual_start="2026-07-04 08:00:00",
			actual_end="2026-07-04 09:00:00",
			fg_qty=100,
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 5, "is_rework": 1},
				{"rejection_reason": "Burr", "qty": 2, "is_rework": 0},
			],
		)

		_, rows, _, _chart = execute({"from_date": "2026-07-04", "to_date": "2026-07-04"})
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0]["rejection_reason"], "Crack")
		self.assertEqual(float(rows[0]["rework_qty"]), 5.0)

	def test_rework_trend_report_returns_rework_and_non_rework_quantities(self) -> None:
		from production_entry_app.production_entry_app.report.rework_trend_report.rework_trend_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-05", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-07-05",
			planned_start="2026-07-05 08:00:00",
			planned_end="2026-07-05 09:00:00",
			actual_start="2026-07-05 08:00:00",
			actual_end="2026-07-05 09:00:00",
			fg_qty=100,
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 6, "is_rework": 1},
				{"rejection_reason": "Burr", "qty": 4, "is_rework": 0},
			],
		)

		_, rows, _, _chart = execute({"from_date": "2026-07-05", "to_date": "2026-07-05"})
		self.assertEqual(len(rows), 2)  # period + Overall Row
		self.assertEqual(float(rows[0]["rework_qty"]), 6.0)
		self.assertEqual(float(rows[0]["non_rework_rejection_qty"]), 4.0)
		self.assertEqual(float(rows[0]["rework_rate_pct"]), 6.0)

	def test_rework_trend_report_ends_with_overall_row_recomputed_from_totals(self) -> None:
		from production_entry_app.production_entry_app.report.rework_trend_report.rework_trend_report import (
			execute,
		)

		for day, fg_qty, rework_qty, other_qty in (("2093-07-10", 100, 10, 2), ("2093-07-11", 300, 0, 4)):
			shift = self._create_shift_for_label(day, "1")
			breakup = [{"rejection_reason": "Burr", "qty": other_qty, "is_rework": 0}]
			if rework_qty:
				breakup.append({"rejection_reason": "Crack", "qty": rework_qty, "is_rework": 1})
			self._create_mock_submitted_entry_with_breakup(
				posting_date=day,
				planned_start=f"{day} 08:00:00",
				planned_end=f"{day} 09:00:00",
				actual_start=f"{day} 08:00:00",
				actual_end=f"{day} 09:00:00",
				fg_qty=fg_qty,
				shift_name=shift.name,
				breakup_rows=breakup,
			)

		_, rows, _, chart = execute(
			{"from_date": "2093-07-10", "to_date": "2093-07-11", "time_grain": "Daily"}
		)

		self.assertEqual(len(rows), 3)
		overall = rows[-1]
		self.assertEqual(overall["period"], "Overall")
		self.assertEqual(overall["bold"], 1)
		self.assertEqual(overall["entries"], 2)
		self.assertEqual(float(overall["total_qty"]), 400.0)
		self.assertEqual(float(overall["rework_qty"]), 10.0)
		self.assertEqual(float(overall["non_rework_rejection_qty"]), 6.0)
		# 10 / 400, not the mean of the period rates (10% and 0%).
		self.assertEqual(float(overall["rework_rate_pct"]), 2.5)
		self.assertEqual(chart["data"]["labels"], ["2093-07-10", "2093-07-11"])

	def test_rework_ppm_report_data(self) -> None:
		from production_entry_app.production_entry_app.report.rework_ppm_report.rework_ppm_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-06", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-07-06",
			planned_start="2026-07-06 08:00:00",
			planned_end="2026-07-06 09:00:00",
			actual_start="2026-07-06 08:00:00",
			actual_end="2026-07-06 09:00:00",
			fg_qty=200,
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 5, "is_rework": 1},
				{"rejection_reason": "Burr", "qty": 5, "is_rework": 0},
			],
		)

		_, rows, _, _chart = execute({"from_date": "2026-07-06", "to_date": "2026-07-06"})
		self.assertEqual(len(rows), 2)  # production date + Overall Row
		self.assertEqual(float(rows[0]["rework_qty"]), 5.0)
		self.assertEqual(float(rows[0]["ppm"]), 25_000.0)

	def test_rework_ppm_report_ends_with_overall_row_recomputed_from_totals(self) -> None:
		from production_entry_app.production_entry_app.report.rework_ppm_report.rework_ppm_report import (
			execute,
		)

		for day, fg_qty, rework_qty in (("2026-07-08", 100, 10), ("2026-07-09", 300, 0)):
			shift = self._create_shift_for_label(day, "1")
			self._create_mock_submitted_entry_with_breakup(
				posting_date=day,
				planned_start=f"{day} 08:00:00",
				planned_end=f"{day} 09:00:00",
				actual_start=f"{day} 08:00:00",
				actual_end=f"{day} 09:00:00",
				fg_qty=fg_qty,
				shift_name=shift.name,
				breakup_rows=[{"rejection_reason": "Crack", "qty": rework_qty, "is_rework": 1}]
				if rework_qty
				else [],
			)

		_, rows, _, chart = execute({"from_date": "2026-07-08", "to_date": "2026-07-09"})

		self.assertEqual(len(rows), 3)
		overall = rows[-1]
		self.assertEqual(overall["date"], "Overall")
		self.assertEqual(overall["bold"], 1)
		self.assertEqual(overall["entries"], 2)
		self.assertEqual(float(overall["total_qty"]), 400.0)
		self.assertEqual(float(overall["rework_qty"]), 10.0)
		# 10 / 400 * 1e6, not the mean of the daily PPMs.
		self.assertEqual(float(overall["ppm"]), 25_000.0)
		self.assertEqual(chart["data"]["labels"], ["2026-07-08", "2026-07-09"])

	def test_operator_rework_performance_metrics(self) -> None:
		from production_entry_app.production_entry_app.report.operator_rework_performance.operator_rework_performance import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-07", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-07-07",
			planned_start="2026-07-07 08:00:00",
			planned_end="2026-07-07 09:00:00",
			actual_start="2026-07-07 08:00:00",
			actual_end="2026-07-07 09:00:00",
			fg_qty=120,
			operator="Report Operator",
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 6, "is_rework": 1},
				{"rejection_reason": "Burr", "qty": 2, "is_rework": 0},
			],
		)

		_, rows = execute(
			{
				"from_date": "2026-07-07",
				"to_date": "2026-07-07",
				"custom_pea_operator": "Report Operator",
			}
		)
		self.assertEqual(len(rows), 2)  # operators + Overall Row
		self.assertEqual(float(rows[0]["rework_qty"]), 6.0)
		self.assertEqual(float(rows[0]["rework_rate_pct"]), 5.0)
		self.assertIn("Crack (6", rows[0]["top_3_reasons"])

	def test_operator_rework_performance_overall_row_recomputes_from_summed_bases(self) -> None:
		from production_entry_app.production_entry_app.report.operator_rework_performance.operator_rework_performance import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-27", "1", clear_planned_losses=True)
		operator_2 = "Report Operator 2"
		if not frappe.db.exists("Operator", operator_2):
			frappe.get_doc({"doctype": "Operator", "operator_name": operator_2, "is_active": 1}).insert(
				ignore_permissions=True
			)
		# Strokes equal fg_qty in the mock entry: 100 strokes in 60 min, 80 strokes in 120 min.
		for operator, start, end, fg_qty, breakup in (
			("Report Operator", "08:00:00", "09:00:00", 100, [{"rejection_reason": "Crack", "qty": 6}]),
			(operator_2, "10:00:00", "12:00:00", 80, [{"rejection_reason": "Blank Cut", "qty": 4}]),
		):
			self._create_mock_submitted_entry_with_breakup(
				posting_date="2026-06-27",
				planned_start=f"2026-06-27 {start}",
				planned_end=f"2026-06-27 {end}",
				actual_start=f"2026-06-27 {start}",
				actual_end=f"2026-06-27 {end}",
				fg_qty=fg_qty,
				operator=operator,
				shift_name=shift.name,
				breakup_rows=[{**row, "is_rework": 1} for row in breakup],
			)

		_, rows = execute({"from_date": "2026-06-27", "to_date": "2026-06-27"})

		self.assertEqual(len(rows), 3)
		row_by_operator = {row["operator"]: row for row in rows}
		self.assertAlmostEqual(float(row_by_operator["Report Operator"]["actual_spm"]), 100 / 60, places=4)
		overall = rows[-1]
		self.assertEqual(overall["operator"], "Overall")
		self.assertEqual(overall["bold"], 1)
		self.assertEqual(overall["entries"], 2)
		self.assertEqual(float(overall["total_qty"]), 180.0)
		self.assertEqual(float(overall["rework_qty"]), 10.0)
		self.assertAlmostEqual(float(overall["rework_rate_pct"]), 10 / 180 * 100, places=6)
		# Effective SPM: 180 strokes / 180 production minutes, not the mean of the operator SPMs.
		self.assertAlmostEqual(float(overall["actual_spm"]), 1.0, places=4)
		self.assertEqual(overall["top_3_reasons"], "Crack (6), Blank Cut (4)")

	def test_operator_rework_performance_preserves_raw_rate_and_string_summary_contract(self) -> None:
		from production_entry_app.production_entry_app.report.operator_rework_performance.operator_rework_performance import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-07", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-07-07",
			planned_start="2026-07-07 12:00:00",
			planned_end="2026-07-07 13:00:00",
			actual_start="2026-07-07 12:00:00",
			actual_end="2026-07-07 13:00:00",
			fg_qty=3,
			operator="Report Operator",
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Crack", "qty": 1, "is_rework": 1}],
		)

		_, rows = execute(
			{
				"from_date": "2026-07-07",
				"to_date": "2026-07-07",
				"custom_pea_operator": "Report Operator",
			}
		)
		self.assertEqual(len(rows), 2)  # operators + Overall Row
		derived_abs_tol = 1e-6
		self.assertAlmostEqual(float(rows[0]["rework_rate_pct"]), 100 / 3, delta=derived_abs_tol)
		self.assertIsInstance(rows[0]["top_3_reasons"], str)
		self.assertIn("Crack (1", rows[0]["top_3_reasons"])

	def test_item_bom_rework_hotspots_data(self) -> None:
		from production_entry_app.production_entry_app.report.item_bom_rework_hotspots.item_bom_rework_hotspots import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-08", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-07-08",
			planned_start="2026-07-08 08:00:00",
			planned_end="2026-07-08 09:00:00",
			actual_start="2026-07-08 08:00:00",
			actual_end="2026-07-08 09:00:00",
			fg_qty=120,
			fg_item=self.fg_item,
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 6, "is_rework": 1},
				{"rejection_reason": "Burr", "qty": 2, "is_rework": 0},
			],
		)

		_, rows, *_ = execute({"from_date": "2026-07-08", "to_date": "2026-07-08"})
		self.assertEqual(len(rows), 2)  # item/BOM rows + Overall Row
		self.assertEqual(rows[0]["item_code"], self.fg_item)
		self.assertEqual(float(rows[0]["rework_qty"]), 6.0)
		self.assertIn("Crack (6", rows[0]["dominant_reason"])
		overall = rows[-1]
		self.assertEqual(overall["item_code"], "Overall")
		self.assertEqual(overall["entries"], 1)
		self.assertEqual(float(overall["total_qty"]), 120.0)
		self.assertEqual(float(overall["rework_qty"]), 6.0)
		self.assertAlmostEqual(float(overall["rework_rate_pct"]), 6 / 120 * 100, places=6)
		self.assertEqual(overall["dominant_reason"], "Crack (6)")

	def test_workstation_rework_reason_matrix_aggregates_top_reasons(self) -> None:
		from production_entry_app.production_entry_app.report.workstation_rework_reason_matrix.workstation_rework_reason_matrix import (
			execute,
		)

		shift = self._create_shift_for_label("2026-07-09", "1")
		self._create_mock_submitted_entry_with_breakup(
			posting_date="2026-07-09",
			planned_start="2026-07-09 08:00:00",
			planned_end="2026-07-09 09:00:00",
			actual_start="2026-07-09 08:00:00",
			actual_end="2026-07-09 09:00:00",
			fg_qty=100,
			workstation="Report Workstation",
			shift_name=shift.name,
			breakup_rows=[
				{"rejection_reason": "Crack", "qty": 5, "is_rework": 1},
				{"rejection_reason": "Burr", "qty": 2, "is_rework": 0},
			],
		)

		columns, rows, *_ = execute({"from_date": "2026-07-09", "to_date": "2026-07-09", "top_n_reasons": 3})
		self.assertIn("Crack", [col.get("label") for col in columns])
		self.assertEqual(len(rows), 2)  # workstation + Overall Row
		self.assertEqual(float(rows[0]["total_rework_qty"]), 5.0)
		self.assertEqual(float(rows[0]["reason_1"]), 5.0)
		self.assertEqual(rows[-1]["workstation"], "Overall")
		self.assertEqual(float(rows[-1]["total_rework_qty"]), 5.0)
		self.assertEqual(float(rows[-1]["reason_1"]), 5.0)

	def test_workstation_rework_reason_matrix_translates_unassigned_label(self) -> None:
		from production_entry_app.production_entry_app.report import report_utils as report
		from production_entry_app.production_entry_app.report.workstation_rework_reason_matrix import (
			workstation_rework_reason_matrix,
		)

		with (
			patch.object(
				report,
				"iter_stock_entries_in_chunks",
				return_value=[[{"name": "STE-UNASSIGNED", "custom_pea_workstation": ""}]],
			),
			patch.object(
				report,
				"get_parent_breakup_reason_rows",
				return_value=[
					{"parent": "STE-UNASSIGNED", "rejection_reason": "Crack", "qty": 4},
				],
			),
			patch.object(report, "apply_system_precision", side_effect=lambda columns: columns),
			patch.object(report, "_", side_effect=lambda text: f"translated:{text}"),
		):
			_rows, rows, *_ = workstation_rework_reason_matrix.execute(
				{"from_date": "2026-07-10", "to_date": "2026-07-10"}
			)

		self.assertEqual(rows[0]["workstation"], "translated:Unassigned")

	def test_daily_strokes_spm_monitor_columns_without_operator(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute,
		)

		columns, _, *_ = execute({"from_date": "2090-04-01", "to_date": "2090-04-30"})
		fieldnames = [c["fieldname"] for c in columns]
		self.assertIn("operator", fieldnames)
		self.assertEqual(
			fieldnames,
			[
				"date",
				"operator",
				"operation",
				"setup_time_hrs",
				"loss_time_hrs",
				"prod_time_hrs",
				"total_strokes",
				"spm",
				"rejection",
				"rework",
			],
		)

	def test_daily_strokes_spm_monitor_columns_with_operator(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute,
		)

		columns, _, *_ = execute(
			{
				"from_date": "2090-04-01",
				"to_date": "2090-04-30",
				"custom_pea_operator": "Report Operator",
			}
		)
		fieldnames = [c["fieldname"] for c in columns]
		self.assertNotIn("operator", fieldnames)
		self.assertEqual(
			fieldnames,
			[
				"date",
				"operation",
				"setup_time_hrs",
				"loss_time_hrs",
				"prod_time_hrs",
				"total_strokes",
				"spm",
				"rejection",
				"rework",
			],
		)

	def test_production_oee_report_counts_joint_strokes_once_per_stock_entry(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-09-01", "1", clear_planned_losses=True)
		shearing = ensure_operation("Shearing")
		entry = self._create_mock_submitted_entry(
			posting_date="2026-09-01",
			planned_start="2026-09-01 08:00:00",
			planned_end="2026-09-01 09:00:00",
			actual_start="2026-09-01 08:00:00",
			actual_end="2026-09-01 09:00:00",
			fg_qty=40,
			rejection_qty=0,
			total_strokes=41,
			shift_name=shift.name,
		)
		self._configure_mock_joint_entry(entry, operation=shearing, total_strokes=41)
		frappe.get_doc(
			{
				"doctype": "Stock Entry Detail",
				"parent": entry.name,
				"parenttype": "Stock Entry",
				"parentfield": "items",
				"item_code": self.fg_item,
				"qty": 41,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1,
				"t_warehouse": self.fg_warehouse,
				"is_finished_item": 1,
				"custom_pea_joint_output_side": "RH",
			}
		).insert(ignore_permissions=True)

		_, rows, *_ = execute({"from_date": "2026-09-01", "to_date": "2026-09-01"})
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["total_strokes"]), 41.0)

	def test_production_oee_report_filters_joint_entries_by_operation(self) -> None:
		from production_entry_app.production_entry_app.report.production_oee_report.production_oee_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-09-02", "1", clear_planned_losses=True)
		shearing = ensure_operation("Shearing")
		blanking = ensure_operation("Blanking")
		shearing_entry = self._create_mock_submitted_entry(
			posting_date="2026-09-02",
			planned_start="2026-09-02 08:00:00",
			planned_end="2026-09-02 09:00:00",
			actual_start="2026-09-02 08:00:00",
			actual_end="2026-09-02 09:00:00",
			fg_qty=40,
			rejection_qty=0,
			total_strokes=41,
			shift_name=shift.name,
		)
		blanking_entry = self._create_mock_submitted_entry(
			posting_date="2026-09-02",
			planned_start="2026-09-02 10:00:00",
			planned_end="2026-09-02 11:00:00",
			actual_start="2026-09-02 10:00:00",
			actual_end="2026-09-02 11:00:00",
			fg_qty=40,
			rejection_qty=0,
			total_strokes=55,
			shift_name=shift.name,
		)
		self._configure_mock_joint_entry(shearing_entry, operation=shearing, total_strokes=41)
		self._configure_mock_joint_entry(blanking_entry, operation=blanking, total_strokes=55)

		_, rows, *_ = execute(
			{
				"from_date": "2026-09-02",
				"to_date": "2026-09-02",
				"custom_pea_operation": shearing,
			}
		)
		self.assertEqual(len(rows), 2)  # data rows + Overall Row
		self.assertEqual(float(rows[0]["total_strokes"]), 41.0)

	def test_daily_strokes_spm_monitor_filters_by_operation(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute,
		)

		shift = self._create_shift_for_label("2026-09-03", "1", clear_planned_losses=True)
		shearing = ensure_operation("Shearing")
		blanking = ensure_operation("Blanking")
		shearing_entry = self._create_mock_submitted_entry(
			posting_date="2026-09-03",
			planned_start="2026-09-03 08:00:00",
			planned_end="2026-09-03 09:00:00",
			actual_start="2026-09-03 08:00:00",
			actual_end="2026-09-03 09:00:00",
			fg_qty=40,
			rejection_qty=0,
			total_strokes=41,
			shift_name=shift.name,
		)
		blanking_entry = self._create_mock_submitted_entry(
			posting_date="2026-09-03",
			planned_start="2026-09-03 10:00:00",
			planned_end="2026-09-03 11:00:00",
			actual_start="2026-09-03 10:00:00",
			actual_end="2026-09-03 11:00:00",
			fg_qty=40,
			rejection_qty=0,
			total_strokes=55,
			shift_name=shift.name,
		)
		self._configure_mock_joint_entry(shearing_entry, operation=shearing, total_strokes=41)
		self._configure_mock_joint_entry(blanking_entry, operation=blanking, total_strokes=55)

		_, rows, *_ = execute(
			{
				"from_date": "2026-09-03",
				"to_date": "2026-09-03",
				"custom_pea_operator": "Report Operator",
				"custom_pea_operation": blanking,
			}
		)
		data_rows = [row for row in rows if row.get("date") != "Overall"]
		self.assertEqual(len(data_rows), 1)
		self.assertEqual(data_rows[0]["operation"], blanking)
		self.assertEqual(float(data_rows[0]["total_strokes"]), 55.0)

	def test_get_entry_report_operation_uses_link_for_joint_and_type_for_manufacture(self) -> None:
		shearing = ensure_operation("Shearing")
		self._ensure_manufacture_operation_stock_entry_type(shearing)
		self.assertEqual(
			get_entry_report_operation(
				{
					"purpose": "Manufacture",
					"stock_entry_type": shearing,
					"custom_pea_joint_production": 0,
					"custom_pea_joint_lh_rh_production": 0,
				}
			),
			shearing,
		)
		self.assertEqual(
			get_entry_report_operation(
				{
					"purpose": "Manufacture",
					"custom_pea_operation": "Blanking",
					"stock_entry_type": shearing,
					"custom_pea_joint_production": 0,
					"custom_pea_joint_lh_rh_production": 0,
				}
			),
			shearing,
		)
		self.assertEqual(
			get_entry_report_operation(
				{
					"purpose": "Manufacture",
					"stock_entry_type": "Manufacture",
					"custom_pea_joint_production": 0,
					"custom_pea_joint_lh_rh_production": 0,
				}
			),
			"Manufacture",
		)
		self.assertEqual(
			get_entry_report_operation(
				{
					"custom_pea_joint_lh_rh_production": 1,
					"custom_pea_operation": "Piercing",
					"stock_entry_type": JOINT_LH_RH_STOCK_ENTRY_TYPE,
				}
			),
			"Piercing",
		)
		self.assertEqual(
			get_entry_report_operation(
				{
					"custom_pea_joint_lh_rh_production": 1,
					"stock_entry_type": JOINT_LH_RH_STOCK_ENTRY_TYPE,
				}
			),
			"",
		)

	def test_operator_daily_spm_report_operation_from_stock_entry_type(self) -> None:
		from production_entry_app.production_entry_app.report.operator_daily_spm_report.operator_daily_spm_report import (
			execute,
		)

		shearing = ensure_operation("Shearing")
		self._ensure_manufacture_operation_stock_entry_type(shearing)
		shift = self._create_shift_for_label("2090-09-05", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2090-09-05",
			planned_start="2090-09-05 08:00:00",
			planned_end="2090-09-05 09:00:00",
			actual_start="2090-09-05 08:00:00",
			actual_end="2090-09-05 09:00:00",
			fg_qty=40,
			rejection_qty=0,
			total_strokes=41,
			shift_name=shift.name,
			stock_entry_type=shearing,
		)

		_, rows = execute({"from_date": "2090-09-05", "to_date": "2090-09-05"})
		self.assertEqual(len(rows), 2)  # rows + Overall Row
		self.assertEqual(rows[0]["operation"], shearing)

	def test_daily_strokes_spm_monitor_operation_from_stock_entry_type(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute,
		)

		shearing = ensure_operation("Shearing")
		self._ensure_manufacture_operation_stock_entry_type(shearing)
		shift = self._create_shift_for_label("2090-09-06", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2090-09-06",
			planned_start="2090-09-06 08:00:00",
			planned_end="2090-09-06 09:00:00",
			actual_start="2090-09-06 08:00:00",
			actual_end="2090-09-06 09:00:00",
			fg_qty=40,
			rejection_qty=0,
			total_strokes=41,
			shift_name=shift.name,
			stock_entry_type=shearing,
		)

		_, rows, *_ = execute({"from_date": "2090-09-06", "to_date": "2090-09-06"})
		data_rows = [row for row in rows if row.get("date") != "Overall"]
		self.assertEqual(len(data_rows), 1)
		self.assertEqual(data_rows[0]["operation"], shearing)

	def test_daily_strokes_spm_monitor_ends_with_bold_overall_row(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute,
		)

		for day, strokes in (("2090-09-08", 120), ("2090-09-09", 60)):
			shift = self._create_shift_for_label(day, "1", clear_planned_losses=True)
			self._create_mock_submitted_entry(
				posting_date=day,
				planned_start=f"{day} 08:00:00",
				planned_end=f"{day} 09:00:00",
				actual_start=f"{day} 08:00:00",
				actual_end=f"{day} 09:00:00",
				fg_qty=10,
				rejection_qty=0,
				total_strokes=strokes,
				shift_name=shift.name,
			)

		_, rows, *_ = execute({"from_date": "2090-09-08", "to_date": "2090-09-09"})

		overall = rows[-1]
		data_rows = rows[:-1]
		self.assertEqual(len(data_rows), 2)
		self.assertEqual(overall["date"], "Overall")
		self.assertEqual(overall["bold"], 1)
		self.assertEqual(overall["total_strokes"], 180)
		# SPM is recomputed (strokes / production minutes), not the mean of row SPMs.
		self.assertAlmostEqual(
			overall["spm"], 180 / (sum(r["prod_time_hrs"] for r in data_rows) * 60), places=6
		)

	def test_daily_strokes_spm_monitor_filters_operation_named_stock_entry_type(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute,
		)

		shearing = ensure_operation("Shearing")
		blanking = ensure_operation("Blanking")
		self._ensure_manufacture_operation_stock_entry_type(shearing)
		self._ensure_manufacture_operation_stock_entry_type(blanking)
		shift = self._create_shift_for_label("2090-09-07", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2090-09-07",
			planned_start="2090-09-07 08:00:00",
			planned_end="2090-09-07 09:00:00",
			actual_start="2090-09-07 08:00:00",
			actual_end="2090-09-07 09:00:00",
			fg_qty=40,
			rejection_qty=0,
			total_strokes=41,
			shift_name=shift.name,
			stock_entry_type=shearing,
		)
		self._create_mock_submitted_entry(
			posting_date="2090-09-07",
			planned_start="2090-09-07 10:00:00",
			planned_end="2090-09-07 11:00:00",
			actual_start="2090-09-07 10:00:00",
			actual_end="2090-09-07 11:00:00",
			fg_qty=40,
			rejection_qty=0,
			total_strokes=55,
			shift_name=shift.name,
			stock_entry_type=blanking,
		)

		_, rows, *_ = execute(
			{
				"from_date": "2090-09-07",
				"to_date": "2090-09-07",
				"custom_pea_operation": blanking,
			}
		)
		data_rows = [row for row in rows if row.get("date") != "Overall"]
		self.assertEqual(len(data_rows), 1)
		self.assertEqual(data_rows[0]["operation"], blanking)
		self.assertEqual(float(data_rows[0]["total_strokes"]), 55.0)

	def test_get_stock_entries_for_bom_finds_joint_row_bom_traceability(self) -> None:
		shift = self._create_shift_for_label("2026-09-04", "1", clear_planned_losses=True)
		entry = self._create_mock_submitted_entry(
			posting_date="2026-09-04",
			planned_start="2026-09-04 08:00:00",
			planned_end="2026-09-04 09:00:00",
			actual_start="2026-09-04 08:00:00",
			actual_end="2026-09-04 09:00:00",
			fg_qty=40,
			rejection_qty=0,
			shift_name=shift.name,
		)
		row_bom = f"BOM-ROW-{frappe.generate_hash(length=6)}"
		detail_row = frappe.db.get_value("Stock Entry Detail", {"parent": entry.name}, "name")
		frappe.db.set_value(
			"Stock Entry Detail",
			detail_row,
			"bom_no",
			row_bom,
			update_modified=False,
		)

		matched_names = get_stock_entries_for_bom(row_bom, filters={"docstatus": 1})
		self.assertIn(entry.name, matched_names)

	def test_daily_strokes_spm_monitor_data(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute,
		)

		shift = self._create_shift_for_label("2080-05-10", "1")
		# actual_duration = 60 mins = 1 hour; fg_qty=100, rejection_qty=10
		# Part quantities remain 90 good + 10 rejected while physical strokes are 40.
		# Production time = 1 - 0.5 - 0.25 = 0.25 h.
		self._create_mock_submitted_entry(
			posting_date="2080-05-10",
			planned_start="2080-05-10 08:00:00",
			planned_end="2080-05-10 09:00:00",
			actual_start="2080-05-10 08:00:00",
			actual_end="2080-05-10 09:00:00",
			fg_qty=100,
			rejection_qty=10,
			total_strokes=40,
			shift_name=shift.name,
			unplanned_losses=[
				{
					"downtime_reason": "01",
					"start_time": "08:00:00",
					"end_time": "08:30:00",
					"remark": "setup",
				},
				{
					"downtime_reason": "05",
					"start_time": "08:30:00",
					"end_time": "08:45:00",
					"remark": "maint",
				},
			],
		)

		_, rows, *_ = execute(
			{
				"from_date": "2080-05-10",
				"to_date": "2080-05-10",
				"custom_pea_operator": "Report Operator",
			}
		)
		# Should have 1 data row + 1 Overall Row
		self.assertEqual(len(rows), 2)
		data_row = rows[0]
		self.assertEqual(data_row["date"], "2080-05-10")
		# setup = 30 mins = 0.5 hrs
		self.assertAlmostEqual(float(data_row["setup_time_hrs"]), 0.5, places=2)
		# loss = 15 mins = 0.25 hrs
		self.assertAlmostEqual(float(data_row["loss_time_hrs"]), 0.25, places=2)
		# prod_time = (60 - 30 - 15) / 60 = 0.25
		self.assertAlmostEqual(float(data_row["prod_time_hrs"]), 0.25, places=2)
		self.assertAlmostEqual(float(data_row["total_strokes"]), 40.0, places=2)
		expected_spm = 40 / (0.25 * 60)
		derived_abs_tol = 1e-6
		self.assertAlmostEqual(float(data_row["spm"]), expected_spm, delta=derived_abs_tol)
		self.assertAlmostEqual(float(data_row["rejection"]), 10.0, places=2)
		self.assertAlmostEqual(float(data_row["rework"]), 0.0, places=2)

	def test_daily_strokes_spm_monitor_preserves_raw_group_values(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute,
		)

		shift = self._create_shift_for_label("2082-05-11", "1")
		entry = self._create_mock_submitted_entry(
			posting_date="2082-05-11",
			planned_start="2082-05-11 08:00:00",
			planned_end="2082-05-11 08:01:00",
			actual_start="2082-05-11 08:00:00",
			actual_end="2082-05-11 08:01:00",
			fg_qty=1,
			rejection_qty=0,
			shift_name=shift.name,
			unplanned_losses=[
				{
					"downtime_reason": "01",
					"start_time": "08:00:00",
					"end_time": "08:00:20",
				},
				{
					"downtime_reason": "05",
					"start_time": "08:00:20",
					"end_time": "08:00:40",
				},
			],
		)

		# Reports trust the stored production time (60s run minus 40s of loss).
		frappe.db.set_value(
			"Stock Entry", entry.name, "custom_pea_production_time_mins", 20 / 60, update_modified=False
		)

		_, rows, *_ = execute(
			{
				"from_date": "2082-05-11",
				"to_date": "2082-05-11",
				"custom_pea_operator": "Report Operator",
			}
		)
		self.assertEqual(len(rows), 2)
		data_row = rows[0]
		expected_setup = 20 / 3600
		expected_loss = 20 / 3600
		expected_prod = 20 / 3600
		expected_spm = 1 / ((20 / 3600) * 60)
		derived_abs_tol = 1e-6
		self.assertAlmostEqual(float(data_row["setup_time_hrs"]), expected_setup, delta=derived_abs_tol)
		self.assertAlmostEqual(float(data_row["loss_time_hrs"]), expected_loss, delta=derived_abs_tol)
		self.assertAlmostEqual(float(data_row["prod_time_hrs"]), expected_prod, delta=derived_abs_tol)
		self.assertAlmostEqual(float(data_row["spm"]), expected_spm, delta=derived_abs_tol)

	def test_daily_strokes_spm_monitor_totals_row(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute,
		)

		shift1 = self._create_shift_for_label("2081-06-01", "1")
		shift2 = self._create_shift_for_label("2081-06-02", "1")
		self._create_mock_submitted_entry(
			posting_date="2081-06-01",
			planned_start="2081-06-01 08:00:00",
			planned_end="2081-06-01 09:00:00",
			actual_start="2081-06-01 08:00:00",
			actual_end="2081-06-01 09:00:00",
			fg_qty=100,
			rejection_qty=10,
			shift_name=shift1.name,
		)
		self._create_mock_submitted_entry(
			posting_date="2081-06-02",
			planned_start="2081-06-02 08:00:00",
			planned_end="2081-06-02 09:00:00",
			actual_start="2081-06-02 08:00:00",
			actual_end="2081-06-02 09:00:00",
			fg_qty=200,
			rejection_qty=20,
			shift_name=shift2.name,
		)

		_, rows, *_ = execute(
			{
				"from_date": "2081-06-01",
				"to_date": "2081-06-02",
				"custom_pea_operator": "Report Operator",
			}
		)
		# 2 data rows + 1 totals
		self.assertEqual(len(rows), 3)
		totals = rows[-1]
		# Entry 1: good=90, rej=10 → total=100; Entry 2: good=180, rej=20 → total=200
		self.assertAlmostEqual(float(totals["total_strokes"]), 300.0, places=2)
		self.assertAlmostEqual(float(totals["rejection"]), 30.0, places=2)
		self.assertAlmostEqual(float(totals["rework"]), 0.0, places=2)
		self.assertAlmostEqual(float(totals["prod_time_hrs"]), 100 / 60, places=2)
		# Only Shift Start Up (10 min) overlaps each 08:00-09:00 entry; JH Activity (10:00) is outside.
		self.assertAlmostEqual(float(totals["spm"]), 3.0, places=2)

	def test_daily_strokes_spm_monitor_empty(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute,
		)

		_, rows, *_ = execute({"from_date": "2079-04-01", "to_date": "2079-04-30"})
		self.assertEqual(rows, [])

	def test_daily_strokes_spm_monitor_skips_entries_without_production_date(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			_get_rows,
		)

		entry_rows = [
			[
				{
					"name": "MAT-STE-NO-PROD-DATE",
					"posting_date": "2092-05-01",
					"purpose": "Manufacture",
					"stock_entry_type": "Press",
					"custom_pea_operator": "Report Operator",
					"custom_pea_joint_production": 0,
					"custom_pea_joint_lh_rh_production": 0,
					"fg_completed_qty": 50,
					"custom_pea_rejection_qty": 0,
					"custom_pea_rework_qty": 0,
					"custom_pea_actual_duration_mins": 60,
					"custom_pea_production_time_mins": 60,
				},
				{
					"name": "MAT-STE-WITH-PROD-DATE",
					"posting_date": "2092-05-02",
					"production_date": "2092-05-01",
					"purpose": "Manufacture",
					"stock_entry_type": "Press",
					"custom_pea_operator": "Report Operator",
					"custom_pea_joint_production": 0,
					"custom_pea_joint_lh_rh_production": 0,
					"fg_completed_qty": 40,
					"custom_pea_rejection_qty": 0,
					"custom_pea_rework_qty": 0,
					"custom_pea_actual_duration_mins": 60,
					"custom_pea_production_time_mins": 60,
				},
			]
		]
		with (
			patch(
				"production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor.iter_stock_entries_in_chunks",
				return_value=entry_rows,
			),
			patch(
				"production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor.get_parent_quantity_metrics",
				return_value={},
			),
			patch(
				"production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor.get_parent_loss_metrics",
				return_value={},
			),
		):
			rows = _get_rows({"from_date": "2092-05-01", "to_date": "2092-05-01"})

		data_rows = [row for row in rows if row["date"] != "Overall"]
		self.assertEqual([row["date"] for row in data_rows], ["2092-05-01"])
		self.assertEqual(data_rows[0]["operation"], "Press")
		self.assertNotIn("", [row["date"] for row in rows])

	def test_daily_strokes_spm_monitor_supports_january_date_range(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute,
		)

		shift = self._create_shift_for_label("2092-01-10", "1")
		self._create_mock_submitted_entry(
			posting_date="2092-01-10",
			planned_start="2092-01-10 08:00:00",
			planned_end="2092-01-10 09:00:00",
			actual_start="2092-01-10 08:00:00",
			actual_end="2092-01-10 09:00:00",
			fg_qty=50,
			rejection_qty=5,
			shift_name=shift.name,
		)

		_, rows, *_ = execute(
			{
				"from_date": "2092-01-01",
				"to_date": "2092-01-31",
				"custom_pea_operator": "Report Operator",
			}
		)
		self.assertEqual(rows[0]["date"], "2092-01-10")

	def test_daily_strokes_spm_monitor_supports_cross_year_date_range(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute,
		)

		shift = self._create_shift_for_label("2093-09-15", "1")
		self._create_mock_submitted_entry(
			posting_date="2093-09-15",
			planned_start="2093-09-15 08:00:00",
			planned_end="2093-09-15 09:00:00",
			actual_start="2093-09-15 08:00:00",
			actual_end="2093-09-15 09:00:00",
			fg_qty=60,
			rejection_qty=6,
			shift_name=shift.name,
		)

		_, rows, *_ = execute(
			{
				"from_date": "2092-10-01",
				"to_date": "2093-09-30",
				"custom_pea_operator": "Report Operator",
			}
		)
		self.assertEqual(rows[0]["date"], "2093-09-15")

	def test_operator_daily_spm_report_columns(self) -> None:
		from production_entry_app.production_entry_app.report.operator_daily_spm_report.operator_daily_spm_report import (
			execute,
		)

		columns, _rows = execute({"from_date": "2026-08-01", "to_date": "2026-08-01"})
		fieldnames = [column.get("fieldname") for column in columns]
		self.assertEqual(
			fieldnames,
			[
				"date",
				"operator",
				"workstation",
				"operation",
				"working_hours",
				"setting_time_hrs",
				"loss_time_hrs",
				"production_time_hrs",
				"total_strokes",
				"spm",
			],
		)

	def test_operator_daily_spm_report_empty(self) -> None:
		from production_entry_app.production_entry_app.report.operator_daily_spm_report.operator_daily_spm_report import (
			execute,
		)

		_, rows = execute({"from_date": "2026-08-01", "to_date": "2026-08-01"})
		self.assertEqual(rows, [])

	def test_operator_daily_spm_report_basic_data(self) -> None:
		from production_entry_app.production_entry_app.report.operator_daily_spm_report.operator_daily_spm_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-08-02", "1")
		self._create_mock_submitted_entry(
			posting_date="2026-08-02",
			planned_start="2026-08-02 08:00:00",
			planned_end="2026-08-02 12:00:00",
			actual_start="2026-08-02 08:00:00",
			actual_end="2026-08-02 12:00:00",
			fg_qty=100,
			rejection_qty=10,
			total_strokes=40,
			shift_name=shift.name,
			unplanned_losses=[
				{
					"downtime_reason": "01",
					"start_time": "08:00:00",
					"end_time": "08:30:00",
					"remark": "setup",
				},
				{
					"downtime_reason": "05",
					"start_time": "09:00:00",
					"end_time": "10:00:00",
					"remark": "maint",
				},
			],
		)

		_, rows = execute({"from_date": "2026-08-02", "to_date": "2026-08-02"})
		self.assertEqual(len(rows), 2)  # rows + Overall Row
		row = rows[0]
		self.assertEqual(row["date"], "2026-08-02")
		self.assertEqual(row["operator"], "Report Operator")
		self.assertEqual(row["workstation"], "Report Workstation")
		self.assertAlmostEqual(float(row["working_hours"]), 8.0, places=3)
		self.assertAlmostEqual(float(row["setting_time_hrs"]), 0.5, places=3)
		self.assertAlmostEqual(float(row["loss_time_hrs"]), 1.0, places=3)
		# 240 min - 100 min deducted (setup 30 + maint 60 + JH Activity 10) = 140 min
		self.assertAlmostEqual(float(row["production_time_hrs"]), 140 / 60, places=3)
		self.assertAlmostEqual(float(row["total_strokes"]), 40.0, places=3)
		expected_spm = 40 / (140 / 60 * 60)
		derived_abs_tol = 1e-6
		self.assertAlmostEqual(float(row["spm"]), expected_spm, delta=derived_abs_tol)

	def test_operator_daily_spm_report_preserves_raw_group_values(self) -> None:
		from production_entry_app.production_entry_app.report.operator_daily_spm_report.operator_daily_spm_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-08-05", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-08-05",
			planned_start="2026-08-05 08:00:00",
			planned_end="2026-08-05 08:01:00",
			actual_start="2026-08-05 08:00:00",
			actual_end="2026-08-05 08:01:00",
			fg_qty=1,
			rejection_qty=0,
			shift_name=shift.name,
			unplanned_losses=[
				{"downtime_reason": "01", "start_time": "08:00:00", "end_time": "08:00:20"},
				{"downtime_reason": "05", "start_time": "08:00:20", "end_time": "08:00:40"},
			],
		)

		_, rows = execute({"from_date": "2026-08-05", "to_date": "2026-08-05"})
		self.assertEqual(len(rows), 2)  # rows + Overall Row
		row = rows[0]
		expected_setup = 20 / 3600
		expected_loss = 20 / 3600
		expected_prod = 20 / 3600
		expected_spm = 1 / ((20 / 3600) * 60)
		derived_abs_tol = 1e-6
		self.assertAlmostEqual(float(row["setting_time_hrs"]), expected_setup, delta=derived_abs_tol)
		self.assertAlmostEqual(float(row["loss_time_hrs"]), expected_loss, delta=derived_abs_tol)
		self.assertAlmostEqual(float(row["production_time_hrs"]), expected_prod, delta=derived_abs_tol)
		self.assertAlmostEqual(float(row["spm"]), expected_spm, delta=derived_abs_tol)

	def test_operator_daily_spm_report_multiple_workstations_same_day(self) -> None:
		from production_entry_app.production_entry_app.report.operator_daily_spm_report.operator_daily_spm_report import (
			execute,
		)

		if not frappe.db.exists("Workstation", "Report Workstation 2"):
			frappe.get_doc(
				{
					"doctype": "Workstation",
					"workstation_name": "Report Workstation 2",
					"production_capacity": 1,
					"hour_rate": 100,
					"custom_pea_standard_spm": 2,
				}
			).insert(ignore_permissions=True)

		shift_1 = self._create_shift_for_label("2026-08-03", "1")
		shift_2 = self._create_shift_for_label("2026-08-03", "2")
		self._create_mock_submitted_entry(
			posting_date="2026-08-03",
			planned_start="2026-08-03 08:00:00",
			planned_end="2026-08-03 09:00:00",
			actual_start="2026-08-03 08:00:00",
			actual_end="2026-08-03 09:00:00",
			fg_qty=100,
			rejection_qty=0,
			workstation="Report Workstation",
			shift_name=shift_1.name,
		)
		self._create_mock_submitted_entry(
			posting_date="2026-08-03",
			planned_start="2026-08-03 16:00:00",
			planned_end="2026-08-03 17:00:00",
			actual_start="2026-08-03 16:00:00",
			actual_end="2026-08-03 17:00:00",
			fg_qty=120,
			rejection_qty=0,
			workstation="Report Workstation 2",
			shift_name=shift_2.name,
		)

		_, rows = execute({"from_date": "2026-08-03", "to_date": "2026-08-03"})
		self.assertEqual(len(rows), 3)  # rows + Overall Row
		rows, overall = rows[:-1], rows[-1]
		self.assertEqual(
			{row["workstation"] for row in rows},
			{"Report Workstation", "Report Workstation 2"},
		)
		self.assertTrue(all(float(row["working_hours"]) == 8.0 for row in rows))
		# One operator in two different shifts: both shifts count.
		self.assertEqual(float(overall["working_hours"]), 16.0)

	def test_operator_daily_spm_report_overall_row_counts_each_operator_shift_once(self) -> None:
		from production_entry_app.production_entry_app.report.operator_daily_spm_report.operator_daily_spm_report import (
			execute,
		)

		for workstation in ("Report Workstation 2",):
			if not frappe.db.exists("Workstation", workstation):
				frappe.get_doc(
					{
						"doctype": "Workstation",
						"workstation_name": workstation,
						"production_capacity": 1,
						"hour_rate": 100,
						"custom_pea_standard_spm": 2,
					}
				).insert(ignore_permissions=True)
		operator_2 = "Report Operator 2"
		if not frappe.db.exists("Operator", operator_2):
			frappe.get_doc({"doctype": "Operator", "operator_name": operator_2, "is_active": 1}).insert(
				ignore_permissions=True
			)

		shift = self._create_shift_for_label("2026-08-05", "1", clear_planned_losses=True)
		# Operator 1 runs two workstations in the same shift (two rows, one shift); operator 2 runs one.
		for operator, workstation, start, end, fg_qty in (
			("Report Operator", "Report Workstation", "08:00:00", "09:00:00", 60),
			("Report Operator", "Report Workstation 2", "09:00:00", "10:00:00", 120),
			(operator_2, "Report Workstation", "10:00:00", "11:00:00", 180),
		):
			self._create_mock_submitted_entry(
				posting_date="2026-08-05",
				planned_start=f"2026-08-05 {start}",
				planned_end=f"2026-08-05 {end}",
				actual_start=f"2026-08-05 {start}",
				actual_end=f"2026-08-05 {end}",
				fg_qty=fg_qty,
				rejection_qty=0,
				operator=operator,
				workstation=workstation,
				shift_name=shift.name,
			)

		_, rows = execute({"from_date": "2026-08-05", "to_date": "2026-08-05"})

		self.assertEqual(len(rows), 4)
		self.assertEqual(sum(float(row["working_hours"]) for row in rows[:-1]), 24.0)
		overall = rows[-1]
		self.assertEqual(overall["date"], "Overall")
		self.assertEqual(overall["bold"], 1)
		# 8h shift counted once per operator: 2 operators x 8h, not once per row.
		self.assertEqual(float(overall["working_hours"]), 16.0)
		self.assertEqual(float(overall["total_strokes"]), 360.0)
		self.assertEqual(float(overall["production_time_hrs"]), 3.0)
		# Effective SPM: 360 strokes / 180 minutes.
		self.assertAlmostEqual(float(overall["spm"]), 2.0, places=6)

	def test_operator_daily_spm_report_sums_non_contiguous_entry_durations(self) -> None:
		from production_entry_app.production_entry_app.report.operator_daily_spm_report.operator_daily_spm_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-08-04", "1")
		self._create_mock_submitted_entry(
			posting_date="2026-08-04",
			planned_start="2026-08-04 08:00:00",
			planned_end="2026-08-04 09:00:00",
			actual_start="2026-08-04 08:00:00",
			actual_end="2026-08-04 09:00:00",
			fg_qty=100,
			rejection_qty=0,
			shift_name=shift.name,
		)
		self._create_mock_submitted_entry(
			posting_date="2026-08-04",
			planned_start="2026-08-04 16:00:00",
			planned_end="2026-08-04 17:00:00",
			actual_start="2026-08-04 16:00:00",
			actual_end="2026-08-04 17:00:00",
			fg_qty=100,
			rejection_qty=0,
			shift_name=shift.name,
		)

		_, rows = execute({"from_date": "2026-08-04", "to_date": "2026-08-04"})
		self.assertEqual(len(rows), 2)  # rows + Overall Row
		row = rows[0]
		# Sum per-entry durations and deduct planned losses where overlapped.
		# Only Shift Start Up (08:00-08:10) overlaps; JH Activity (10:00) is outside both entries.
		expected_production_time_hrs = 110 / 60
		derived_abs_tol = 1e-6
		self.assertAlmostEqual(
			float(row["production_time_hrs"]), expected_production_time_hrs, delta=derived_abs_tol
		)
		self.assertAlmostEqual(float(row["total_strokes"]), 200.0, places=3)
		expected_spm = 200 / (expected_production_time_hrs * 60)
		self.assertAlmostEqual(float(row["spm"]), expected_spm, delta=derived_abs_tol)

	def test_operator_daily_spm_report_uses_completed_shift_extension(self) -> None:
		from production_entry_app.production_entry_app.report.operator_daily_spm_report.operator_daily_spm_report import (
			execute,
		)

		shift = self._create_shift_for_label("2026-08-06", "1", clear_planned_losses=True)
		self._create_mock_submitted_entry(
			posting_date="2026-08-06",
			planned_start="2026-08-06 08:00:00",
			planned_end="2026-08-06 12:00:00",
			actual_start="2026-08-06 08:00:00",
			actual_end="2026-08-06 12:00:00",
			fg_qty=120,
			rejection_qty=0,
			shift_name=shift.name,
			complete_shift=False,
		)

		_, rows = execute({"from_date": "2026-08-06", "to_date": "2026-08-06"})
		self.assertEqual(rows, [])

		running_doc = frappe.get_doc("Shift", shift.name)
		running_doc.shift_duration = "10"
		running_doc.flags.ignore_links = True
		running_doc.save()
		frappe.db.set_value("Shift", shift.name, "status", "Completed", update_modified=False)

		_, rows = execute({"from_date": "2026-08-06", "to_date": "2026-08-06"})
		self.assertEqual(len(rows), 2)  # rows + Overall Row
		self.assertEqual(float(rows[0]["working_hours"]), 10.0)

	# ── BOM / FG Item filters: per-line attribution of joint entries (#264) ──

	def _create_mock_joint_lh_rh_quality_entry(self, day: str, *, is_rework: int = 0) -> frappe._dict:
		"""Joint LH/RH entry: LH BOM-A gross 100 with 10 Crack; RH BOM-B gross 100 with none."""
		shift = self._create_shift_for_label(day, "1")
		lh_item = _get_or_create_item("_Test FG Item For Reports LH")
		rh_item = _get_or_create_item("_Test FG Item For Reports RH")
		entry = self._create_mock_submitted_entry_with_breakup(
			posting_date=day,
			planned_start=f"{day} 08:00:00",
			planned_end=f"{day} 09:00:00",
			actual_start=f"{day} 08:00:00",
			actual_end=f"{day} 09:00:00",
			fg_qty=100,
			fg_item=lh_item,
			shift_name=shift.name,
			breakup_rows=[{"rejection_reason": "Crack", "qty": 10, "is_rework": is_rework}],
		)
		self._configure_mock_joint_entry(
			entry, operation=ensure_operation("Shearing"), lh_gross=100, rh_gross=100
		)
		suffix = frappe.generate_hash(length=8)
		bom_a, bom_b = f"BOM-A-{suffix}", f"BOM-B-{suffix}"
		frappe.db.set_value(
			"Stock Entry",
			entry.name,
			{
				"custom_pea_lh_bom": bom_a,
				"custom_pea_rh_bom": bom_b,
				"custom_pea_lh_rejection_qty": 0 if is_rework else 10,
				"custom_pea_rejection_qty": 10,
				"custom_pea_rework_qty": 10 if is_rework else 0,
				"fg_completed_qty": 200,
			},
			update_modified=False,
		)
		frappe.db.set_value(
			"Rejection Breakup", {"parent": entry.name}, "output_side", "LH", update_modified=False
		)
		frappe.db.set_value(
			"Stock Entry Detail",
			{"parent": entry.name, "item_code": lh_item},
			"custom_pea_joint_output_side",
			"LH",
			update_modified=False,
		)
		frappe.get_doc(
			{
				"doctype": "Stock Entry Detail",
				"parent": entry.name,
				"parenttype": "Stock Entry",
				"parentfield": "items",
				"item_code": rh_item,
				"qty": 100,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1,
				"t_warehouse": self.fg_warehouse,
				"is_finished_item": 1,
				"custom_pea_joint_output_side": "RH",
			}
		).insert(ignore_permissions=True)
		return frappe._dict(
			name=entry.name, day=day, bom_a=bom_a, bom_b=bom_b, lh_item=lh_item, rh_item=rh_item
		)

	def _joint_line_filter_cases(self, joint: frappe._dict) -> list[tuple[dict, float]]:
		"""(report filters, expected attributed quality qty): each filter picks one 100-gross line."""
		dates = {"from_date": joint.day, "to_date": joint.day}
		return [
			({**dates, "bom_no": joint.bom_b}, 0),
			({**dates, "bom_no": joint.bom_a}, 10),
			({**dates, "fg_item": joint.rh_item}, 0),
			({**dates, "fg_item": joint.lh_item}, 10),
		]

	def test_rejection_ppm_report_attributes_only_matching_joint_line(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_ppm_report.rejection_ppm_report import (
			execute,
		)

		joint = self._create_mock_joint_lh_rh_quality_entry("2093-03-01")
		for filters, rejection in self._joint_line_filter_cases(joint):
			with self.subTest(filters=filters):
				_, rows, _, _ = execute(filters)
				self.assertEqual(rows[0]["entries"], 1)
				self.assertEqual(flt(rows[0]["total_qty"]), 100.0)
				self.assertEqual(flt(rows[0]["rejection_qty"]), rejection)
				self.assertEqual(flt(rows[-1]["ppm"]), rejection / 100 * 1_000_000)

		# Without a BOM / FG Item filter the whole entry still counts.
		shift = frappe.db.get_value("Stock Entry", joint.name, "custom_pea_shift")
		_, rows, _, _ = execute({"from_date": joint.day, "to_date": joint.day, "custom_pea_shift": shift})
		self.assertEqual((flt(rows[0]["total_qty"]), flt(rows[0]["rejection_qty"])), (200.0, 10.0))

	def test_rework_ppm_report_attributes_only_matching_joint_line(self) -> None:
		from production_entry_app.production_entry_app.report.rework_ppm_report.rework_ppm_report import (
			execute,
		)

		joint = self._create_mock_joint_lh_rh_quality_entry("2093-03-02", is_rework=1)
		for filters, rework in self._joint_line_filter_cases(joint):
			with self.subTest(filters=filters):
				_, rows, _, _ = execute(filters)
				self.assertEqual(flt(rows[0]["total_qty"]), 100.0)
				self.assertEqual(flt(rows[0]["rework_qty"]), rework)
				self.assertEqual(flt(rows[-1]["ppm"]), rework / 100 * 1_000_000)

	def test_rejection_trend_report_attributes_only_matching_joint_line(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_trend_report.rejection_trend_report import (
			execute,
		)

		joint = self._create_mock_joint_lh_rh_quality_entry("2093-03-03")
		for filters, rejection in self._joint_line_filter_cases(joint):
			with self.subTest(filters=filters):
				_, rows, _, _ = execute(filters)
				self.assertEqual(flt(rows[0]["total_qty"]), 100.0)
				self.assertEqual(flt(rows[0]["rejection_qty"]), rejection)
				self.assertEqual(flt(rows[0]["ok_qty"]), 100.0 - rejection)
				self.assertEqual(flt(rows[-1]["rejection_rate_pct"]), rejection)

	def test_rework_trend_report_attributes_only_matching_joint_line(self) -> None:
		from production_entry_app.production_entry_app.report.rework_trend_report.rework_trend_report import (
			execute,
		)

		joint = self._create_mock_joint_lh_rh_quality_entry("2093-03-04", is_rework=1)
		for filters, rework in self._joint_line_filter_cases(joint):
			with self.subTest(filters=filters):
				_, rows, _, _ = execute(filters)
				self.assertEqual(flt(rows[0]["total_qty"]), 100.0)
				self.assertEqual(flt(rows[0]["rework_qty"]), rework)
				self.assertEqual(flt(rows[0]["non_rework_rejection_qty"]), 0.0)
				self.assertEqual(flt(rows[-1]["rework_rate_pct"]), rework)

	def _assert_pareto_lists_only_matching_line_reasons(self, execute, joint, qty_field: str) -> None:
		for filters, qty in self._joint_line_filter_cases(joint):
			with self.subTest(filters=filters):
				_, rows, _, _ = execute(filters)
				if not qty:
					self.assertEqual(rows, [])
					continue
				self.assertEqual(
					[(row["rejection_reason"], flt(row[qty_field]), row["entries"]) for row in rows],
					[("Crack", qty, 1)],
				)

	def test_rejection_pareto_report_attributes_only_matching_joint_line(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_pareto_report.rejection_pareto_report import (
			execute,
		)

		joint = self._create_mock_joint_lh_rh_quality_entry("2093-03-05")
		self._assert_pareto_lists_only_matching_line_reasons(execute, joint, "rejection_qty")

	def test_rework_pareto_report_attributes_only_matching_joint_line(self) -> None:
		from production_entry_app.production_entry_app.report.rework_pareto_report.rework_pareto_report import (
			execute,
		)

		joint = self._create_mock_joint_lh_rh_quality_entry("2093-03-06", is_rework=1)
		self._assert_pareto_lists_only_matching_line_reasons(execute, joint, "rework_qty")

	def _assert_matrix_lists_only_matching_line_reasons(self, execute, joint, total_field: str) -> None:
		for filters, qty in self._joint_line_filter_cases(joint):
			with self.subTest(filters=filters):
				_, rows, *_ = execute(filters)
				if not qty:
					self.assertEqual(rows, [])
					continue
				self.assertEqual(flt(rows[0][total_field]), qty)
				self.assertEqual(flt(rows[0]["reason_1"]), qty)
				self.assertEqual(flt(rows[-1][total_field]), qty)

	def test_workstation_rejection_reason_matrix_attributes_only_matching_joint_line(self) -> None:
		from production_entry_app.production_entry_app.report.workstation_rejection_reason_matrix.workstation_rejection_reason_matrix import (
			execute,
		)

		joint = self._create_mock_joint_lh_rh_quality_entry("2093-03-07")
		self._assert_matrix_lists_only_matching_line_reasons(execute, joint, "total_rejection_qty")

	def test_workstation_rework_reason_matrix_attributes_only_matching_joint_line(self) -> None:
		from production_entry_app.production_entry_app.report.workstation_rework_reason_matrix.workstation_rework_reason_matrix import (
			execute,
		)

		joint = self._create_mock_joint_lh_rh_quality_entry("2093-03-08", is_rework=1)
		self._assert_matrix_lists_only_matching_line_reasons(execute, joint, "total_rework_qty")

	def _assert_operator_report_attributes_matching_line(
		self, execute, joint, qty_field: str, rate_field: str
	) -> None:
		for filters, qty in self._joint_line_filter_cases(joint):
			with self.subTest(filters=filters):
				_, rows, *_ = execute(filters)
				self.assertEqual(flt(rows[0]["total_qty"]), 100.0)
				self.assertEqual(flt(rows[0][qty_field]), qty)
				self.assertEqual(rows[0]["top_3_reasons"], "Crack (10)" if qty else "")
				self.assertEqual(flt(rows[-1][rate_field]), qty)

	def test_operator_rejection_performance_attributes_only_matching_joint_line(self) -> None:
		from production_entry_app.production_entry_app.report.operator_rejection_performance.operator_rejection_performance import (
			execute,
		)

		joint = self._create_mock_joint_lh_rh_quality_entry("2093-03-09")
		self._assert_operator_report_attributes_matching_line(
			execute, joint, "rejection_qty", "rejection_rate_pct"
		)

	def test_operator_rework_performance_attributes_only_matching_joint_line(self) -> None:
		from production_entry_app.production_entry_app.report.operator_rework_performance.operator_rework_performance import (
			execute,
		)

		joint = self._create_mock_joint_lh_rh_quality_entry("2093-03-10", is_rework=1)
		self._assert_operator_report_attributes_matching_line(execute, joint, "rework_qty", "rework_rate_pct")

	def test_bom_filter_ignores_bom_fields_of_another_entry_mode(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_ppm_report.rejection_ppm_report import (
			execute,
		)

		joint = self._create_mock_joint_lh_rh_quality_entry("2093-03-11")
		stale_line_bom = f"BOM-STALE-LINE-{frappe.generate_hash(length=8)}"
		frappe.get_doc(
			{
				"doctype": "Joint Production Line",
				"name": frappe.generate_hash(length=10),
				"parent": joint.name,
				"parenttype": "Stock Entry",
				"parentfield": JOINT_PRODUCTION_LINES_FIELD,
				"idx": 1,
				"bom_no": stale_line_bom,
				"gross_qty": 5,
			}
		).db_insert()
		manufacture = self._create_mock_submitted_entry(
			posting_date=joint.day,
			planned_start=f"{joint.day} 10:00:00",
			planned_end=f"{joint.day} 11:00:00",
			actual_start=f"{joint.day} 10:00:00",
			actual_end=f"{joint.day} 11:00:00",
			fg_qty=50,
			rejection_qty=0,
			shift_name=frappe.db.get_value("Stock Entry", joint.name, "custom_pea_shift"),
		)
		stale_header_bom = f"BOM-STALE-HEADER-{frappe.generate_hash(length=8)}"
		frappe.db.set_value(
			"Stock Entry", manufacture.name, "custom_pea_lh_bom", stale_header_bom, update_modified=False
		)

		self.assertEqual(get_stock_entries_for_bom(joint.bom_a, filters={"docstatus": 1}), [joint.name])
		self.assertEqual(get_stock_entries_for_bom(stale_line_bom, filters={"docstatus": 1}), [])
		self.assertEqual(get_stock_entries_for_bom(stale_header_bom, filters={"docstatus": 1}), [])
		_, rows, _, _ = execute({"from_date": joint.day, "to_date": joint.day, "bom_no": stale_line_bom})
		self.assertEqual(rows, [])

	def test_bom_filter_reads_lh_rh_bom_only_for_line_less_joint_production(self) -> None:
		day = "2093-03-12"
		shift = self._create_shift_for_label(day, "1")
		suffix = frappe.generate_hash(length=8)
		stale_bom, legacy_bom = f"BOM-STALE-LH-{suffix}", f"BOM-LEGACY-LH-{suffix}"
		names = []
		for hour, lh_bom in ((8, stale_bom), (10, legacy_bom)):
			entry = self._create_mock_submitted_entry(
				posting_date=day,
				planned_start=f"{day} {hour:02d}:00:00",
				planned_end=f"{day} {hour + 1:02d}:00:00",
				actual_start=f"{day} {hour:02d}:00:00",
				actual_end=f"{day} {hour + 1:02d}:00:00",
				fg_qty=50,
				rejection_qty=0,
				shift_name=shift.name,
			)
			frappe.db.set_value(
				"Stock Entry",
				entry.name,
				{
					"purpose": "Repack",
					"stock_entry_type": JOINT_PRODUCTION_STOCK_ENTRY_TYPE,
					"custom_pea_lh_bom": lh_bom,
				},
				update_modified=False,
			)
			names.append(entry.name)
		with_lines, line_less = names
		frappe.get_doc(
			{
				"doctype": "Joint Production Line",
				"name": frappe.generate_hash(length=10),
				"parent": with_lines,
				"parenttype": "Stock Entry",
				"parentfield": JOINT_PRODUCTION_LINES_FIELD,
				"idx": 1,
				"bom_no": f"BOM-LINE-{suffix}",
				"gross_qty": 50,
			}
		).db_insert()

		self.assertEqual(get_stock_entries_for_bom(stale_bom, filters={"docstatus": 1}), [])
		self.assertEqual(get_stock_entries_for_bom(legacy_bom, filters={"docstatus": 1}), [line_less])
		self.assertEqual(
			get_stock_entries_for_bom(f"BOM-LINE-{suffix}", filters={"docstatus": 1}), [with_lines]
		)

	def _configure_mock_joint_entry(
		self,
		stock_entry: frappe.Document,
		*,
		operation: str,
		total_strokes: float = 41,
		lh_gross: float = 40,
		rh_gross: float = 41,
	) -> None:
		frappe.db.set_value(
			"Stock Entry",
			stock_entry.name,
			{
				"purpose": "Repack",
				"stock_entry_type": self.joint_repack_type,
				"custom_pea_operation": operation,
				"custom_pea_lh_gross_qty": lh_gross,
				"custom_pea_lh_rejection_qty": 0,
				"custom_pea_rh_gross_qty": rh_gross,
				"custom_pea_rh_rejection_qty": 0,
				"custom_pea_total_strokes": total_strokes,
				"fg_completed_qty": 0,
				"custom_pea_rejection_qty": 0,
			},
			update_modified=False,
		)
		stock_entry.reload()

	def _ensure_manufacture_operation_stock_entry_type(self, operation: str) -> None:
		ensure_operation(operation)
		if frappe.db.exists("Stock Entry Type", operation):
			return
		frappe.get_doc(
			{
				"doctype": "Stock Entry Type",
				"name": operation,
				"purpose": "Manufacture",
			}
		).insert(ignore_permissions=True)

	def test_fg_item_filter_cap_counts_only_entries_in_the_report_range(self) -> None:
		from production_entry_app.production_entry_app.report import report_utils
		from production_entry_app.production_entry_app.report.operator_efficiency_report.operator_efficiency_report import (
			execute,
		)

		for day in ("2026-06-05", "2026-06-06"):
			shift = self._create_shift_for_label(day, "1")
			self._create_mock_submitted_entry(
				posting_date=day,
				planned_start=f"{day} 08:00:00",
				planned_end=f"{day} 09:00:00",
				actual_start=f"{day} 08:00:00",
				actual_end=f"{day} 09:00:00",
				fg_qty=100,
				rejection_qty=0,
				shift_name=shift.name,
			)

		with patch.object(report_utils, "_MAX_FG_ITEM_PARENT_MATCHES", 1):
			_, rows = execute({"from_date": "2026-06-05", "to_date": "2026-06-05", "fg_item": self.fg_item})
			self.assertEqual(float(rows[0]["total_units"]), 100.0)
			with self.assertRaises(frappe.ValidationError):
				execute({"from_date": "2026-06-05", "to_date": "2026-06-06", "fg_item": self.fg_item})

	def test_spm_reports_agree_when_stored_production_time_is_zero(self) -> None:
		from production_entry_app.production_entry_app.report.daily_strokes_spm_monitor.daily_strokes_spm_monitor import (
			execute as monitor_execute,
		)
		from production_entry_app.production_entry_app.report.operator_daily_spm_report.operator_daily_spm_report import (
			execute as operator_execute,
		)

		shift = self._create_shift_for_label("2026-06-07", "1")
		entry = self._create_mock_submitted_entry(
			posting_date="2026-06-07",
			planned_start="2026-06-07 08:00:00",
			planned_end="2026-06-07 09:00:00",
			actual_start="2026-06-07 08:00:00",
			actual_end="2026-06-07 09:00:00",
			fg_qty=100,
			rejection_qty=0,
			shift_name=shift.name,
		)
		frappe.db.set_value(
			"Stock Entry",
			entry.name,
			{"custom_pea_production_time_mins": 0, "custom_pea_actual_duration_mins": 60},
			update_modified=False,
		)
		filters = {"from_date": "2026-06-07", "to_date": "2026-06-07"}

		_, monitor_rows, *_ = monitor_execute(filters)
		_, operator_rows = operator_execute(filters)

		self.assertEqual(float(monitor_rows[0]["prod_time_hrs"]), 0.0)
		self.assertEqual(float(operator_rows[0]["production_time_hrs"]), 0.0)

	def test_reason_matrix_columns_stay_distinct_for_colliding_and_non_ascii_reasons(self) -> None:
		from production_entry_app.production_entry_app.report.workstation_rejection_reason_matrix.workstation_rejection_reason_matrix import (
			execute,
		)

		shift = self._create_shift_for_label("2026-06-08", "1")
		reasons = {"Dent / Scratch": 5, "Dent-Scratch": 4, "डेंट": 3, "खरोंच": 2}
		for index, (reason, qty) in enumerate(reasons.items()):
			frappe.get_doc({"doctype": "Rejection Reason", "rejection_reason_name": reason}).insert(
				ignore_if_duplicate=True
			)
			self._create_mock_submitted_entry_with_breakup(
				posting_date="2026-06-08",
				planned_start=f"2026-06-08 {8 + index:02d}:00:00",
				planned_end=f"2026-06-08 {9 + index:02d}:00:00",
				actual_start=f"2026-06-08 {8 + index:02d}:00:00",
				actual_end=f"2026-06-08 {9 + index:02d}:00:00",
				fg_qty=100,
				shift_name=shift.name,
				breakup_rows=[{"rejection_reason": reason, "qty": qty}],
			)

		columns, rows, *_ = execute({"from_date": "2026-06-08", "to_date": "2026-06-08"})

		reason_columns = {column["label"]: column["fieldname"] for column in columns[3:]}
		self.assertEqual(set(reason_columns), set(reasons))
		self.assertEqual(len(set(reason_columns.values())), len(reasons))
		row = rows[0]
		for reason, qty in reasons.items():
			self.assertEqual(float(row[reason_columns[reason]]), float(qty))
		self.assertEqual(float(row["total_rejection_qty"]), float(sum(reasons.values())))

	def test_reason_matrix_workstation_filter_excludes_other_workstations(self) -> None:
		from production_entry_app.production_entry_app.report.workstation_rejection_reason_matrix.workstation_rejection_reason_matrix import (
			execute,
		)

		workstation_2 = "Report Workstation 3"
		if not frappe.db.exists("Workstation", workstation_2):
			frappe.get_doc(
				{
					"doctype": "Workstation",
					"workstation_name": workstation_2,
					"production_capacity": 1,
					"hour_rate": 100,
					"custom_pea_standard_spm": 2,
				}
			).insert(ignore_permissions=True)
		shift = self._create_shift_for_label("2026-06-09", "1")
		for index, (workstation, reason) in enumerate(
			(("Report Workstation", "Crack"), (workstation_2, "Burr"))
		):
			self._create_mock_submitted_entry_with_breakup(
				posting_date="2026-06-09",
				planned_start=f"2026-06-09 {8 + 2 * index:02d}:00:00",
				planned_end=f"2026-06-09 {9 + 2 * index:02d}:00:00",
				actual_start=f"2026-06-09 {8 + 2 * index:02d}:00:00",
				actual_end=f"2026-06-09 {9 + 2 * index:02d}:00:00",
				fg_qty=100,
				workstation=workstation,
				shift_name=shift.name,
				breakup_rows=[{"rejection_reason": reason, "qty": 4}],
			)

		columns, rows, *_ = execute(
			{"from_date": "2026-06-09", "to_date": "2026-06-09", "custom_pea_workstation": workstation_2}
		)

		self.assertEqual([row["workstation"] for row in rows[:-1]], [workstation_2])
		self.assertEqual([column["label"] for column in columns[3:]], ["Burr"])

	def test_ppm_report_skips_entries_without_production_date(self) -> None:
		from production_entry_app.production_entry_app.report.rejection_ppm_report.rejection_ppm_report import (
			_get_rows,
		)

		entry_rows = [[{"name": "STE-X", "posting_date": "2026-06-30", "fg_completed_qty": 100}]]
		with (
			patch(
				"production_entry_app.production_entry_app.report.report_utils.iter_stock_entries_in_chunks",
				return_value=entry_rows,
			),
			patch(
				"production_entry_app.production_entry_app.report.report_utils.get_parent_quantity_metrics",
				return_value={},
			),
		):
			rows = _get_rows({"from_date": "2026-06-30", "to_date": "2026-06-30"})

		self.assertEqual(rows, [])

	def _create_mock_submitted_entry(
		self,
		posting_date: str,
		planned_start: str,
		planned_end: str,
		actual_start: str,
		actual_end: str,
		fg_qty: float,
		rejection_qty: float,
		total_strokes: float | None = None,
		standard_spm: float = 2,
		fg_item: str | None = None,
		operator: str | None = "Report Operator",
		workstation: str | None = "Report Workstation",
		shift_name: str | None = None,
		unplanned_losses: list[dict] | None = None,
		complete_shift: bool = True,
		stock_entry_type: str | None = None,
	):
		entry_fg_item = fg_item or self.fg_item
		# Shift-based validate requires operator/workstation on save. Tests that assert
		# report "Unassigned" buckets clear those fields after save via db.set_value.
		clear_operator = shift_name and operator == ""
		clear_workstation = shift_name and workstation == ""
		save_operator = "Report Operator" if clear_operator else operator
		save_workstation = "Report Workstation" if clear_workstation else workstation
		stock_entry = _create_manufacture_stock_entry(
			company=self.company,
			fg_item=entry_fg_item,
			rm_item=self.rm_item,
			fg_qty=fg_qty,
			rm_qty=fg_qty,
			custom_pea_rejection_qty=rejection_qty,
			fg_warehouse=self.fg_warehouse,
			rm_warehouse=self.rm_warehouse,
		)
		stock_entry.custom_pea_operator = save_operator
		stock_entry.custom_pea_workstation = save_workstation
		stock_entry.custom_pea_shift = shift_name
		stock_entry.custom_pea_standard_spm = standard_spm
		stock_entry.custom_pea_total_strokes = fg_qty if total_strokes is None else total_strokes
		stock_entry.custom_pea_planned_start_date = planned_start
		stock_entry.custom_pea_planned_end_date = planned_end
		stock_entry.custom_pea_actual_start_date = actual_start
		stock_entry.custom_pea_actual_end_date = actual_end
		stock_entry.posting_date = posting_date
		stock_entry.posting_time = "09:00:00"

		if rejection_qty > 0:
			_append_rejection_breakup_rows(
				stock_entry,
				[{"rejection_reason": "Burr", "qty": rejection_qty, "remark": "Report test"}],
			)
		for row in unplanned_losses or []:
			stock_entry.append(
				"custom_pea_unplanned_losses",
				{
					"downtime_reason": row.get("downtime_reason"),
					"start_time": row.get("start_time"),
					"end_time": row.get("end_time"),
					"remark": row.get("remark"),
					"shift": shift_name,
				},
			)

		self._save_with_deadlock_retry(stock_entry)
		frappe.db.set_value(
			"Stock Entry", stock_entry.name, "posting_date", posting_date, update_modified=False
		)
		if stock_entry_type:
			frappe.db.set_value(
				"Stock Entry",
				stock_entry.name,
				"stock_entry_type",
				stock_entry_type,
				update_modified=False,
			)
		clear_values: dict[str, str] = {}
		if clear_operator:
			clear_values["custom_pea_operator"] = ""
		if clear_workstation:
			clear_values["custom_pea_workstation"] = ""
		if clear_values:
			frappe.db.set_value("Stock Entry", stock_entry.name, clear_values, update_modified=False)
		# Intentionally mark submitted in DB for report isolation; these tests
		# validate query/report logic, not full stock-entry submit side effects.
		frappe.db.set_value("Stock Entry", stock_entry.name, "docstatus", 1, update_modified=False)
		if shift_name and complete_shift:
			frappe.db.set_value("Shift", shift_name, "status", "Completed", update_modified=False)
		stock_entry.reload()
		return stock_entry

	def _create_mock_submitted_entry_with_breakup(
		self,
		*,
		posting_date: str,
		planned_start: str,
		planned_end: str,
		actual_start: str,
		actual_end: str,
		fg_qty: float,
		breakup_rows: list[dict],
		fg_item: str | None = None,
		operator: str | None = "Report Operator",
		workstation: str | None = "Report Workstation",
		shift_name: str | None = None,
		complete_shift: bool = True,
	):
		rejection_qty = sum(float(row.get("qty") or 0) for row in breakup_rows)
		stock_entry = _create_manufacture_stock_entry(
			company=self.company,
			fg_item=fg_item or self.fg_item,
			rm_item=self.rm_item,
			fg_qty=fg_qty,
			rm_qty=fg_qty,
			custom_pea_rejection_qty=rejection_qty,
			fg_warehouse=self.fg_warehouse,
			rm_warehouse=self.rm_warehouse,
		)
		stock_entry.custom_pea_operator = operator
		stock_entry.custom_pea_workstation = workstation
		stock_entry.custom_pea_shift = shift_name
		stock_entry.custom_pea_standard_spm = 2
		stock_entry.custom_pea_total_strokes = fg_qty
		stock_entry.custom_pea_planned_start_date = planned_start
		stock_entry.custom_pea_planned_end_date = planned_end
		stock_entry.custom_pea_actual_start_date = actual_start
		stock_entry.custom_pea_actual_end_date = actual_end
		stock_entry.posting_date = posting_date
		stock_entry.posting_time = "09:00:00"
		_append_rejection_breakup_rows(stock_entry, breakup_rows)
		self._save_with_deadlock_retry(stock_entry)
		frappe.db.set_value(
			"Stock Entry", stock_entry.name, "posting_date", posting_date, update_modified=False
		)
		# Intentionally mark submitted in DB for report isolation; these tests
		# validate query/report logic, not full stock-entry submit side effects.
		frappe.db.set_value("Stock Entry", stock_entry.name, "docstatus", 1, update_modified=False)
		if shift_name and complete_shift:
			frappe.db.set_value("Shift", shift_name, "status", "Completed", update_modified=False)
		stock_entry.reload()
		return stock_entry

	def _save_with_deadlock_retry(self, stock_entry: frappe.Document) -> None:
		for attempt in range(5):
			try:
				stock_entry.save()
				return
			except frappe.QueryDeadlockError:
				if attempt == 4:
					raise
				frappe.db.rollback()
				# Deadlock retries need a tiny backoff to avoid immediate lock contention.
				time.sleep(0.1)

	def _create_shift_for_label(
		self,
		shift_date: str,
		shift_label: str,
		clear_planned_losses: bool = False,
		department: str = "Test Department",
		planned_start_time: str | None = None,
	) -> frappe.Document:
		from production_entry_app.production_entry_app.utils.test_bootstrap import ensure_department

		department = ensure_department(department)
		for existing_name in frappe.get_all(
			"Shift",
			filters={"department": department, "shift_date": shift_date, "shift_label": shift_label},
			pluck="name",
		):
			frappe.delete_doc("Shift", existing_name, force=True, ignore_permissions=True)
		shift = frappe.get_doc(
			{
				"doctype": "Shift",
				"company": self.company,
				"department": department,
				"shift_label": shift_label,
				"shift_duration": "8",
				"shift_date": shift_date,
				"planned_start_time": planned_start_time
				or ("08:00:00" if shift_label == "1" else "16:00:00"),
				"rejection_warehouse": self.rejection_warehouse,
			}
		).insert(ignore_permissions=True)
		if clear_planned_losses:
			frappe.db.delete("Loss Entry", {"parenttype": "Shift", "parent": shift.name})
		# Report tests link Stock Entries to these shifts; keep them Running so
		# stock-entry validation matches production constraints.
		frappe.db.set_value("Shift", shift.name, "status", "Running", update_modified=False)
		shift.reload()
		return shift

	def _ensure_oee_alt_workstation(self) -> str:
		workstation = "Report Workstation OEE Alt"
		if not frappe.db.exists("Workstation", workstation):
			frappe.get_doc(
				{
					"doctype": "Workstation",
					"workstation_name": workstation,
					"production_capacity": 1,
					"hour_rate": 100,
					"custom_pea_standard_spm": 2,
				}
			).insert(ignore_permissions=True)
		return workstation

	def _create_downtime_entry(
		self,
		*,
		workstation: str,
		from_time: str,
		to_time: str,
		shift_name: str | None,
		downtime_reason: str = "00",
	) -> str:
		from production_entry_app.production_entry_app.utils.downtime_reason_seed import (
			ensure_downtime_reason,
		)

		ensure_downtime_reason(downtime_reason)
		operator = frappe.db.get_value("Employee", {"employee_number": "REPORT-EMP"}, "name")
		if not operator:
			operator = (
				frappe.get_doc(
					{
						"doctype": "Employee",
						"first_name": "Report",
						"last_name": "E2E",
						"gender": "Female",
						"date_of_birth": "1990-01-01",
						"date_of_joining": "2020-01-01",
						"company": self.company,
						"status": "Active",
						"employee_number": "REPORT-EMP",
					}
				)
				.insert(ignore_permissions=True)
				.name
			)
		payload = {
			"doctype": "Downtime Entry",
			"workstation": workstation,
			"operator": operator,
			"from_time": from_time,
			"to_time": to_time,
			"custom_pea_downtime_reason": downtime_reason,
		}
		if shift_name:
			payload["custom_pea_shift"] = shift_name
		doc = frappe.get_doc(payload)
		# Report fixtures seed overlap data directly, like the db_insert'ed mock production entries.
		doc.flags.ignore_validate = True
		return doc.insert(ignore_permissions=True).name


def _ensure_user_with_exact_roles(email: str, roles: tuple[str, ...]) -> None:
	for role in roles:
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role}).insert(ignore_permissions=True)
	if frappe.db.exists("User", email):
		user = frappe.get_doc("User", email)
	else:
		user = frappe.new_doc("User")
		user.email = email
		user.first_name = email.split("@", 1)[0]
		user.user_type = "System User"
	user.set("roles", [])
	for role in roles:
		user.append("roles", {"role": role})
	save_test_user(user)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit - role changes must be visible to permission checks
	frappe.clear_cache(user=email)
