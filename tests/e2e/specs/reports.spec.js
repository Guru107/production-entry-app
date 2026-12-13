const { test, expect } = require("@playwright/test");
const { addDays, bootstrapE2E, cleanupE2E, DOWNTIME_REASON } = require("../fixtures/test-data");
const { ReportsPage } = require("../pages/reports-page");
const { ShiftPage } = require("../pages/shift-page");
const { StockEntryPage } = require("../pages/stock-entry-page");
const { getDoc, callFrappeMethod } = require("../fixtures/frappe");
const { registerE2ELifecycle } = require("../fixtures/lifecycle");
const { deleteUserIfExists, ensureUser, loginAs } = require("../fixtures/users");

const ADMIN_USERNAME = process.env.PLAYWRIGHT_USERNAME || "Administrator";
const ADMIN_PASSWORD = process.env.PLAYWRIGHT_PASSWORD || "123";
const TEST_PASSWORD = process.env.PLAYWRIGHT_TEST_USER_PASSWORD || "E2eT3st!Pass#2026";

// The Overall Row label must be bold plain text: no link (Link columns) and not blank (Date columns).
async function expectBoldOverallLabel(page, reportsPage) {
	const rows = await reportsPage.getRows();
	expect(rows.length).toBeGreaterThan(1);
	const overallRow = page
		.locator(".dt-row", { has: page.locator("b", { hasText: "Overall" }) })
		.last();
	await expect(overallRow).toBeVisible();
	await expect(overallRow.locator("a")).toHaveCount(0);
	return overallRow;
}

async function expectChart(page, reportsPage, labels, values) {
	await expect(page.locator(".chart-wrapper svg").first()).toBeVisible();
	expect(await reportsPage.getChartLabels()).toEqual(labels);
	if (values) {
		expect(await reportsPage.getChartValues()).toEqual(values);
	}
}

async function setupFreshContext(page, prefix) {
	await cleanupE2E(page, prefix);
	return await bootstrapE2E(page, prefix);
}

async function seedRawMaterialForPostingDate(page, ctx, postingDate) {
	if (postingDate >= ctx.shift_date) {
		return;
	}
	const receipt = await callFrappeMethod(page, "frappe.client.insert", {
		doc: JSON.stringify({
			doctype: "Stock Entry",
			company: ctx.company,
			purpose: "Material Receipt",
			stock_entry_type: "Material Receipt",
			set_posting_time: 1,
			posting_date: postingDate,
			posting_time: "08:00:00",
			items: [
				{
					item_code: ctx.rm_item,
					qty: 1000,
					t_warehouse: ctx.wip_warehouse,
					basic_rate: 1,
				},
			],
		}),
	});
	await callFrappeMethod(page, "frappe.client.submit", { doc: JSON.stringify(receipt) });
}

async function createSubmittedStockEntryForReports(
	page,
	ctx,
	rejectionQty = 0,
	unplannedLossRows = [],
	breakupRows = null,
	timeWindow = {}
) {
	const stockEntryPage = new StockEntryPage(page);
	const actualStart = timeWindow.actualStart || `${ctx.shift_date} 08:00:00`;
	const actualEnd = timeWindow.actualEnd || `${ctx.shift_date} 09:00:00`;
	const plannedStart = timeWindow.plannedStart || actualStart;
	const plannedEnd = timeWindow.plannedEnd || actualEnd;
	const postingDate = timeWindow.postingDate || ctx.shift_date;
	await stockEntryPage.openNew();
	await stockEntryPage.setManufactureFields(ctx, {
		fgQty: 100,
		rejectionQty,
		actualStart,
		actualEnd,
		plannedStart,
		plannedEnd,
		postingDate,
	});
	await page.evaluate(async (targetPostingDate) => {
		await cur_frm.set_value("posting_date", targetPostingDate);
		await cur_frm.set_value("posting_time", "09:00:00");
	}, postingDate);
	await seedRawMaterialForPostingDate(page, ctx, postingDate);
	await stockEntryPage.fetchItems();
	for (const row of unplannedLossRows) {
		await stockEntryPage.addUnplannedLossRow(row);
	}
	if (Array.isArray(breakupRows) && breakupRows.length) {
		await stockEntryPage.setRejectionBreakupRows(breakupRows);
	} else if (rejectionQty > 0) {
		await stockEntryPage.setRejectionBreakupRows([
			{ rejection_reason: "Burr", qty: rejectionQty },
		]);
	}
	await stockEntryPage.saveDraft();
	const name = await page.evaluate(() => window.cur_frm?.doc?.name);
	const doc = await getDoc(page, "Stock Entry", name);
	await callFrappeMethod(page, "frappe.client.submit", { doc: JSON.stringify(doc) });
	const shift = await getDoc(page, "Shift", ctx.shift_name);
	if (shift.status !== "Completed") {
		const shiftPage = new ShiftPage(page);
		await shiftPage.open(ctx.shift_name);
		await shiftPage.endShift();
	}
	return { name, posting_date: doc.posting_date, production_date: ctx.shift_date };
}

