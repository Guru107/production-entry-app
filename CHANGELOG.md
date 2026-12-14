# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.9.0] - 2026-12-14

### Added

-   Nine more reports draw a chart above the table: Production OEE (Availability, Productivity, Quality and OEE per day), Monthly Production OEE and Workstation Efficiency (the 8 lowest workstations), the Workstation Rejection and Rework Reason Matrix (the 8 highest workstations, split by top 5 reasons and the rest), Item BOM Rejection and Rework Hotspots and Pending Rework (the top 5 items), and Daily Strokes SPM Monitor (strokes per day). Workstations without a Standard SPM are left out of the lowest-workstation charts, because their rate is unknown. The tables are unchanged. A chart leaves out the rows Frappe hides from the user's table

### Fixed

-   `PEA Read Only` users can open Daily Strokes SPM Monitor and Operator Daily SPM Report on Frappe v15 again, and pick a value in the Operation report filter. Both reports failed with "No permission to read Operation". The role can now select Operation, but still cannot read or change it
-   Users without access to Branch, such as `PEA Read Only` and `PEA User`, can open Pending Rework on Frappe v15 again. It failed with "No permission to read Branch" as soon as a row had a Branch. Users restricted to a Branch now see only their own branch's rows on every site; before, v15 hid the other branches only if Item was linked to Branch
-   Report charts are readable again. Frappe charts have one vertical axis, so the Rejection/Rework Trend charts now show the rate as PPM bars (the rate line used to lie flat on zero beside the quantity bars), and the Pareto charts show each reason's share % beside the cumulative % line. The Trend and PPM charts name what they plot, and shorten their date labels to fit the number of bars, instead of cutting every date to "20..". Hovering a bar shows a rounded number. Quantities and percentages stay in the tables

## [1.8.2] - 2026-12-03

### Fixed

-   After a deploy, the desk now loads the app's new JavaScript and CSS without a hard refresh. Before, browsers kept the old files, and the Shift summary and timeline could fail with `getSystemFloatPrecision is not a function`. The files now ship as bundles that `bench build` gives a new URL each release. Each user still needs to reload once after this release reaches them (#316)
-   Planned Start Time is now read-only once a Shift starts, and the server rejects a changed Planned Start Time on a Running or Completed shift. Before, an unsaved Planned Start Time edit was saved by End Shift without an error, and the shown start time no longer matched the shift's real start. The error for a locked-field edit on a Running shift now names the changed fields (#317)

## [1.8.1] - 2026-11-30

### Fixed

