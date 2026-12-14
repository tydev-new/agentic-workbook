# Merchandising Handbook HB-2.2

| Field | Value |
| :--- | :--- |
| Rulebook | HB-2.2 |
| Owner | Merchandising Domain Owner |
| Status | Pending approval |
| Effective | 2026-12-10 |

Update to HB-2.1 with 2 changes: the new store exclusion grows from 60 to 90 days, and promo lift becomes net margin adjusted with a 10% minimum gross margin.

## Rules

1. **R1 New store exclusion.** Stores opened fewer than 90 days before the reference date are left out of promo metrics.
2. **R2 Promo lift.** Net margin adjusted lift: gain in margin dollars over base margin dollars. SKUs under 10% gross margin are left out.
3. **R3 Large refresh approval.** Scheduled refreshes that touch more than 50 stores need Merchandising Manager approval.
4. **R4 Role access scopes.** Each role reads only the tables, rows and columns in its scope, and every role is read only.

## Access scopes

| Role | IAM role | Rows | Cost and margin columns |
| :--- | :--- | :--- | :--- |
| Merchandising Analyst | wb-merchandising-readonly | All 4 regions | Hidden |
| Store Ops (West) | wb-storeops-west-readonly | West region only | Hidden |
| Finance | wb-finance-readonly | All 4 regions | Gross Margin % and Net Margin $ unlocked |

## Parameters

* new_store_exclusion_days: 90
* promo_lift_mode: net_margin_adjusted_lift
* min_gross_margin_pct: 0.1