test.describe("Production reports", () => {
	const lifecycle = registerE2ELifecycle(test);

	test("@regression System Manager can open the native Stock Ledger report", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());
		const reportsPage = new ReportsPage(page);

		await reportsPage.open("Stock Ledger");
		await reportsPage.setFilterByFieldname("company", ctx.company);
		await reportsPage.runWithDateRange(ctx.shift_date, ctx.shift_date);

		await reportsPage.waitForRows(1);
		const rows = await reportsPage.getRows();
		expect(rows.length).toBeGreaterThan(0);
	});

	test("@smoke OEE report shows day-workstation aggregate row", async ({ page }) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		const seeded = await createSubmittedStockEntryForReports(
			page,
			ctx,
			0,
			[{ downtime_reason: "00", start_time: "11:00:00", end_time: "13:00:00" }],
			null,
			{
				actualEnd: `${ctx.shift_date} 13:00:00`,
				plannedEnd: `${ctx.shift_date} 13:00:00`,
			}
		);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Production OEE Report");
		await reportsPage.runWithDateRange(seeded.production_date, seeded.production_date);
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);

		const rows = await reportsPage.getRows();
		const seededRow = rows.find(
			(row) =>
				String(row.day || "").includes(seeded.production_date) &&
				row.workstation === ctx.workstation
		);
		expect(Boolean(seededRow)).toBeTruthy();
		expect(Number(seededRow.total_strokes || 0)).toBeGreaterThan(0);
		expect(Number(seededRow.total_loss_time || 0)).toBe(2);
		expect(seededRow).not.toHaveProperty("reason_00_1st");
		let labels = await reportsPage.getColumnLabels();
		expect(labels.filter((label) => label.includes("OEE"))).toEqual(["Avg. OEE", "OEE %"]);
		expect(seededRow).toHaveProperty("oee_mult_pct");
		expect(seededRow).toHaveProperty("oee_avg_pct");
		await expectChart(
			page,
			reportsPage,
			[seeded.production_date],
			["availability_pct", "productivity_pct", "quality_pct", "oee_mult_pct"].map(
				(field) => [expect.closeTo(seededRow[field], 3)]
			)
		);

		// The Overall Row closes the report; with one Workstation filtered it matches that row.
		const overallRow = rows[rows.length - 1];
		expect(overallRow.day).toBe("Overall");
		expect(Number(overallRow.total_strokes)).toBe(Number(seededRow.total_strokes));
		expect(Number(overallRow.oee_mult_pct)).toBeCloseTo(Number(seededRow.oee_mult_pct), 6);
		// The label shows as bold text, not a blank Date cell.
		await expect(page.locator(".dt-row b", { hasText: "Overall" }).last()).toBeVisible();

		await reportsPage.setFilterByFieldname("downtime_reason", ["00"]);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);
		labels = await reportsPage.getColumnLabels();
		expect(labels).toContain("1st Shift Other");
		expect(labels).toContain("2nd Shift Other");
		const breakdownRows = await reportsPage.getRows();
		const breakdownRow = breakdownRows.find(
			(row) =>
				String(row.day || "").includes(seeded.production_date) &&
				row.workstation === ctx.workstation
		);
		expect(Boolean(breakdownRow)).toBeTruthy();
		expect(Number(breakdownRow.reason_00_1st || 0)).toBe(2);
		expect(Number(breakdownRow.reason_00_2nd || 0)).toBe(0);
		expect(Number(breakdownRow.total_loss_time || 0)).toBe(2);
	});

	test("@regression OEE quality counts rework as rejected output", async ({ page }) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());
		const seeded = await createSubmittedStockEntryForReports(
			page,
			ctx,
			5,
			[],
			[{ rejection_reason: "Burr", qty: 5, is_rework: 1 }]
		);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Production OEE Report");
		await reportsPage.runWithDateRange(seeded.production_date, seeded.production_date);
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);

		const rows = await reportsPage.getRows();
		const seededRow = rows.find(
			(row) =>
				String(row.day || "").includes(seeded.production_date) &&
				row.workstation === ctx.workstation
		);
		expect(Boolean(seededRow)).toBeTruthy();
		expect(Number(seededRow.rejection)).toBe(5);
		expect(Number(seededRow.quality_pct)).toBe(95);
	});

	test("@regression date-driven reports use Completed Shift date instead of Posting Date", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		await createSubmittedStockEntryForReports(
			page,
			ctx,
			5,
			[],
			[
				{ rejection_reason: "Burr", qty: 2, is_rework: 0 },
				{ rejection_reason: "Crack", qty: 3, is_rework: 1 },
			],
			{ postingDate: addDays(ctx.shift_date, -1) }
		);

		const reportsPage = new ReportsPage(page);
		for (const reportName of [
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
		]) {
			await test.step(reportName, async () => {
				await reportsPage.open(reportName);
				await reportsPage.runWithDateRange(ctx.shift_date, ctx.shift_date);
				await reportsPage.waitForRows(1);
			});
		}
	});

	test("@regression OEE report keeps source-controlled non-prepared mode", async ({ page }) => {
		const prefix = lifecycle.getPrefix();
		await setupFreshContext(page, prefix);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Production OEE Report", { ignorePreparedReport: false });
		await reportsPage.clickRefresh();
		const runtimeState = await reportsPage.getRuntimeState();
		expect(runtimeState.reportName).toBe("Production OEE Report");
		expect(runtimeState.preparedReport).toBe(0);
		expect(runtimeState.ignorePreparedReport).toBe(false);
		expect(new URL(runtimeState.href).searchParams.has("ignore_prepared_report")).toBe(false);
	});

	test("@regression OEE report derives availability from shift and removes avl-hours filter", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		const seeded = await createSubmittedStockEntryForReports(page, ctx, 0);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Production OEE Report");
		await reportsPage.runWithDateRange(seeded.production_date, seeded.production_date);
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);
		const filters = await reportsPage.getFilterValues();
		expect(Object.prototype.hasOwnProperty.call(filters, "avl_hours_per_day")).toBeFalsy();

		const rows = await reportsPage.getRows();
		const row = rows.find((item) => item.workstation === ctx.workstation);
		expect(Boolean(row)).toBeTruthy();
		expect(Number(row.total_strokes || 0)).toBeGreaterThan(0);
		expect(row.avl_time_hrs).toBeDefined();
	});

	test("@regression OEE report counts uncovered Downtime Entry hours as Machine Downtime", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		await callFrappeMethod(
			page,
			"production_entry_app.production_entry_app.e2e_api.create_e2e_downtime_entry",
			{
				prefix,
				from_time: "11:00:00",
				to_time: "13:00:00",
				downtime_reason: "00",
			}
		);
		const seeded = await createSubmittedStockEntryForReports(page, ctx, 0);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Production OEE Report");
		await reportsPage.runWithDateRange(seeded.production_date, seeded.production_date);
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);
		const rows = await reportsPage.getRows();
		const seededRow = rows.find((row) => row.workstation === ctx.workstation);
		expect(Boolean(seededRow)).toBeTruthy();
		expect(seededRow).not.toHaveProperty("reason_00_1st");
		expect(Number(seededRow.machine_downtime || 0)).toBe(2);
		expect(Number(seededRow.total_loss_time || 0)).toBe(2);
	});

	test("@regression Operator report honors operator and shift filters", async ({ page }) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		const seeded = await createSubmittedStockEntryForReports(page, ctx, 0);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Operator Efficiency Report");
		await reportsPage.runWithDateRange(seeded.production_date, seeded.production_date);
		await reportsPage.setFilterByFieldname("custom_pea_operator", ctx.operator);
		await reportsPage.setFilterByFieldname("custom_pea_shift", ctx.shift_name);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);

		const filters = await reportsPage.getFilterValues();
		expect(filters.custom_pea_operator).toBe(ctx.operator);
		expect(filters.custom_pea_shift).toBe(ctx.shift_name);

		const rows = await reportsPage.getRows();
		expect(rows.some((row) => row.operator === ctx.operator)).toBeTruthy();
	});

	test("@regression Operator Daily SPM report loads grouped operator-workstation rows", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		await createSubmittedStockEntryForReports(page, ctx, 0, [
			{
				downtime_reason: DOWNTIME_REASON.SETUP,
				start_time: "08:00:00",
				end_time: "08:30:00",
			},
		]);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Operator Daily SPM Report");
		await reportsPage.runWithDateRange(ctx.shift_date, ctx.shift_date);
		await reportsPage.setFilterByFieldname("custom_pea_operator", ctx.operator);
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.setFilterByFieldname("custom_pea_shift", ctx.shift_name);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);

		const rows = await reportsPage.getRows();
		const row = rows.find(
			(item) => item.operator === ctx.operator && item.workstation === ctx.workstation
		);
		expect(Boolean(row)).toBeTruthy();
		expect(Number(row.total_strokes || 0)).toBeGreaterThan(0);
		expect(Number(row.working_hours || 0)).toBeGreaterThan(0);
		expect(Number(row.spm || 0)).toBeGreaterThan(0);
		await expectBoldOverallLabel(page, reportsPage);
	});

	test("@regression Workstation report honors workstation and shift filters", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		const seeded = await createSubmittedStockEntryForReports(page, ctx, 0);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Workstation Efficiency Report");
		await reportsPage.runWithDateRange(seeded.production_date, seeded.production_date);
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.setFilterByFieldname("custom_pea_shift", ctx.shift_name);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);

		const filters = await reportsPage.getFilterValues();
		expect(filters.custom_pea_workstation).toBe(ctx.workstation);
		expect(filters.custom_pea_shift).toBe(ctx.shift_name);

		const rows = await reportsPage.getRows();
		expect(rows.some((row) => row.workstation === ctx.workstation)).toBeTruthy();
		await expectChart(page, reportsPage, [ctx.workstation]);
	});

	test("@regression Die Tool report honors item filter and shows maintenance columns", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		await createSubmittedStockEntryForReports(page, ctx, 0);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Die Tool Stroke and Maintenance Report");
		await reportsPage.setFilterByFieldname("item_code", ctx.fg_item);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);

		const filters = await reportsPage.getFilterValues();
		expect(filters.item_code).toBe(ctx.fg_item);

		const rows = await reportsPage.getRows();
		const filteredRow = rows.find((row) => row.die_tool_item === ctx.fg_item);
		expect(Boolean(filteredRow)).toBeTruthy();
		expect(filteredRow.utilization_pct).toBeDefined();
		expect(filteredRow.maintenance_due).toBeDefined();
		expect(filteredRow.maintenance_count).toBeDefined();

		// The Maintenance Due count on the Overall Row is a number, not a checkbox.
		const overallRow = await expectBoldOverallLabel(page, reportsPage);
		await expect(overallRow.locator("input[type=checkbox]")).toHaveCount(0);
	});

	test("@regression Rejection Pareto report loads and renders chart with grouped reasons", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		const seeded = await createSubmittedStockEntryForReports(
			page,
			ctx,
			8,
			[],
			[
				{ rejection_reason: "Crack", qty: 5 },
				{ rejection_reason: "Burr", qty: 3 },
			]
		);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Rejection Pareto Report");
		await reportsPage.runWithDateRange(seeded.production_date, seeded.production_date);
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);

		const rows = await reportsPage.getRows();
		expect(rows.length).toBeGreaterThan(0);
		expect(rows.some((row) => row.rejection_reason === "Crack")).toBeTruthy();
		expect(await reportsPage.hasChart()).toBeTruthy();
		// Bars are share %, so they stay on the same 0-100 axis as the cumulative % line.
		const chartValues = await reportsPage.getChartValues();
		expect(chartValues[0]).toEqual([62.5, 37.5]);
		expect(chartValues[1]).toEqual([62.5, 100]);
	});

	test("@regression Rejection Trend report supports daily and monthly grain", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);

		await createSubmittedStockEntryForReports(page, ctx, 10, [], null, {
			actualStart: `${ctx.shift_date} 08:00:00`,
			actualEnd: `${ctx.shift_date} 09:00:00`,
		});
		await createSubmittedStockEntryForReports(page, ctx, 6, [], null, {
			actualStart: `${ctx.shift_date} 09:00:00`,
			actualEnd: `${ctx.shift_date} 10:00:00`,
		});

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Rejection Trend Report");
		await reportsPage.runWithDateRange(ctx.shift_date, ctx.shift_date);
		await reportsPage.setFilterByFieldname("time_grain", "Daily");
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);
		const dailyRows = await reportsPage.getRows();
		expect(dailyRows.length).toBeGreaterThan(0);
		expect(await reportsPage.hasChart()).toBeTruthy();

		await reportsPage.setFilterByFieldname("time_grain", "Monthly");
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);
		const monthlyFilters = await reportsPage.getFilterValues();
		expect(monthlyFilters.time_grain).toBe("Monthly");
		const monthlyRows = await reportsPage.getRows();
		expect(monthlyRows.length).toBeGreaterThan(0);
	});

	test("@regression Workstation rejection matrix renders dynamic reason columns", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		const seeded = await createSubmittedStockEntryForReports(
			page,
			ctx,
			9,
			[],
			[
				{ rejection_reason: "Crack", qty: 6 },
				{ rejection_reason: "Burr", qty: 3 },
			]
		);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Workstation Rejection Reason Matrix");
		await reportsPage.runWithDateRange(seeded.production_date, seeded.production_date);
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.setFilterByFieldname("top_n_reasons", 2);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);

		const rows = await reportsPage.getRows();
		expect(rows.some((row) => row.workstation === ctx.workstation)).toBeTruthy();
		const labels = await reportsPage.getColumnLabels();
		expect(labels).toContain("Crack");
		await expectChart(page, reportsPage, [ctx.workstation], [[6], [3]]);
	});

	test("@regression Operator rejection report shows top reasons and rates", async ({ page }) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		const seeded = await createSubmittedStockEntryForReports(
			page,
			ctx,
			8,
			[],
			[
				{ rejection_reason: "Crack", qty: 6 },
				{ rejection_reason: "Burr", qty: 2 },
			]
		);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Operator Rejection Performance");
		await reportsPage.runWithDateRange(seeded.production_date, seeded.production_date);
		await reportsPage.setFilterByFieldname("custom_pea_operator", ctx.operator);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);

		const rows = await reportsPage.getRows();
		const row = rows.find((item) => item.operator === ctx.operator);
		expect(Boolean(row)).toBeTruthy();
		expect(Number(row.rejection_rate_pct || 0)).toBeGreaterThan(0);
		expect(String(row.top_3_reasons || "")).toContain("Crack");
	});

	test("@regression Item BOM hotspots report shows dominant reason", async ({ page }) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		const seeded = await createSubmittedStockEntryForReports(
			page,
			ctx,
			7,
			[],
			[
				{ rejection_reason: "Blank Cut", qty: 4 },
				{ rejection_reason: "Burr", qty: 3 },
			]
		);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Item BOM Rejection Hotspots");
		await reportsPage.runWithDateRange(seeded.production_date, seeded.production_date);
		await reportsPage.setFilterByFieldname("fg_item", ctx.fg_item);
		await reportsPage.setFilterByFieldname("custom_pea_shift", ctx.shift_name);
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);

		const rows = await reportsPage.getRows();
		expect(rows.length).toBeGreaterThan(0);
		expect(rows.some((row) => row.item_code === ctx.fg_item)).toBeTruthy();
		expect(
			rows.some((row) => String(row.dominant_reason || "").includes("Blank Cut"))
		).toBeTruthy();
		await expectBoldOverallLabel(page, reportsPage);
		await expectChart(page, reportsPage, [ctx.fg_item], [[7]]);
	});

	test("@regression Rework Pareto report renders seeded rework data", async ({ page }) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		const seeded = await createSubmittedStockEntryForReports(
			page,
			ctx,
			8,
			[],
			[
				{ rejection_reason: "Crack", qty: 5, is_rework: 1 },
				{ rejection_reason: "Burr", qty: 3, is_rework: 0 },
			]
		);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Rework Pareto Report");
		await reportsPage.runWithDateRange(seeded.production_date, seeded.production_date);
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.setFilterByFieldname("custom_pea_shift", ctx.shift_name);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);
		const rows = await reportsPage.getRows();
		expect(rows.length).toBeGreaterThan(0);
		expect(rows.some((row) => row.rejection_reason === "Crack")).toBeTruthy();
		expect(await reportsPage.hasChart()).toBeTruthy();
	});

	test("@regression Pending Rework shows pool, warehouse balance, and source drill-down", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());
		const seeded = await createSubmittedStockEntryForReports(
			page,
			ctx,
			5,
			[],
			[{ rejection_reason: "Crack", qty: 5, is_rework: 1 }]
		);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Pending Rework");
		await reportsPage.setFilterByFieldname("company", ctx.company);
		await reportsPage.setFilterByFieldname("item_code", ctx.fg_item);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(2);

		const rows = await reportsPage.getRows();
		const summary = rows.find(
			(row) => row.item_code === ctx.fg_item && Number(row.indent) === 0
		);
		const detail = rows.find(
			(row) => row.source_entry === seeded.name && row.rejection_reason === "Crack"
		);
		expect(summary).toBeTruthy();
		expect(summary.company).toBe(ctx.company);
		expect(Number(summary.derived_pending_qty)).toBe(5);
		expect(Number(summary.rejection_warehouse_balance)).toBe(5);
		expect(Number(summary.pool_balance_difference)).toBe(0);
		expect(detail).toBeTruthy();
		expect(Number(detail.flagged_rework_qty)).toBe(5);
		await expectChart(page, reportsPage, [ctx.fg_item], [[5]]);
	});

	test("@regression PEA Read Only can open Pending Rework without source access", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		await createSubmittedStockEntryForReports(
			page,
			ctx,
			5,
			[],
			[{ item_code: ctx.fg_item, rejection_reason: "Crack", qty: 5, is_rework: 1 }]
		);
		const email = `e2e.pending.rework.${Date.now()}@example.com`;
		await ensureUser(page, {
			email,
			firstName: "E2E Pending Rework",
			password: TEST_PASSWORD,
			roles: ["PEA Read Only"],
		});

		try {
			await loginAs(page, email, TEST_PASSWORD);
			const reportsPage = new ReportsPage(page);
			await reportsPage.open("Pending Rework");
			await reportsPage.setFilterByFieldname("item_code", ctx.fg_item);
			await reportsPage.clickRefresh();
			expect(await reportsPage.getRuntimeState()).toMatchObject({
				reportName: "Pending Rework",
			});
			await expect(page.locator("body")).not.toContainText(/Not permitted|No permission/i);
			await reportsPage.waitForRows(1);
			const rows = await reportsPage.getRows();
			const summary = rows.find(
				(row) => row.item_code === ctx.fg_item && Number(row.indent) === 0
			);
			expect(summary).toBeTruthy();
			expect(Number(summary.derived_pending_qty)).toBe(5);
			expect(Number(summary.rejection_warehouse_balance)).toBe(5);
		} finally {
			await loginAs(page, ADMIN_USERNAME, ADMIN_PASSWORD);
			await deleteUserIfExists(page, email);
		}
	});

	test("@regression Rework Trend and Rework PPM reports render rework aggregates", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		await createSubmittedStockEntryForReports(
			page,
			ctx,
			10,
			[],
			[
				{ rejection_reason: "Crack", qty: 6, is_rework: 1 },
				{ rejection_reason: "Burr", qty: 4, is_rework: 0 },
			]
		);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Rework Trend Report");
		await reportsPage.runWithDateRange(ctx.shift_date, ctx.shift_date);
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.setFilterByFieldname("custom_pea_shift", ctx.shift_name);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);
		const trendRows = await reportsPage.getRows();
		expect(trendRows.length).toBeGreaterThan(0);
		const trendRow = trendRows.find((row) => Number(row.rework_qty || 0) > 0);
		expect(Boolean(trendRow)).toBeTruthy();
		expect(await reportsPage.getChartLabels()).toEqual([ctx.shift_date]);
		// One series in PPM: the rate % would round to 0 on the axis.
		const trendValues = await reportsPage.getChartValues();
		expect(trendValues).toHaveLength(1);
		expect(trendValues[0][0]).toBeCloseTo((trendRow.rework_qty / trendRow.total_qty) * 1e6, 3);

		await reportsPage.open("Rework PPM Report");
		await reportsPage.runWithDateRange(ctx.shift_date, ctx.shift_date);
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.setFilterByFieldname("custom_pea_shift", ctx.shift_name);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);
		const ppmRows = await reportsPage.getRows();
		expect(ppmRows.length).toBeGreaterThan(0);
		const ppmRow = ppmRows.find((row) => Number(row.ppm || 0) > 0);
		expect(Boolean(ppmRow)).toBeTruthy();
		expect(await reportsPage.getChartLabels()).toEqual([ctx.shift_date]);
		expect((await reportsPage.getChartValues())[0][0]).toBeCloseTo(ppmRow.ppm, 3);
	});

	test("@regression Operator/Item/Workstation rework reports load with rework data", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		await createSubmittedStockEntryForReports(
			page,
			ctx,
			9,
			[],
			[
				{ rejection_reason: "Crack", qty: 5, is_rework: 1 },
				{ rejection_reason: "Burr", qty: 4, is_rework: 0 },
			]
		);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Operator Rework Performance");
		await reportsPage.runWithDateRange(ctx.shift_date, ctx.shift_date);
		await reportsPage.setFilterByFieldname("custom_pea_operator", ctx.operator);
		await reportsPage.setFilterByFieldname("custom_pea_shift", ctx.shift_name);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);
		const operatorRows = await reportsPage.getRows();
		const operatorRow = operatorRows.find((row) => row.operator === ctx.operator);
		expect(operatorRow).toBeTruthy();
		expect(Number(operatorRow?.rework_qty || 0)).toBeGreaterThan(0);

		await reportsPage.open("Item BOM Rework Hotspots");
		await reportsPage.runWithDateRange(ctx.shift_date, ctx.shift_date);
		await reportsPage.setFilterByFieldname("fg_item", ctx.fg_item);
		await reportsPage.setFilterByFieldname("custom_pea_shift", ctx.shift_name);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);
		const itemRows = await reportsPage.getRows();
		expect(itemRows.some((row) => row.item_code === ctx.fg_item)).toBeTruthy();
		await expectChart(page, reportsPage, [ctx.fg_item], [[5]]);

		await reportsPage.open("Workstation Rework Reason Matrix");
		await reportsPage.runWithDateRange(ctx.shift_date, ctx.shift_date);
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.setFilterByFieldname("custom_pea_shift", ctx.shift_name);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);
		const workstationRows = await reportsPage.getRows();
		expect(workstationRows.some((row) => row.workstation === ctx.workstation)).toBeTruthy();
		await expectChart(page, reportsPage, [ctx.workstation], [[5]]);
	});

	test("@regression Monthly OEE and Daily Strokes reports draw their charts", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());
		await createSubmittedStockEntryForReports(page, ctx, 0);
		const reportsPage = new ReportsPage(page);

		await reportsPage.open("Monthly Production OEE Report");
		const [year, month] = ctx.shift_date.split("-").map(Number);
		await reportsPage.setFilterByFieldname("year", String(year));
		await reportsPage.setFilterByFieldname("month", String(month));
		await reportsPage.setFilterByFieldname("custom_pea_workstation", ctx.workstation);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);
		const [monthRow] = await reportsPage.getRows();
		await expectChart(
			page,
			reportsPage,
			[ctx.workstation],
			[[expect.closeTo(monthRow.oee_mult_pct, 3)]]
		);

		await reportsPage.open("Daily Strokes SPM Monitor");
		await reportsPage.runWithDateRange(ctx.shift_date, ctx.shift_date);
		await reportsPage.setFilterByFieldname("custom_pea_operator", ctx.operator);
		await reportsPage.clickRefresh();
		await reportsPage.waitForRows(1);
		const [strokesRow] = await reportsPage.getRows();
		await expectChart(page, reportsPage, [ctx.shift_date], [[strokesRow.total_strokes]]);
	});

	test("@regression report date range prevents from_date > to_date", async ({ page }) => {
		const reportsPage = new ReportsPage(page);
		for (const reportName of [
			"Daily Strokes SPM Monitor",
			"Production OEE Report",
			"Operator Efficiency Report",
			"Operator Daily SPM Report",
			"Workstation Efficiency Report",
			"Rejection Pareto Report",
			"Rejection PPM Report",
			"Rejection Trend Report",
			"Workstation Rejection Reason Matrix",
			"Operator Rejection Performance",
			"Item BOM Rejection Hotspots",
			"Rework Pareto Report",
			"Rework Trend Report",
			"Rework PPM Report",
			"Operator Rework Performance",
			"Item BOM Rework Hotspots",
			"Workstation Rework Reason Matrix",
		]) {
			await reportsPage.open(reportName);
			await reportsPage.setFilterByFieldname("to_date", "2026-02-10");
			await reportsPage.setFilterByFieldname("from_date", "2026-02-11");
			const filters = await reportsPage.getFilterValues();
			expect(filters.from_date).toBe("2026-02-10");
			expect(filters.to_date).toBe("2026-02-10");
		}
	});

	test("@regression changing a date filter re-runs the report without clicking Refresh", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		await createSubmittedStockEntryForReports(page, ctx, 2);

		const reportsPage = new ReportsPage(page);
		await reportsPage.open("Rejection Pareto Report");
		// An empty past range first, then widen it by changing only a filter: no Refresh click.
		await reportsPage.runWithDateRange("2000-01-01", "2000-01-02");
		await expect.poll(async () => (await reportsPage.getRows()).length).toBe(0);
		await reportsPage.setFilterByFieldname("to_date", ctx.shift_date);
		await reportsPage.setFilterByFieldname("from_date", ctx.shift_date);
		await reportsPage.waitForRows(1);
	});
});
