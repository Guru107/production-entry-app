const { test, expect } = require("@playwright/test");

const { getRoute } = require("../utils/routing");

// Issue #316: unversioned /assets URLs left browsers on stale code after a deploy.
test("@smoke desk loads the app's JS and CSS from content-hashed bundle URLs", async ({
	page,
}) => {
	await page.goto(getRoute("/home"), { waitUntil: "domcontentloaded" });
	await page.waitForFunction(() => window.production_entry_app?.time_entry);

	const scripts = await page
		.locator("script[src]")
		.evaluateAll((els) => els.map((el) => el.src));
	const styles = await page
		.locator("link[rel=stylesheet]")
		.evaluateAll((els) => els.map((el) => el.href));
	expect(
		scripts.some((src) => /\/dist\/js\/production_entry_app\.bundle\.\w+\.js/.test(src))
	).toBe(true);
	expect(
		styles.some((href) => /\/dist\/css\/time_entry_fields\.bundle\.\w+\.css/.test(href))
	).toBe(true);
	expect(scripts.filter((src) => src.includes("/assets/production_entry_app/js/"))).toEqual([]);

	const api = await page.evaluate(() => ({
		reportFilters:
			typeof window.production_entry_app.report_filter_utils?.get_operation_filter,
		precision: typeof window.production_entry_app.timeline_renderer?.getSystemFloatPrecision,
		timeEntry: typeof window.production_entry_app.time_entry,
	}));
	expect(api).toEqual({ reportFilters: "function", precision: "function", timeEntry: "object" });
});
