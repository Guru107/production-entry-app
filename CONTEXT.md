# Production Entry

This context records physical production performed during a Shift, including material consumption,
outputs, quality quantities, elapsed time, losses, and press strokes.

## Language

**Production Entry**:
A record of one physical production operation and its material, output, quality, time, loss, and stroke facts.
_Avoid_: Manufacturing entry, operation entry

**Shift-based Production Entry**:
A Manufacture, Joint LH/RH Production, or Joint Production entry with `custom_pea_shift` set. Captures time,
resources, losses, rejection, strokes, and metrics in addition to stock.
_Avoid_: Full production entry, supervised entry

**Stock-only Production Entry**:
A Manufacture, Joint LH/RH Production, or Joint Production entry with no Shift. Records inventory from BOM(s)
and fetch-items only. Excluded from Shift summaries and Production Date Range.
_Avoid_: Non-shift manufacturing entry, simple stock manufacture

**Joint LH/RH Production**:
One physical stamping operation that produces paired LH and RH outputs while tracking each side's
gross quantity and rejection quantity separately. It is always two selected BOMs — one LH and one RH —
under one shared production event (one Repack Stock Entry) that records time, loss, utilization, and
total press strokes once. For Shearing, both sides consume a common raw material sheet. For any other
Operation (post-Shearing), each side's BOM-derived input quantities are computed independently; an input
item shared by both sides is posted as one source row with the summed quantity (so batch picks cannot overlap). Operational validation classifies Joint LH/RH Production from
selected Stock Entry Type `custom_pea_joint_lh_rh_production`; submitted-entry reports join or
batch-enrich the Stock Entry Type flag before classifying Repack entries.
_Avoid_: Joint Production, combined production, dual production

**Joint Production**:
One run of two or more BOM recipes on one shared Operation and time. Each line keeps its own gross
quantity and rejection quantity and computes its own BOM's input quantities independently for every Operation;
post-Shearing source rows are merged per input item across lines (one row, summed quantity). Lines may produce the same finished item or distinct finished
items; the output composition is not constrained. A line that repeats another line's finished item and
input items is one line, not two. A run that uses only one BOM is a Manufacture Production Entry. The
Stock Entry Type is Joint Production.
_Avoid_: Joint LH/RH Production, BOM 1/BOM 2 slots, standard-sheet slot, end-piece slot

**Joint Production Line**:
A child row of a Joint Production entry naming one BOM, its gross quantity, and its rejection quantity.
Two or more lines share the entry's Operation, Die Tool Item, time, and Total Press Strokes; the strokes
count once for the run, not per line.
_Avoid_: Side, slot, LH/RH header pair

**End Piece**:
A raw-material item produced as scrap by a shearing BOM. It may come from that part's own standard-sheet
BOM or from another part's shearing BOMs, including an LH and RH pair such as `BOM-0101EW506320NSHR-003`
and `BOM-0101EW506310NSHR-003` producing `0101EW506180NEP`. A later production run consumes it from WIP.
The entry that consumes it does not manufacture it. Fetch Items routes End Piece scrap rows to the Work In
Progress warehouse; only scrap rows whose item belongs to the Scrap item group go to the Scrap Warehouse.
_Avoid_: Second finished output, remnant consumed inside the entry that creates it

**Total Press Strokes**:
The number of physical strokes recorded on a Production Entry. A Shift-based normal Manufacture entry that
uses a BOM sets this from `fg_completed_qty`, and the value must be greater than zero. Manufacture without a
BOM keeps an entered stroke count because ERPNext clears `fg_completed_qty`. Joint LH/RH Production and
Joint Production each enter one stroke count for the shared operation; that count may differ from either
BOM's quantity because one stroke may produce multiple parts. The operator enters the count. Stock-only
Production Entries do not keep the field.
_Avoid_: Optional stroke count on BOM Manufacture, zero strokes on shift-based BOM Manufacture

**BOM Sheet Capacity**:
The BOM quantity is the maximum total number of parts that can be produced from the raw-material quantity recorded
in that BOM. In Shearing Joint LH/RH Production, each side consumes its proportional share of the common raw material,
and the LH and RH shares are added: `side gross quantity x BOM raw-material quantity / BOM quantity`.
Post-Shearing Joint LH/RH Production, and Joint Production for every Operation, scale each BOM's inputs from
that BOM's gross quantity alone.
_Avoid_: Per-side sheet count, shared maximum consumption

**Production-Owned Joint Metadata**:
`BOM.custom_operation` and `Stock Entry.custom_stock_entry_purpose` are owned by the production ERPNext
instance. This app does not ship those Custom Fields; bench and test environments copy them as one-time
setup so operation-aware Joint LH/RH Production, Joint Production, and purpose-dependent UI can run. Production-parity sites already
have the fields.
_Avoid_: App-shipped BOM operation field, duplicate PEA purpose field

**Whole-number Scrap Boundary**:
Joint LH/RH Production and Joint Production aggregate scrap by item before rounding whole-number UOMs with half-up rounding. A positive
aggregate below `0.5` rounds to zero and is omitted because native Stock Entry rows cannot represent zero quantity;
its calculated value remains allocated to the joint outputs. For a positive rounded quantity, the rate is
recalculated so the pre-round aggregate scrap value is preserved.
_Avoid_: Per-side rounding, zero-quantity scrap row

