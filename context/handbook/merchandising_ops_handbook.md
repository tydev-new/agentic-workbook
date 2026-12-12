# Merchandising Operations Handbook

This handbook is the governed rule set for AgenticWorkbook. The deterministic shell applies it before any number is written to Google Sheets or Microsoft Excel. A model may explain a result. It may not replace a rule, a formula, or a lineage row.

Scope of the published dataset: 25 stores, 12 produce SKUs, daily facts from 2025-01-01 through 2026-06-30, and 8 promotions. The as of timestamp for this demo is 2026-06-30T23:59:59Z.

## HB-1.1 Produce scope

Reporting covers the produce department only. The governed SKU list is Bananas, Strawberries 1lb, Blueberries 1pt, Hass Avocados, Honeycrisp Apples, Roma Tomatoes, Baby Spinach 5oz, Seedless Grapes, Navel Oranges, Organic Carrots 2lb, Raspberries 6oz, and Red Bell Peppers. Grocery, meat, and floral are out of scope.

## HB-1.2 Currency and units

Money is USD. Units are the retail selling unit for the SKU (lb, each, pint, or bag). Do not mix case counts into a sales total. Case counts belong on shipments.

## HB-1.3 Calendar

Months are calendar months. The trend window is 2025-01 through 2026-06 inclusive. A period end is the last calendar day of the period. For a promotion, the period end is the promotion end date.

## HB-1.4 Grain

Daily sales facts join to store, product, and promotion dimensions. A day is in a promotion when the date is inside the promotion start and end dates, inclusive, and the SKU matches.

## HB-2.1 New store exclusion

Exclude a store from a reporting period when it opened fewer than 60 days before the period end. Age is the number of days from the open date to the period end. A store that is exactly 60 days old on the period end is included.

W-128 Cedar Opening opened on 2026-05-11. On 2026-06-30 its age is 50 days, so June 2026 excludes it. On 2026-05-31 its age is 20 days, so May 2026 excludes it. The exclusion is a date test, not a hardcoded store id, so any later opening is treated the same way.

## HB-2.2 Transparent promo comparison

Compare a promotion with the non promo window using observed sales only. Do not apply ad hoc weather, cannibalization, holiday, or baseline adjustments. Lift is the promo daily rate divided by the comparison daily rate, minus 1. The comparison window is the same number of days immediately before the promotion, for the same SKU and the same eligible stores, skipping days that belong to another promotion of that SKU.

The synthetic facts already contain the advertised promo price and the observed demand response. The query must not apply that response a second time.

## HB-2.3 Comparable stores

A store contributes to a month only when HB-2.1 passes at that month's period end. Partial history after opening stays out of the month until the store clears the 60 day window. Once the store is eligible, the whole month is included.

## HB-2.4 Region rollup

Regions are Pacific, Mountain, Central, and Atlantic. A region total sums eligible stores only. A region is never reweighted to hide a missing store.

## HB-3.1 Revenue

Net sales are dollars after discounts and before tax. The column is `net_sales`.

## HB-3.2 Units

Units sold use the column `units`. Do not convert units to cases in a sales exhibit.

## HB-3.3 Cost

Cost of goods sold uses the column `cogs`. Unit cost is the SKU standard cost. A promotion does not restate cost.

## HB-3.4 Gross margin dollars

Gross margin dollars equal net sales minus cost. Do not blend in a store that failed HB-2.1. On the workbook, margin is a live formula, `=E2-I2*K2` or `=C2-F2`, so the cell stays tied to its inputs.

## HB-3.5 Gross margin rate

Gross margin rate is gross margin dollars divided by net sales. When net sales are 0, leave the rate blank rather than writing a zero that looks like a measured rate.

## HB-3.6 Shrink

Shrink is retail shrink dollars in the column `shrink`. Shrink rate is shrink divided by net sales. Year over year shrink compares the same calendar span. For this dataset that span is H1, January through June, and each month still applies HB-2.1 on its own period end.

## HB-3.7 Promo lift

For one promotion, let N be the number of days in the promotion. Baseline days are the N days immediately before the start, skipping other promotion days for the same SKU. Promo rate is mean daily net sales during the promotion. Baseline rate is mean daily net sales on the baseline days. Lift equals promo rate divided by baseline rate, minus 1. The workbook writes that identity as `=B2/C2-1` on the summed dollars of equal length windows.

## HB-3.8 Promo margin

Promo gross margin uses actual units and the standard unit cost during the promo window. Do not restate cost to protect the margin rate. A lower price can compress the rate while margin dollars still rise on volume. Report both.

## HB-4.1 Provenance

Every raw number written to a sheet is a formula `=value+N("...")`. The note inside `N` reads `AWS Context: <table> | <metric> | <scope> | <rules> | <timestamp> | _lineage`. The formula stays within Excel's 255 character formula limit. Quotes inside the note are doubled. Derived cells use live spreadsheet formulas such as `=I2/G2`, `=B2/C2-1`, `=E2-I2*K2`, and `=SUM(...)`.

## HB-4.2 Lineage

Every apply appends rows to the hidden `_lineage` tab and never overwrites prior rows. The columns are `applied_at_utc`, `user_email`, `target_tab`, `prompt`, `step`, `as_of_utc`, `row_count`, `handbook_rules`, `source`, and `sql`. The client stamps `applied_at_utc` and the OIDC `user_email` at apply time. An older 6 column header is migrated in place before the new rows are appended.

## HB-4.3 No manual overrides

The agent does not write an "adjusted" figure. Stores that fail HB-2.1 are listed on an Exceptions tab with the rule id, the open date, the period end, and the age in days.

## HB-4.4 Observability

Each run is traceable in CloudWatch GenAI Observability. The lineage row records the handbook rule ids, the source table, and the governed SQL (AWS Context ExecuteSql over Glue) that supports the result. Local mode evaluates that same SQL's rules in process so a demo can run before credentials exist. Context mode runs ExecuteSql and does not silently fall back.
