const { test, expect } = require("@playwright/test");
const { bootstrapE2E, cleanupE2E, DOWNTIME_REASON } = require("../fixtures/test-data");
const { getDoc, callFrappeMethod, setFieldValue } = require("../fixtures/frappe");
const { expectValidationError } = require("../fixtures/assertions");
const { StockEntryPage } = require("../pages/stock-entry-page");
const { registerE2ELifecycle } = require("../fixtures/lifecycle");

async function setupFreshContext(page, prefix) {
	await cleanupE2E(page, prefix);
	return await bootstrapE2E(page, prefix);
}

function normalizeTime(value) {
	const [hours = "00", minutes = "00", seconds = "00"] = String(value).split(":");
	return `${hours.padStart(2, "0")}:${minutes.padStart(2, "0")}:${seconds.padStart(2, "0")}`;
}

async function openManufactureEntry(page, ctx, options = {}) {
	const stockEntryPage = new StockEntryPage(page);
	await stockEntryPage.openNew();
	await stockEntryPage.setManufactureFields(ctx, options);
	return stockEntryPage;
}

async function getOrCreateEmployee(page, ctx, employeeNumber) {
	const rows = await callFrappeMethod(page, "frappe.client.get_list", {
		doctype: "Employee",
		fields: JSON.stringify(["name"]),
		filters: JSON.stringify({ employee_number: employeeNumber }),
		limit_page_length: 1,
	});
	const employeeName = rows?.[0]?.name;
	if (employeeName) {
		return employeeName;
	}

	const created = await callFrappeMethod(page, "frappe.client.insert", {
		doc: JSON.stringify({
			doctype: "Employee",
			first_name: "E2E",
			last_name: "Stock Entry",
			gender: "Female",
			date_of_birth: "1990-01-01",
			date_of_joining: "2020-01-01",
			company: ctx.company,
			status: "Active",
			employee_number: employeeNumber,
		}),
	});
	return created.name;
}

async function ensureExtraOperator(page, name) {
	const exists = await callFrappeMethod(page, "frappe.client.get_list", {
		doctype: "Operator",
		filters: JSON.stringify({ name }),
		limit_page_length: 1,
	});
	if (exists?.length) {
		return name;
	}
	const created = await callFrappeMethod(page, "frappe.client.insert", {
		doc: JSON.stringify({
			doctype: "Operator",
			operator_name: name,
			is_active: 1,
		}),
	});
	return created.name;
}

async function ensureExtraWorkstation(page, name) {
	const exists = await callFrappeMethod(page, "frappe.client.get_list", {
		doctype: "Workstation",
		filters: JSON.stringify({ name }),
		limit_page_length: 1,
	});
	if (exists?.length) {
		await callFrappeMethod(page, "frappe.client.set_value", {
			doctype: "Workstation",
			name,
			fieldname: "custom_pea_standard_spm",
			value: 2,
		});
		return name;
	}
	const created = await callFrappeMethod(page, "frappe.client.insert", {
		doc: JSON.stringify({
			doctype: "Workstation",
			workstation_name: name,
			production_capacity: 1,
			hour_rate: 100,
			custom_pea_standard_spm: 2,
		}),
	});
	return created.name;
}

async function runShiftDocMethod(page, shiftName, method) {
	await callFrappeMethod(page, "run_doc_method", {
		dt: "Shift",
		dn: shiftName,
		method,
	});
}

function nextDateString(dateStr) {
	const [y, m, d] = dateStr.split("-").map(Number);
	const dt = new Date(Date.UTC(y, m - 1, d + 1));
	const pad = (value) => String(value).padStart(2, "0");
	return `${dt.getUTCFullYear()}-${pad(dt.getUTCMonth() + 1)}-${pad(dt.getUTCDate())}`;
}