**Production Date**:
The `shift_date` of the Completed Shift to which a submitted Production Entry belongs. Operational reports use
this date for range membership and period grouping, regardless of the Stock Entry posting date.
_Avoid_: Posting date, transaction date

**Production Date Range**:
An inclusive From Date and To Date that selects Completed Shifts by Production Date and, through them, their
submitted Production Entries. Entries without a Shift and entries belonging to non-Completed Shifts are excluded.
_Avoid_: Posting-date range, entry-date range

**Shift Duration Extension**:
The only edit a Completed Shift accepts: a larger `shift_duration`. Nothing else may change, the duration
may not shrink, Planned Losses are regenerated for the longer window, and the new window must not overlap
another non-cancelled Shift of the same Company, Branch and Department. Status stays Completed.
_Avoid_: Reopening a shift, editing a completed shift

**Late Entry**:
A Stock Entry submitted against a Completed Shift. Completed Shifts still accept Stock Entries; submit stamps
`custom_pea_is_late_entry` from the Shift's status-at-submit, and the entry counts in the Shift summary's
`late_entry_count`.
_Avoid_: Shift reopening, backdated production entry

**Rework Operation**:
A native Material Transfer Stock Entry, using the configured rework Stock Entry Type, that moves successfully
reworked quantity from the Rejection Warehouse to the good warehouse and loads its labour cost onto that stock
through one native additional-cost row. It records the Rework Type, Workstation, and named Operators, each with
their own working Actual Start and Actual End. Labour cost and the rework hours in the Daily Rej Rework
Register use the sum of those
per-operator windows against the Workstation hour rate. It is not managed through Shift: selecting the rework
Stock Entry Type drops any Shift link together with the planned window, late-entry flag and loss links derived
from it. The production instance owns `Stock Entry.branch`, so the source Rejection Warehouse resolves from the
Company/Branch defaults; only hosts without that field (test environments) fall back to an explicitly set
warehouse marked as rejected. Quantity not reworked stays in the Rejection Warehouse. See ADR 0002.
_Avoid_: Rework entry document type, rework repack

**Rework Type**:
Master data naming the corrective operation performed on rework-flagged parts, such as Deburring. It may name a
default Workstation. It is distinct from a Rejection Reason, which records why a part was rejected.
_Avoid_: Rejection reason, rework reason

**Pending Rework Pool**:
The derived quantity awaiting rework, keyed by Company, Branch and Item: rework-flagged quantity from submitted
Production Entries of that Company and Branch minus quantity consumed by submitted Rework Operations of the same
Company and Branch. It is fungible per item within a Company and Branch — Rework Operations do not attribute parts
back to source entries, and never consume another Company's or Branch's pool. Branch scoping applies only where the
host-owned `Stock Entry.branch` exists (see Branch Ownership Handoff); without it the pool is per Company. A blank
branch is its own bucket: a Rework Operation without a Branch draws only on it, and its over-consumption error names
the bucket and hints to set Branch. Blank-item breakup rows are valid only when the Stock Entry has one rejected Item;
multi-item rejections must name the Item on each breakup row so the pool cannot silently fan out or drop quantity.
Manual scrap write-offs do not drain it, so reports show it beside the actual Rejection Warehouse balance.
_Avoid_: Rework backlog document, rework warehouse balance

**Rejection Warehouse**:
The warehouse that quarantines rejected units. They stay finished goods carrying full FG valuation rather than
being written off like scrap; their value follows the stock into this warehouse. Rework Operations move reworked
quantity back out (ADR 0002).
_Avoid_: Scrap warehouse, rejection write-off

**Branch Ownership Handoff**:
Production Entry App owns `Shift.branch` only. The production ERPNext instance owns any `Stock Entry.branch`,
`Stock Entry Detail.branch`, and accounting-dimension branch fields. When a linked Shift is selected, the app
copies `Shift.branch` to `Stock Entry.branch` only if that host-owned field already exists; otherwise it skips
the handoff safely and leaves branch/header-detail synchronization to the production instance. Reports read
through `frappe.qb`/`frappe.get_all`, which bypass native User Permissions, so they remain cross-branch visible
by design; app-side branch filtering of reports is rejected. The one exception is Pending Rework, which has a
Branch column: it hides other branches' rows from users with a Branch User Permission, because Frappe does that
through the column on v16 but not reliably on v15. Rows without a Branch stay visible.
_Avoid_: App-created Stock Entry Branch field, app-owned detail branch sync, legacy branch-field migration

**Right-First-Time Quality**:
The OEE Quality convention in which rework-flagged quantity counts as a quality loss at production time, in both
normal Manufacture, Joint LH/RH Production, and Joint Production, because the part was not good on its first pass. Rework Operations
themselves are excluded from OEE and utilization.
_Avoid_: Scrap-only quality, mode-specific rework treatment

**Downtime Entry**:
A workstation stop with a start, an end, and a linked Downtime Reason. From Time must be before To Time. It may
name a Shift. It is a different record from a Loss Entry.
_Avoid_: native Select stop reason, production loss

