# Merchandising Handbook HB-2.1

| Field | Value |
| :--- | :--- |
| Rulebook | HB-2.1 |
| Owner | Merchandising Domain Owner |
| Status | Published |
| Effective | 2026-09-15 |

Baseline handbook. 60 day new store exclusion and gross unit lift.

## Rules

1. **R1 New store exclusion.** Stores opened fewer than 60 days before the reference date are left out of promo metrics.
2. **R2 Promo lift.** Gross unit lift: promo units divided by base units, minus 1, across all SKUs.
3. **R3 Large refresh approval.** Scheduled refreshes that touch more than 50 stores need Merchandising Manager approval.
4. **R4 Role access scopes.** Each role reads only the tables, rows and columns in its scope, and every role is read only.

## Access scopes

| Role | IAM role | Rows | Cost and margin columns |
| :--- | :--- | :--- | :--- |
| Merchandising Analyst | wb-merchandising-readonly | All 4 regions | Hidden |
| Store Ops (West) | wb-storeops-west-readonly | West region only | Hidden |
| Finance | wb-finance-readonly | All 4 regions | Gross Margin % and Net Margin $ unlocked |

## Parameters

* new_store_exclusion_days: 60
* promo_lift_mode: gross_unit_lift
* min_gross_margin_pct: none