-   A production Stock Entry with Rejection Breakup rows but Rejection Quantity 0 is now rejected on save. Before, it saved without moving any rejected stock while the Daily Rej Rework Register still counted the breakup as rejections (#312)
-   On a persistent dev bench, the test-data cleanup (run after Playwright and before tests) no longer leaves the web worker in test mode, so rules skipped in tests, such as the Shift Date limit, keep working on the dev site (#311)

## [1.8.0] - 2026-11-27

### Changed

-   A Shift can be dated at most tomorrow: the Shift Date picker disables later dates, saving a new Shift (or a Draft whose date changed) dated tomorrow asks to confirm, and the server rejects a new or changed Shift Date after tomorrow. Shifts whose date is unchanged still save (#309)

## [1.7.0] - 2026-11-26

### Changed

-   Standard Downtime Reasons, Rejection Reasons, the app's Stock Entry Types and the PEA Roles are now seeded create-only: migrate creates a missing record and never overwrites one edited on site (#248)
-   Production OEE counts the available time of shifts that had machine downtime, and Loss Entry times are clipped to the shift window (#259)
-   Joint entries under a BOM or FG Item report filter count only the matching line, not the whole entry (#264)
-   The Pending Rework Pool is tracked per company and branch (#255)
-   Efficiency reports: the item filter is labelled "FG Item", and Total Units includes rework (#263)
-   Alternative-item checks on direct BOM Manufacture entries use the BOM's top-level items only, matching the single-level BOM rule (#261)
-   Submitted Stock Entries show the die tool utilization stored at submit instead of today's live counter (#269)
-   The unused `check_running_shift_conflict` endpoint is removed (#272)
-   Rejection/rework report pairs share one builder per report shape, and dead helpers and duplicated JS are removed (#266, #272)
-   Tests no longer commit, field-layout patches have tests, and JS unit tests run in CI without Playwright (#273)

### Fixed

-   A Shift can no longer be cancelled while submitted Stock Entries link to it (#256)
-   The shared Shift summary and timeline caches no longer depend on the first viewer's User Permissions (#253)
-   Die Tool Counters are recomputed from submitted entries after their latest maintenance, fixing drift from earlier cancels; the migrate patch reports how many counters changed (#250)
-   Production OEE and Monthly OEE no longer slow down with workstations × days × downtime rows (#260)
-   Shift form loads and Stock Entry saves read less: new indexes on Downtime Entry (shift, time window) and Loss Entry (shift), one query for planned-loss reasons, and the Shift and BOM items are read once per save (#261)
-   The Stock Entry form no longer fires one BOM request per line or repeated die tool counter requests on load (#269)

## [1.6.1] - 2026-11-17

### Fixed

-   Daily Rej Rework Register Overall Rej / Rework PPM now divides by the production of every day in the date range, not only the days that had rejections; with the Item filter set, every PPM divides by that item's production (#236)
-   Every whitelisted endpoint now declares its HTTP method: Start / End / Cancel Shift and Reset Die Tool Counter accept POST only, so a GET can no longer run them and silently drop the change; read endpoints accept GET only (#251)
-   End Shift and Cancel Shift now apply the same field locks as Save, so an unsaved edit to a locked field (date, label, times, planned losses) on a Running or Completed shift is rejected instead of saved with the status change; the form also shows Shift Date and Shift Label as read-only once the shift starts (#282)
-   Changing a Draft Shift's date or label now renames it to match (also when Start Shift is clicked with the edit unsaved), and the open form follows the new name; a new Shift on the old date no longer fails with a duplicate name
-   Shift status can no longer be forced around the Draft → Running → Completed / Cancelled flow: Start / End / Cancel Shift check the saved status instead of the form's copy, a new or duplicated Shift always starts as Draft, a duplicated Shift takes the current user as Supervisor, and a Running Shift's start time is locked (#240)
-   Stock Entry Shift and joint BOM link searches now respect User Permissions, so a branch-restricted user sees only their branch's shifts, and run as one permission-filtered query instead of one permission check per row (#252)
-   Stock Entry submit always re-checks workstation downtime overlap, and a Downtime Entry that overlaps a shift production entry on the same workstation is rejected; inactive Operators, Rework Types and Rejection Reasons are rejected on save and hidden from their link searches; the standard Rejection Reasons now install as active; Shift aggregate quantities match the Shift summary (#276)
-   Timeline and HTML panels no longer show a 404 dialog on new documents, ignore responses that arrive after switching documents, and stop their animation loop when the form closes (#267)
-   Joint production form: breakup rows write the renamed item field, follow line position, and clear fields that belong to the other joint mode (#270)
-   An invalid time input no longer keeps a stale value behind the field, every client call reports its errors, and a remaining untranslated message is translated (#271)
-   Running tests on a persistent dev bench no longer deletes every Downtime Entry or raw-deletes submitted Stock Entries (#247)
-   The Downtime Reason adoption export no longer sits in the pruned backups folder, and a stale export is removed so reinstall and restore no longer fail (#274)
-   Uninstall removes the app's leftovers, performance-index errors at migrate are raised instead of swallowed, and the layout patch only touches the app's own fields (#275)
-   PEA User can no longer write or delete Die Tool Counter accumulators over REST, and the warning threshold is checked to be within 0–100 even when sent as text (#249)
-   Hand-edited planned-loss rows are now validated: a reversed row, or one outside the shift window, is rejected instead of counting as about 24 hours of loss (#257)
-   Changing a report's From/To Date now re-runs it, once (#244)
-   Reports no longer crash with an unknown column when the Operation and BOM filters are both set (#245)
-   Reports require From and To Date on the server, so an undated run no longer scans all history (#246)
-   Daily Rej Rework Register day totals fall back to `fg_completed_qty` like the rest of the report, fixing PPM (#258)
-   Reason Matrix reports no longer hide quantities behind colliding column names, and their filters run in the query (#262)
-   Daily Strokes SPM uses the correct extra-time fallback, and the "Unassigned" and period labels are translated (#265)
-   Rebuilding rejection rows keeps the finished row's transfer qty in step and restores qty to the correct finished row (#241)
-   Joint production valuation uses company-currency costs instead of BOM-currency costs (#242)
-   Joint BOM loading keeps v16 secondary items, no longer depends on the user's permissions, and stops loading full BOMs per line (#243)
-   The rework pool check compares stock qty instead of UOM qty, and the rework expense account follows the entry's company (#254)
-   "Use Multi-Level BOM" is now reset on the server for every direct BOM Manufacture entry, not only in the form (#268)

## [1.6.0] - 2026-11-06

### Added

-   Operator Daily SPM Report, Item BOM Rejection Hotspots, Item BOM Rework Hotspots, Die Tool Stroke and Maintenance Report and Daily Rej Rework Register now end with an Overall Row: quantities and times are summed, rates (SPM, PPM, Rejection/Rework %, Utilization %) are recomputed from those totals, and figures that cannot be combined are left blank (ADR 0010)
-   The Overall Row renders bold with a plain "Overall" label in every report screen that has one

## [1.5.3] - 2026-11-05

### Fixed

-   Post-Shearing Joint production now builds one source row per input item (summed across BOMs) instead of one per BOM, so a raw material shared by both BOMs no longer gets the same batch allocated twice and fails submit with a negative-stock error; drafts saved with per-BOM source rows now ask for Fetch Items to be run again (#233)

## [1.5.2] - 2026-11-02

### Changed

-   Fetch Items routes only BOM scrap rows whose item belongs to the Scrap item group to the configured Scrap Warehouse; every other BOM scrap-table row (End Pieces) now targets the Work In Progress warehouse, in both Manufacture and Joint fetch flows

## [1.5.1] - 2026-10-30

### Fixed

-   Daily Rej Rework Register **Finished Goods Qty** now shows each defective item's total quantity produced that day, before rejection deduction, instead of its OK quantity

## [1.5.0] - 2026-10-29

### Added

-   Persistent local dev sites (`allow_e2e_tests=1`, non-ephemeral) automatically run full test-data cleanup at Python `before_tests` and after Playwright global teardown; CI ephemeral sites are unchanged

### Fixed

-   Clearing an Actual Start/End time now also clears the committed datetime behind it — previously the stale value would silently save behind an empty input until a new time was entered
-   Cross-day actual-time resolution rolls back a day too: clearing the Actual End time and re-entering an evening time now flips the split date input back off the next day (the resolver previously only rolled forward, so a sticky next-day date input never corrected itself)

## [1.4.2] - 2026-10-29

### Changed

-   Rework Stock Entry **Responsibility Remark** and **Reinspection** multi-selects link to **User** instead of **Employee** (new child tables replace the employee tables; no data migration)

## [1.4.1] - 2026-10-28

### Fixed

-   Playwright rework-lifecycle E2E no longer flakes on “rejects wrong rework source and target routes”: submit validation uses the same fire-and-forget save pattern as other specs, waits for pattern-matched dialogs, and avoids racing debounced rework source sync (#195)

## [1.4.0] - 2026-10-28

### Added

-   Rework entries capture a required **Rework Date** (defaults to today on the form; the operation-performed date of record, so users stop editing `posting_date`/`posting_time` for it) plus optional **Responsibility Remark** and **Reinspection** employee multi-selects (#182)

### Changed

-   Rejection Breakup's Item field is renamed to `custom_pea_rb_item_code` (with a data-preserving rename patch): the unprefixed name let Frappe's child-table filter fallback resolve the Item dashboard's generic `item_code` filter to Rejection Breakup instead of Items, so clicking the Stock Entry connection on an Item listed the wrong entries (#197)
-   The **Rework Register** and **Daily Rework Report** are replaced by a single **Daily Rej Rework Register**: one row per production Rejection Breakup line (Production Date from the Completed Shift, Rejection Reason/Qty/Stage, entry Finished Goods Qty, Rej PPM against the day's total FG), with same-day, same-item rework columns (Rework Qty, operators, hours, Responsibility Remark, Reinspection, Rework PPM) matched from submitted Rework Operations by Rework Date. The legacy reports' Workstation/Operator/Rework Type filters, the daily PPM bar chart, and the Rework Cost column are dropped with them (#178, #183)
-   E2E run optimization: the Playwright suite no longer loads Desk pages to mint CSRF tokens (E2E sites now run with `ignore_csrf: 1`, set automatically for ephemeral sites), tests no longer navigate home before bootstrap or cleanup, Desk navigations return at `domcontentloaded`, CI skips the two asset rebuilds already covered by the workflow's `bench build`, and the E2E workflow shards each Frappe version across two jobs

### Removed

-   The optional **Rejection Reason** and **Operation** fields on rework entries (#177) — defect and defect-origin stage derive from production Rejection Breakup data instead of being re-entered; the Rework Register and Daily Rework Report drop those columns and filters (#190)

## [1.3.2] - 2026-10-23

### Changed

-   Removed archived agent plans/specs/spikes (`docs/superpowers/`); their still-live decisions moved into `CONTEXT.md`, `CLAUDE.md` and the Stock Entry override comments (#169)
-   Removed the test aggregator modules; suites run from their owning test modules directly (#168)
-   Die tool counter `stroke_capacity` sync now rides on the counter's existing atomic UPDATE instead of a separate `set_value` write, removing a DB round-trip from every Stock Entry submit and cancel (#170)

## [1.3.1] - 2026-10-23

### Fixed

-   Opening a submitted Manufacture entry without a Die Tool Item no longer marks the form dirty: the BOM die-tool auto-fill now skips submitted/cancelled documents instead of setting an unsavable value on every load (e2e regression spec included)
-   Test host-parity helpers only clean up custom fields they created, so suite runs no longer delete production-replicated fields (e.g. `Stock Entry.custom_department`) from host benches
-   The clean-site cutover test no longer re-installs legacy time-capture fields that the app's installation removed, keeping post-cutover hosts clean
-   Test BOM helpers set the production-required `BOM.custom_operation` link, so suites pass on host-parity benches where that field is mandatory

## [1.3.0] - 2026-10-23

### Added

-   Manufacture entries with a single BOM require a **Die Tool Item**: auto-filled from the BOM when it names one, otherwise the user picks it and an empty field is rejected at validate; the field is marked required for all shift-based production entries (#163)

### Changed

-   Joint (multi-BOM) Stock Entries no longer require every BOM to share one Die Tool Item; entries submit with a user-chosen die tool when BOMs disagree. The default uses the common value when all BOMs match, otherwise the first BOM in line order (#163)
-   Joint Fetch Items and rejection breakup layout is declared in the form layout (`insert_after` chains) instead of runtime JS repositioning; on Manufacture entries the breakup section now renders after Operation Details (#164)
-   Migration patches carry existing sites to the final layout: joint Fetch Items/rejection section relocation and Manufacture press field reordering (#163, #164)

### Fixed

-   Die tool auto-fill preserves the operator's choice when BOMs disagree (generator exhaustion in `prescribed_die_tool_item`) (#163)
-   Manufacture die tool error escapes the BOM number for `frappe.bold` (#163)

## [1.2.0] - 2026-10-22

### Added

-   Joint Production **Joint Production Line** child table: two or more BOM lines per entry, each with its own gross quantity, rejection quantity, and per-line rejection breakup (#153)
-   Joint Production Fetch Items materializes source, good, rejection, and aggregated scrap rows for every line from one action (#153)
-   Report and Shift pipelines read N line-derived slots for Joint Production entries; BOM and finished-item filters match through line BOMs (#153, #157)

### Changed

-   **Operation** report filter uses resolved operation per Stock Entry (`get_entry_report_operation`): Manufacture matches **Stock Entry Type**; Joint Production matches **custom_pea_operation**. Affects Operator/Workstation Efficiency, Production OEE, item/BOM hotspot reports, and SPM reports (#161)
-   Report formula documentation describes Operation column grouping and filter resolution (`report_formula_conventions.md`, per-report formula files) (#161)
-   Joint Production is redefined for unused-on-site semantics: output composition is unconstrained (same or distinct finished items per line), with a duplicate-recipe guard instead of fixed two-BOM same-item pairing (#153)
-   Joint output side labels generalize to BOM 1…BOM N on good, rejection, and breakup rows (#153)
-   Shift per-BOM stroke and production-minute attribution applies the entry totals to each line's BOM; Shift item summary lists each line's finished item (#153)
-   Stale Joint Production drafts saved before the line table must re-fetch items before submit (#153)
-   Manufacture and Joint Production stroke counters credit **Die Tool Item** from the Stock Entry when set (previously Manufacture credited the finished-good item) (#153)
-   Multi-BOM production entries require a single Die Tool Item across all selected BOMs on save (#153)

### Fixed

-   Stock Entry Shift link search lists Running and Completed shifts newest-first so the current Running shift appears in the first page (#160)
-   **Operator Daily SPM Report** and **Daily Strokes SPM Monitor** populate Operation from **Stock Entry Type** on Manufacture entries (sites that use operation-named types without `custom_pea_operation`); Joint Production entries continue to use the Operation link field

## [1.1.1] - 2026-10-18

### Added

-   Production entry Die Tool Item is set from the BOM when the BOM already names one; a submitted BOM can still record its Die Tool Item (#147, #152)
-   How-to guide for making production entries

### Fixed

-   Joint LH/RH item and rejection-breakup checks compare quantities at the System Settings float precision (#145)
-   Rework quantities, hours, and pending balances use the system float precision; Rework cost and Rework Register cost use the system currency precision (#145)
-   Quantity and currency tolerance follows ERPNext: both sides are rounded with `flt`, and a difference is rejected only when it exceeds one full unit at that precision (#145)

### Changed

-   A shift-based Joint Production run is counted once while each slot's quantity is attributed to its BOM (#151)
-   Domain glossary distinguishes Joint Production from Joint LH/RH Production

## [1.1.0] - 2026-10-09

### Added

-   Joint LH/RH Production Stock Entry Type: one press event for a paired LH and RH BOM, with shared strokes, per-side quantity and rejection, shared-sheet consumption for Shearing, and independent inputs for other operations
-   Rework Type master and Rework Stock Entry Type, with labour time recorded on each Rework Operator row
-   Pending Rework pool, Rework Register, and Pending Rework report
-   Shift-based and stock-only Production Entries: time, loss, stroke, and Standard SPM capture apply only when a Shift is set
-   Completed Shifts accept a longer duration without reopening, regenerating planned losses and rejecting an overlapping Company, Branch, and Department window
-   Downtime Reasons identified by standard codes 00–22, with a one-time conversion of legacy reasons
-   Downtime Entry stop reason links to Downtime Reason; downtime outside planned losses and Loss Entries counts as Machine Downtime
-   Monthly Production OEE Report, one row per Workstation for a calendar month of Production Dates
-   Production OEE loss breakdown for the Downtime Reasons selected in the report filter
-   Operation on production reports without double-counting Joint output
-   Company and Branch warehouse defaults in Production Entry Settings
-   Uninstall removes app-owned Stock Entry Types, the `PEA User` and `PEA Read Only` roles, and their custom DocPerms, and keeps referenced records with a named warning (#144)

### Changed

-   A Shift-based BOM Manufacture entry sets Total Press Strokes from finished quantity
-   Stock Entry department is copied from the selected Shift
-   Rework cost is loaded through a native Additional Cost row and is not an editable Stock Entry field
-   Rework-flagged quantity counts as a quality loss when it is produced; Rework Operations are left out of OEE and utilization
-   Operational reports select entries by the Completed Shift's Production Date
-   OEE Standard SPM is the production-time-weighted average of entries that have both a positive SPM and production time
-   Joint BOM operating cost is applied through native Additional Costs when there is no Work Order

### Upgrade

-   Take a site backup, then run `bench migrate`. The migration adopts a host Downtime Reason DocType in place, converts legacy reasons to standard codes, and removes the legacy time, operator, and workstation custom fields from forms. Frappe can leave the old database columns in place until they are dropped manually.

## [1.0.1] - 2026-10-04

### Added

-   Operator DocType bulk import via standard Frappe import (#75)
-   Select permissions for `PEA User` and `PEA Read Only` across Production Entry App DocTypes (#77)
-   Explicit PEA Read Only report authorization boundary for all app query reports (#78)

### Fixed

-   Frappe row-level permissions enforced on Shift timelines, summaries, aggregates, and production reports (#78)
-   `PEA Read Only` limited to the 18 reports shipped by Production Entry App (#78)
-   PEA User dependency read access for Stock Settings and related filter DocTypes (#78)
-   Stale `DocPerm` / `Custom DocPerm` rows cleaned during upgrades (#78)
-   Die-tool counter reads made side-effect-free; whitelisted Stock Entry payloads and linked-document permissions validated (#78)

### Changed

-   Inaccessible report Link columns render as plain text for `PEA Read Only` users (#78)
-   Shift summary caches partitioned by user; dynamic `frappe.bold` values HTML-escaped (#78)

### Infrastructure

-   Pinned `@playwright/test` to `1.58.2` for Node 18 CI compatibility (#76)

## [1.0.0] - 2026-07-19

### Added

-   v16 compatibility while maintaining v15 support
-   `production_entry_app.compat` module for version detection (`IS_V15`, `IS_V16_OR_GREATER`)
-   `frappe_in_test()` compatibility wrapper for deprecated `frappe.flags.in_test`
-   `has_permission_strict()` for v16-compatible permission checks
-   GitHub Actions CI/E2E workflows updated to test against both v15 and v16
-   Native Frappe role-permission coverage for `PEA User` and `PEA Read Only`
-   `PEA Read Only` read/select DocPerm fixtures for required standard ERPNext read surfaces
-   Read-only report access coverage across all Production Entry App query reports

### Changed

-   Production Entry App now relies on native Frappe Roles, DocPerms, and User Permissions for access control
-   Supported version matrix documents Frappe/ERPNext v15.110+ and v16.20 / v16.21+

### Fixed

-   `PEA Read Only` users can open Stock Entry read flows without write-capable ERPNext roles
-   `PEA Read Only` users can run Production Entry App reports that require Fiscal Year filters