**Machine Downtime**:
The minutes of a Downtime Entry on a workstation during a Completed Shift that are outside planned Shift losses
and outside Loss Entries on Production Entries. Each minute counts once.
_Avoid_: the whole idle shift, Downtime Reason

**Downtime Reason**:
Master data naming the cause of planned or unplanned lost time. Identified by a short standard code that is the
record's identity; carries an editable human-readable description. Shift planned losses and Production Entry
unplanned losses reference reasons by code. The standard set spans codes 00-22; a reason a standard code cannot
name keeps its identity with a free code from 23-98 and its legacy text as the description, while restatements of
standard causes merge into their standard code. Reasons outside the standard set can be removed; entries that
referenced a removed reason resolve to Other (00).
_Avoid_: reason name as identity, free-text reason

**OEE available time**:
The shift time a Production OEE Report row can run in: each Shift of the row's Production Entries, plus each
Completed Shift whose Machine Downtime the row counts, less planned losses. Shifts reached only through Downtime
Entries with no Shift link add the union of their windows, so each clock minute counts once.
_Avoid_: every Completed Shift that day, summing the overlapping shifts reached only through unlinked Downtime Entries

**OEE running time**:
Time counted as actual production. It is zero when the workstation has no Production Entry. When Production
Entries exist, it is the OEE available time remaining after Production Entry losses and Machine Downtime.
_Avoid_: Shift duration

**OEE Standard SPM**:
The reference strokes-per-minute rate on a Production OEE Report row. It is the production-time-weighted average of
Production Entry standard SPM values that have both a positive SPM and positive production time; when no entry
contributes, it is the Workstation's standard SPM.
_Avoid_: first-entry SPM, entry SPM with zero production time, entry SPM ignored when it has production time

**Strokes Required**:
The target stroke count for OEE running time on a Production OEE Report row
(`OEE running time × OEE Standard SPM × 60`). It is zero whenever OEE running time is zero.
_Avoid_: shift capacity strokes, workstation-rate strokes with no running time

**OEE Loss Breakdown**:
The per-reason split of loss time in the Production OEE Report, one column pair per reason chosen in the report
filter. With no reasons chosen, the report shows only the grand total of loss time, not a breakdown.
_Avoid_: fixed loss buckets, fixed loss-type columns

**Monthly Production OEE Report**:
A Script Report with one row per Workstation for one calendar month of Production Dates. It sums the same bases
the Production OEE Report uses for each day (available time, running time, strokes, quality quantities, rejection,
Machine Downtime, and OEE Loss Breakdown hours), keeps OEE Standard SPM production-time-weighted across the
month, then recomputes Availability, Quality, Productivity, and OEE from those month totals. Downtime-only
Production Dates are included. It ends with an Overall Row across all Workstations.
_Avoid_: average of daily OEE percentages, posting-date month, plant-wide OEE average

**Overall Row**:
The bold last row of a report, labelled "Overall", that summarises everything the report's filters match, including
unassigned Operators and Workstations. Quantities and times in it are summed; rates and percentages are computed from
those totals, never added or averaged across rows; a figure that cannot be combined across rows is left blank. Pareto
reports and Pending Rework have none.
_Avoid_: Total row, grand total, footer row, average row, subtotal

## Warehouse defaults

Production Entry Settings holds one warehouse-default row per Company and Branch. A Shift's explicit
warehouse values take precedence over its matching settings row; there is no global fallback. New Shifts
copy only missing values. Existing Shifts keep their chosen warehouses when settings change.

Production consumption defaults to WIP, not the Raw Material Warehouse. Both Fetch Items flows preserve
explicit source/target headers, route rejection to the Rejection Warehouse, scrap rows whose item belongs
to the Scrap item group to the Scrap Warehouse and every other BOM scrap-table row (End Pieces) to the
Work In Progress warehouse, and fail clearly when a required destination is missing. Every configured
warehouse must belong to the selected Company. Work Order-backed flows, including those linked to a Shift,
keep ERPNext's native warehouse configuration. Fetch Items does not introduce a save/submit override of
manually selected row warehouses. Selecting a Shift without WIP still supplies company, branch and dates; missing warehouses
are required only when fetching rows that need them. Raw Material Warehouse remains Shift context;
production consumes from WIP, not directly from the Raw Material Warehouse.

The trade-off is explicit branch setup instead of a convenient but unsafe global fallback. Small, indexed
settings lookups are resolved per request, avoiding stale cached defaults and historical data rewrites.

## Native integration boundary

The app runs on the native Stock Entry lifecycle and deviates from Frappe and ERPNext behaviour only at the
seams recorded in ADR 0003: the client form (Fetch Items replaces Get Items, BOM fields only for Manufacture,
mode switches clear rows), app-materialised joint rows with operation-aware Shearing versus post-Shearing
material plans and BOM-weighted manual valuation, Stock Entry Type flags with one shipped type for Joint LH/RH Production and one for Joint Production, rework
hooks with Item-row locking, and Company/Branch warehouse defaults for direct Manufacture and joint Fetch
Items.