test.describe("Stock Entry validation matrix", () => {
	const lifecycle = registerE2ELifecycle(test);

	test("@smoke custom_pea_fetch_items requires qty before fetching", async ({ page }) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 0,
			rejectionQty: 0,
		});
		await stockEntryPage.fetchItems({ expectValidation: true });
		await expectValidationError(page, /Qty to Manufacture/i);
	});

	test("@regression custom stock entry purpose is fetched from stock entry type", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
		});
		await stockEntryPage.waitForFieldValue("custom_stock_entry_purpose", "Manufacture");
		const values = await stockEntryPage.getFieldValues([
			"stock_entry_type",
			"custom_stock_entry_purpose",
		]);
		expect(values.stock_entry_type).toBe("Manufacture");
		expect(values.custom_stock_entry_purpose).toBe("Manufacture");
	});

	test("@regression operator, rework type and rejection reason links offer only active masters", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		await openManufactureEntry(page, ctx, { fgQty: 100, rejectionQty: 0 });
		const queries = await page.evaluate(() => {
			const frm = window.cur_frm;
			const gridQuery = (table, field) =>
				frm.fields_dict[table].grid.get_field(field).get_query();
			return [
				frm.fields_dict.custom_pea_operator.get_query(),
				frm.fields_dict.custom_pea_rework_type.get_query(),
				gridQuery("custom_pea_rework_operators", "operator"),
				gridQuery("custom_pea_rejection_breakup", "rejection_reason"),
			];
		});
		for (const query of queries) {
			expect(query).toEqual({ filters: { is_active: 1 } });
		}
	});

	test("@regression manufacture sections are visible for manufacture stock entry type", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
		});
		await stockEntryPage.waitForSectionVisible("bom_info_section");
		expect(await stockEntryPage.isSectionVisible("bom_info_section")).toBe(true);
		expect(await stockEntryPage.isSectionVisible("custom_pea_operation_details_section")).toBe(
			true
		);
		expect(await stockEntryPage.isFieldVisible("custom_pea_shift")).toBe(true);
		expect(await stockEntryPage.isFieldVisible("custom_pea_workstation")).toBe(true);
	});

	test("@regression manufacture sections hide for non-manufacture stock entry type", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = new StockEntryPage(page);
		await stockEntryPage.openNew();
		await setFieldValue(page, "stock_entry_type", "Material Transfer");
		await stockEntryPage.waitForFieldValue("custom_stock_entry_purpose", "Material Transfer");

		const values = await stockEntryPage.getFieldValues(["custom_stock_entry_purpose"]);
		expect(values.custom_stock_entry_purpose).toBe("Material Transfer");
		expect(await stockEntryPage.isSectionVisible("bom_info_section")).toBe(false);
		expect(await stockEntryPage.isSectionVisible("section_break_7qsm")).toBe(false);
		expect(await stockEntryPage.isSectionVisible("custom_pea_operation_details_section")).toBe(
			false
		);
		expect(await stockEntryPage.isFieldVisible("custom_pea_shift")).toBe(false);
		expect(await stockEntryPage.isFieldVisible("custom_pea_actual_start_date_input")).toBe(
			false
		);
		expect(await stockEntryPage.isFieldVisible("custom_pea_actual_start_time_input")).toBe(
			false
		);
		expect(await stockEntryPage.isFieldVisible("custom_pea_actual_end_date_input")).toBe(
			false
		);
		expect(await stockEntryPage.isFieldVisible("custom_pea_actual_end_time_input")).toBe(
			false
		);
		expect(await stockEntryPage.isFieldVisible("custom_pea_workstation")).toBe(false);
		expect(await stockEntryPage.isFieldVisible("custom_pea_fetch_items")).toBe(false);

		await setFieldValue(page, "company", ctx.company);
		await setFieldValue(page, "from_warehouse", ctx.rm_warehouse);
		await setFieldValue(page, "to_warehouse", ctx.fg_warehouse);
		await page.evaluate(
			({ itemCode, fromWarehouse, toWarehouse }) => {
				cur_frm.clear_table("items");
				cur_frm.add_child("items", {
					item_code: itemCode,
					s_warehouse: fromWarehouse,
					t_warehouse: toWarehouse,
					qty: 1,
					transfer_qty: 1,
					uom: "Nos",
					stock_uom: "Nos",
					conversion_factor: 1,
				});
				cur_frm.refresh_field("items");
			},
			{
				itemCode: ctx.rm_item,
				fromWarehouse: ctx.rm_warehouse,
				toWarehouse: ctx.fg_warehouse,
			}
		);
		await setFieldValue(page, "set_posting_time", 1);
		await setFieldValue(page, "posting_date", ctx.shift_date);
		await setFieldValue(page, "posting_time", "09:00:00");
		await stockEntryPage.attemptSaveDraft();
		await page.waitForFunction(() => {
			const name = window.cur_frm?.doc?.name || "";
			return Boolean(name) && !String(name).startsWith("new-stock-entry");
		});
		await expect
			.poll(async () => await stockEntryPage.isFieldVisible("custom_pea_shift"))
			.toBe(false);
		expect(await stockEntryPage.isSectionVisible("custom_pea_operation_details_section")).toBe(
			false
		);
		expect(await stockEntryPage.isFieldVisible("custom_pea_workstation")).toBe(false);
		expect(await stockEntryPage.isFieldVisible("custom_pea_fetch_items")).toBe(false);
	});

	test("@regression helper chips populate actual start and end datetimes", async ({ page }) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
			actualStart: null,
			actualEnd: null,
		});
		await stockEntryPage.waitForShiftAutoFill({
			plannedStartIncludes: "08:00:00",
			plannedEndIncludes: "16:00:00",
		});

		await stockEntryPage.clickFieldChip("custom_pea_actual_start_time_input", "Shift Start");
		await stockEntryPage.clickFieldChip("custom_pea_actual_end_time_input", "Shift End");
		await page.waitForFunction(() => {
			const doc = window.cur_frm?.doc || {};
			return (
				doc.custom_pea_actual_start_date === doc.custom_pea_planned_start_date &&
				doc.custom_pea_actual_end_date === doc.custom_pea_planned_end_date
			);
		});

		const values = await stockEntryPage.getFieldValues([
			"custom_pea_actual_start_date_input",
			"custom_pea_actual_start_time_input",
			"custom_pea_actual_end_date_input",
			"custom_pea_actual_end_time_input",
			"custom_pea_actual_start_date",
			"custom_pea_actual_end_date",
			"custom_pea_planned_start_date",
			"custom_pea_planned_end_date",
		]);
		expect(values.custom_pea_actual_start_date_input).toBe(ctx.shift_date);
		expect(values.custom_pea_actual_end_date_input).toBe(ctx.shift_date);
		expect(values.custom_pea_actual_start_time_input).toBe("08:00");
		expect(values.custom_pea_actual_end_time_input).toBe("16:00");
		expect(values.custom_pea_actual_start_date).toBe(values.custom_pea_planned_start_date);
		expect(values.custom_pea_actual_end_date).toBe(values.custom_pea_planned_end_date);
	});

	test("@regression cross-day shift resolves actual end date to next day", async ({ page }) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());
		const nextDay = nextDateString(ctx.shift_date);

		// Only one Running shift per department+branch: end the bootstrapped day shift,
		// then insert and start a 22:00–06:00 night shift (label 2).
		const dayShift = await getDoc(page, "Shift", ctx.shift_name);
		await runShiftDocMethod(page, ctx.shift_name, "end_shift");
		const nightShift = await callFrappeMethod(page, "frappe.client.insert", {
			doc: JSON.stringify({
				doctype: "Shift",
				department: dayShift.department,
				branch: dayShift.branch,
				shift_label: "2",
				shift_duration: "8",
				shift_date: ctx.shift_date,
				planned_start_time: "22:00:00",
				work_in_progress_warehouse: dayShift.work_in_progress_warehouse,
				raw_material_warehouse: dayShift.raw_material_warehouse,
				rejection_warehouse: dayShift.rejection_warehouse,
			}),
		});
		await runShiftDocMethod(page, nightShift.name, "start_shift");

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			shiftName: nightShift.name,
			fgQty: 100,
			rejectionQty: 0,
			actualStart: null,
			actualEnd: null,
		});
		await stockEntryPage.waitForShiftAutoFill({
			plannedStartIncludes: `${ctx.shift_date} 22:00:00`,
			plannedEndIncludes: `${nextDay} 06:00:00`,
		});

		// Fill through the split inputs; blur commits the time and resolves the date.
		await stockEntryPage.fillHelperField("custom_pea_actual_start_time_input", "23:00");
		await stockEntryPage.fillHelperField("custom_pea_actual_end_time_input", "02:00");

		await stockEntryPage.waitForFieldValue(
			"custom_pea_actual_start_date",
			`${ctx.shift_date} 23:00:00`
		);
		await stockEntryPage.waitForFieldValue(
			"custom_pea_actual_end_date",
			`${nextDay} 02:00:00`
		);
		const values = await stockEntryPage.getFieldValues([
			"custom_pea_actual_start_date_input",
			"custom_pea_actual_end_date_input",
			"custom_pea_actual_start_time_input",
			"custom_pea_actual_end_time_input",
			"custom_pea_planned_end_date",
		]);
		expect(values.custom_pea_actual_start_date_input).toBe(ctx.shift_date);
		expect(values.custom_pea_actual_end_date_input).toBe(nextDay);
		expect(values.custom_pea_actual_start_time_input).toBe("23:00");
		expect(values.custom_pea_actual_end_time_input).toBe("02:00");
		expect(values.custom_pea_planned_end_date).toContain(`${nextDay} 06:00:00`);

		// Clearing the end time and re-entering an evening time must roll the end date
		// back off the next day: the split date input is sticky after the first flip.
		await stockEntryPage.fillHelperField("custom_pea_actual_end_time_input", "");
		await stockEntryPage.waitForFieldValue("custom_pea_actual_end_date", "");
		await stockEntryPage.fillHelperField("custom_pea_actual_end_time_input", "23:00");
		await stockEntryPage.waitForFieldValue(
			"custom_pea_actual_end_date",
			`${ctx.shift_date} 23:00:00`
		);
		const endValues = await stockEntryPage.getFieldValues([
			"custom_pea_actual_end_date_input",
			"custom_pea_actual_end_time_input",
		]);
		expect(endValues.custom_pea_actual_end_date_input).toBe(ctx.shift_date);
		expect(endValues.custom_pea_actual_end_time_input).toBe("23:00");
	});

	test("@regression purpose switch from manufacture clears manufacture fields and tables", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 5,
		});
		await stockEntryPage.fetchItems();
		await stockEntryPage.setRejectionBreakupRows([{ rejection_reason: "Burr", qty: 5 }]);
		await stockEntryPage.addUnplannedLossRow({
			downtime_reason: DOWNTIME_REASON.TEA_BREAK,
			start_time: "10:00:00",
			end_time: "10:15:00",
		});

		await setFieldValue(page, "stock_entry_type", "Material Transfer");
		await stockEntryPage.waitForFieldValue("custom_stock_entry_purpose", "Material Transfer");

		const state = await page.evaluate(() => {
			const doc = window.cur_frm?.doc || {};
			return {
				from_bom: doc.from_bom,
				bom_no: doc.bom_no,
				fg_completed_qty: doc.fg_completed_qty,
				custom_pea_rejection_qty: doc.custom_pea_rejection_qty,
				custom_pea_shift: doc.custom_pea_shift,
				custom_pea_workstation: doc.custom_pea_workstation,
				custom_pea_operator: doc.custom_pea_operator,
				custom_pea_actual_start_date: doc.custom_pea_actual_start_date,
				custom_pea_actual_end_date: doc.custom_pea_actual_end_date,
				custom_unplanned_losses_len: (doc.custom_pea_unplanned_losses || []).length,
				custom_rejection_breakup_len: (doc.custom_pea_rejection_breakup || []).length,
				items_len: (doc.items || []).length,
			};
		});

		expect(state.from_bom).toBe(0);
		expect(state.bom_no).toBeFalsy();
		expect(state.fg_completed_qty).toBeFalsy();
		expect(state.custom_pea_rejection_qty).toBeFalsy();
		expect(state.custom_pea_shift).toBeFalsy();
		expect(state.custom_pea_workstation).toBeFalsy();
		expect(state.custom_pea_operator).toBeFalsy();
		expect(state.custom_pea_actual_start_date).toBeFalsy();
		expect(state.custom_pea_actual_end_date).toBeFalsy();
		expect(state.custom_unplanned_losses_len).toBe(0);
		expect(state.custom_rejection_breakup_len).toBe(0);
		expect(state.items_len).toBe(0);
	});

	test("@regression manufacture sections remain visible after fetch items", async ({ page }) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
		});
		await stockEntryPage.fetchItems();
		await stockEntryPage.waitForSectionVisible("bom_info_section");
		expect(await stockEntryPage.isSectionVisible("bom_info_section")).toBe(true);
		expect(await stockEntryPage.isFieldVisible("custom_pea_workstation")).toBe(true);
	});

	test("@regression rejection qty with empty breakup blocks save", async ({ page }) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 5,
		});
		await stockEntryPage.fetchItems();
		await stockEntryPage.attemptSaveDraft();
		await expectValidationError(page, /Rejection Breakup/i);
	});

	test("@regression rejection breakup total mismatch blocks save", async ({ page }) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 5,
		});
		await stockEntryPage.fetchItems();
		await stockEntryPage.setRejectionBreakupRows([
			{ rejection_reason: "Burr", qty: 3 },
			{ rejection_reason: "Crack", qty: 1 },
		]);

		await stockEntryPage.attemptSaveDraft();
		await expectValidationError(page, /must equal Rejection Quantity/i);
	});

	test("@regression rejection breakup rows with zero rejection qty block save", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
		});
		await stockEntryPage.fetchItems();
		await stockEntryPage.setRejectionBreakupRows([{ rejection_reason: "Burr", qty: 2 }]);

		await stockEntryPage.attemptSaveDraft();
		await expectValidationError(page, /Rejection Quantity is 0/i);
	});

	test("@regression rejection breakup row without reason blocks save", async ({ page }) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 5,
		});
		await stockEntryPage.fetchItems();
		await stockEntryPage.setRejectionBreakupRows([{ qty: 5 }]);

		await stockEntryPage.attemptSaveDraft();
		await expectValidationError(page, /rejection reason/i);
	});

	test("@regression rejection qty greater than finished good qty blocks save", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 150,
		});

		await expect(stockEntryPage.fetchItems()).rejects.toThrow(
			/cannot exceed Finished Good quantity/i
		);
	});

	test("@regression actual start outside configured buffer blocks save with range message", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
			actualStart: `${ctx.shift_date} 06:59:00`,
			actualEnd: `${ctx.shift_date} 16:00:00`,
		});
		await stockEntryPage.fetchItems();

		await stockEntryPage.attemptSaveDraft();
		await expectValidationError(page, /Actual Start Date must be between/i);
	});

	test("@regression actual end before actual start blocks save", async ({ page }) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
			actualStart: `${ctx.shift_date} 09:00:00`,
			actualEnd: `${ctx.shift_date} 08:59:00`,
		});
		await stockEntryPage.fetchItems();

		await stockEntryPage.attemptSaveDraft();
		await expectValidationError(page, /Actual End Date cannot be before Actual Start Date/i);
	});

	test("@regression unplanned loss row can be added and persists after save", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
		});
		await stockEntryPage.fetchItems();
		await stockEntryPage.addUnplannedLossRow({
			downtime_reason: DOWNTIME_REASON.TEA_BREAK,
		});
		await stockEntryPage.setUnplannedLossHelperRow(0, {
			start_time_input: "0830",
			end_time_input: "0845",
		});

		await stockEntryPage.saveDraft();
		const stockEntryName = await page.evaluate(() => window.cur_frm?.doc?.name);
		const savedStockEntry = await getDoc(page, "Stock Entry", stockEntryName);

		expect(savedStockEntry.custom_pea_unplanned_losses || []).toHaveLength(1);
		expect(savedStockEntry.custom_pea_unplanned_losses[0].downtime_reason).toBe(
			DOWNTIME_REASON.TEA_BREAK
		);
		expect(normalizeTime(savedStockEntry.custom_pea_unplanned_losses[0].start_time)).toBe(
			"08:30:00"
		);
		expect(normalizeTime(savedStockEntry.custom_pea_unplanned_losses[0].end_time)).toBe(
			"08:45:00"
		);
	});

	test("@regression re-save remains idempotent for rejection row and finished good qty", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 10,
		});
		await stockEntryPage.fetchItems();
		await stockEntryPage.setRejectionBreakupRows([
			{ rejection_reason: "Burr", qty: 4 },
			{ rejection_reason: "Crack", qty: 6 },
		]);

		await stockEntryPage.saveDraft();
		const stockEntryName = await page.evaluate(() => window.cur_frm?.doc?.name);
		const stockEntryDoc = await callFrappeMethod(page, "frappe.client.get", {
			doctype: "Stock Entry",
			name: stockEntryName,
		});
		await callFrappeMethod(page, "frappe.client.save", {
			doc: JSON.stringify(stockEntryDoc),
		});

		const savedStockEntry = await getDoc(page, "Stock Entry", stockEntryName);
		const rejectionRows = (savedStockEntry.items || []).filter((row) =>
			Boolean(row.custom_pea_is_rejection_item)
		);
		const fgRows = (savedStockEntry.items || []).filter((row) =>
			Boolean(row.is_finished_item)
		);

		expect(rejectionRows).toHaveLength(1);
		expect(Number(rejectionRows[0].qty)).toBe(10);
		expect(fgRows.length).toBeGreaterThan(0);
		expect(Number(fgRows[0].qty)).toBe(90);
	});

	test("@regression explicit warehouse overrides persist after save", async ({ page }) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 10,
		});
		await stockEntryPage.fetchItems();
		await setFieldValue(page, "from_warehouse", ctx.rm_warehouse);
		await setFieldValue(page, "to_warehouse", ctx.fg_warehouse);
		await stockEntryPage.setRejectionBreakupRows([
			{ rejection_reason: "Burr", qty: 4 },
			{ rejection_reason: "Crack", qty: 6 },
		]);
		await stockEntryPage.saveDraft();

		const stockEntryName = await page.evaluate(() => window.cur_frm?.doc?.name);
		const savedAfterFirstSave = await getDoc(page, "Stock Entry", stockEntryName);
		expect(savedAfterFirstSave.from_warehouse).toBe(ctx.rm_warehouse);
		expect(savedAfterFirstSave.to_warehouse).toBe(ctx.fg_warehouse);

		const rejectionRows = (savedAfterFirstSave.items || []).filter((row) =>
			Boolean(row.custom_pea_is_rejection_item)
		);
		expect(rejectionRows).toHaveLength(1);
		rejectionRows[0].t_warehouse = ctx.rejection_warehouse;

		await callFrappeMethod(page, "frappe.client.save", {
			doc: JSON.stringify(savedAfterFirstSave),
		});

		const savedAfterResave = await getDoc(page, "Stock Entry", stockEntryName);
		expect(savedAfterResave.from_warehouse).toBe(ctx.rm_warehouse);
		expect(savedAfterResave.to_warehouse).toBe(ctx.fg_warehouse);
		const rejectionRowsAfterResave = (savedAfterResave.items || []).filter((row) =>
			Boolean(row.custom_pea_is_rejection_item)
		);
		expect(rejectionRowsAfterResave).toHaveLength(1);
		expect(rejectionRowsAfterResave[0].t_warehouse).toBe(ctx.rejection_warehouse);
	});

	test("@regression ok qty is computed as fg completed minus rejection qty", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 10,
		});
		await stockEntryPage.fetchItems();
		await stockEntryPage.setRejectionBreakupRows([
			{ rejection_reason: "Burr", qty: 4 },
			{ rejection_reason: "Crack", qty: 6 },
		]);
		await stockEntryPage.saveDraft();

		const stockEntryName = await page.evaluate(() => window.cur_frm?.doc?.name);
		const savedStockEntry = await getDoc(page, "Stock Entry", stockEntryName);
		expect(Number(savedStockEntry.fg_completed_qty || 0)).toBe(100);
		expect(Number(savedStockEntry.custom_pea_rejection_qty || 0)).toBe(10);
		expect(Number(savedStockEntry.custom_pea_ok_qty || 0)).toBe(90);
	});

	test("@regression total press strokes follow finished quantity", async ({ page }) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
			totalStrokes: null,
		});
		await setFieldValue(page, "fg_completed_qty", 120);
		expect(
			Number(
				(await stockEntryPage.getFieldValues(["custom_pea_total_strokes"]))
					.custom_pea_total_strokes || 0
			)
		).toBe(120);
		await setFieldValue(page, "custom_pea_total_strokes", 40);
		await stockEntryPage.fetchItems();
		await stockEntryPage.saveDraft();
		const stockEntryName = await page.evaluate(() => window.cur_frm?.doc?.name);
		const savedStockEntry = await getDoc(page, "Stock Entry", stockEntryName);
		expect(Number(savedStockEntry.custom_pea_total_strokes || 0)).toBe(120);

		await stockEntryPage.open(stockEntryName);
		await setFieldValue(page, "fg_completed_qty", 130);
		expect(
			Number(
				(await stockEntryPage.getFieldValues(["custom_pea_total_strokes"]))
					.custom_pea_total_strokes || 0
			)
		).toBe(130);
	});

	test("@regression zero finished quantity cannot be saved as total press strokes", async ({
		page,
	}) => {
		const ctx = await setupFreshContext(page, lifecycle.getPrefix());

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
		});
		await stockEntryPage.fetchItems();
		await setFieldValue(page, "fg_completed_qty", 0);
		await stockEntryPage.attemptSaveDraft();
		await expectValidationError(page, /Total Press Strokes must be greater than zero/);
	});

	test("@regression blocks overlapping stock entry when workstation is already in use", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		const otherOperator = await ensureExtraOperator(page, `${prefix} Other Operator`);

		const firstStockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
			actualStart: `${ctx.shift_date} 08:00:00`,
			actualEnd: `${ctx.shift_date} 09:00:00`,
		});
		await firstStockEntryPage.fetchItems();
		await firstStockEntryPage.saveDraft();

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
			actualStart: `${ctx.shift_date} 08:30:00`,
			actualEnd: `${ctx.shift_date} 09:30:00`,
			operator: otherOperator,
		});
		await stockEntryPage.fetchItems();
		await stockEntryPage.attemptSaveDraft();
		await expectValidationError(page, /Workstation .* already in use/i);
	});

	test("@regression blocks overlapping stock entry when operator is already assigned", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		const otherWorkstation = await ensureExtraWorkstation(page, `${prefix} Other Workstation`);

		const firstStockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
			actualStart: `${ctx.shift_date} 08:00:00`,
			actualEnd: `${ctx.shift_date} 09:00:00`,
		});
		await firstStockEntryPage.fetchItems();
		await firstStockEntryPage.saveDraft();

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
			actualStart: `${ctx.shift_date} 08:30:00`,
			actualEnd: `${ctx.shift_date} 09:30:00`,
			workstation: otherWorkstation,
		});
		await stockEntryPage.fetchItems();
		await stockEntryPage.attemptSaveDraft();
		await expectValidationError(page, /Operator .* already assigned/i);
	});

	test("@regression blocks stock entry when workstation has overlapping downtime", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		let downtimeEntryName;

		try {
			const employeeName = await getOrCreateEmployee(page, ctx, `${prefix}-DT-EMP`);
			const downtimeEntry = await callFrappeMethod(page, "frappe.client.insert", {
				doc: JSON.stringify({
					doctype: "Downtime Entry",
					workstation: ctx.workstation,
					operator: employeeName,
					from_time: `${ctx.shift_date} 08:15:00`,
					to_time: `${ctx.shift_date} 08:45:00`,
					custom_pea_downtime_reason: "00",
				}),
			});
			downtimeEntryName = downtimeEntry.name;

			const stockEntryPage = await openManufactureEntry(page, ctx, {
				fgQty: 100,
				rejectionQty: 0,
				actualStart: `${ctx.shift_date} 08:30:00`,
				actualEnd: `${ctx.shift_date} 09:30:00`,
			});
			await stockEntryPage.fetchItems();
			await stockEntryPage.attemptSaveDraft();
			await expectValidationError(page, /downtime entry/i);
		} finally {
			if (downtimeEntryName) {
				await callFrappeMethod(page, "frappe.client.delete", {
					doctype: "Downtime Entry",
					name: downtimeEntryName,
				});
			}
		}
	});

	test("@regression blocks downtime entry that overlaps a draft production entry", async ({
		page,
	}) => {
		const prefix = lifecycle.getPrefix();
		const ctx = await setupFreshContext(page, prefix);
		const employeeName = await getOrCreateEmployee(page, ctx, `${prefix}-DT-EMP`);

		const stockEntryPage = await openManufactureEntry(page, ctx, {
			fgQty: 100,
			rejectionQty: 0,
			actualStart: `${ctx.shift_date} 08:30:00`,
			actualEnd: `${ctx.shift_date} 09:30:00`,
		});
		await stockEntryPage.fetchItems();
		await stockEntryPage.saveDraft();

		await expect(
			callFrappeMethod(page, "frappe.client.insert", {
				doc: JSON.stringify({
					doctype: "Downtime Entry",
					workstation: ctx.workstation,
					operator: employeeName,
					from_time: `${ctx.shift_date} 09:00:00`,
					to_time: `${ctx.shift_date} 09:15:00`,
					custom_pea_downtime_reason: "00",
				}),
			})
		).rejects.toThrow(/production entry/i);
	});
});
