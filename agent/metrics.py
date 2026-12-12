"""Deterministic produce facts and handbook math.

Query time never invents an adjustment. Promo days already carry the
advertised price and the observed demand response. HB-2.1 drops a store
from a period when the store opened fewer than 60 days before period end.
HB-2.2 keeps promo versus non promo comparisons on those observed totals.

The same functions feed the local shell and ``scripts/generate_dataset.py``,
so a parquet upload and a workbook answer describe one dataset.
"""

from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache

from agent.catalog import (
    DATASET_END,
    DATASET_START,
    MIN_STORE_AGE_DAYS,
    PROMOS,
    SKUS,
    SKUS_BY_ID,
    STORES,
    STORES_BY_ID,
    Promotion,
    Sku,
    Store,
    month_end,
    month_key,
    volume_index,
)


def store_age_days(opened: date, period_end: date) -> int:
    """Days from the open date to the period end. The open date itself counts as day 0."""
    return (period_end - opened).days


def store_is_eligible(opened: date, period_end: date, min_days: int = MIN_STORE_AGE_DAYS) -> bool:
    """HB-2.1. A store must be at least ``min_days`` old on the period end date."""
    if period_end < opened:
        return False
    return store_age_days(opened, period_end) >= min_days


def exclusion_cutoff(period_end: date, min_days: int = MIN_STORE_AGE_DAYS) -> date:
    """Last open date that still clears HB-2.1 for this period end."""
    return period_end - timedelta(days=min_days)


def _fnv(*parts: object, modulo: int = 7) -> int:
    text = "|".join(str(part) for part in parts)
    number = 2166136261
    for char in text:
        number ^= ord(char)
        number = (number * 16777619) & 0xFFFFFFFF
    return number % modulo


def season_factor(sku_id: str, month: int) -> float:
    berries = {5: 1.05, 6: 1.12, 7: 1.22, 8: 1.16, 9: 0.96}
    citrus = {12: 1.16, 1: 1.20, 2: 1.14, 3: 1.05}
    apples = {9: 1.18, 10: 1.24, 11: 1.08}
    if sku_id in {"SKU-BLU", "SKU-STR", "SKU-RAS"}:
        return berries.get(month, 0.92)
    if sku_id == "SKU-NAV":
        return citrus.get(month, 0.86)
    if sku_id == "SKU-HON":
        return apples.get(month, 0.90)
    return 1.0


@lru_cache(maxsize=1)
def promo_index() -> dict[tuple[str, date], Promotion]:
    index: dict[tuple[str, date], Promotion] = {}
    for promo in PROMOS:
        day = promo.start
        while day <= promo.end:
            index[(promo.sku_id, day)] = promo
            day += timedelta(days=1)
    return index


def baseline_dates(promo: Promotion) -> list[date]:
    """N days immediately before the promo, skipping other promo days for the same SKU.

    N is the promo length. HB-3.7. Days outside the dataset are not invented.
    """
    occupied = {
        day
        for (sku_id, day), other in promo_index().items()
        if sku_id == promo.sku_id and other.promo_id != promo.promo_id
    }
    found: list[date] = []
    cursor = promo.start - timedelta(days=1)
    while len(found) < promo.length_days and cursor >= date(2024, 1, 1):
        if cursor not in occupied:
            found.append(cursor)
        cursor -= timedelta(days=1)
    found.reverse()
    return found


def baseline_is_contiguous(days: list[date]) -> bool:
    if not days:
        return False
    return (days[-1] - days[0]).days + 1 == len(days)


def daily_units(store: Store, sku: Sku, day: date, on_promo: bool) -> float:
    weekend = 1.16 if day.weekday() >= 5 else 1.0
    promo_response = 1.38 if on_promo else 1.0
    wobble = 0.98 + _fnv(store.store_id, sku.sku_id, day.toordinal()) * 0.005
    return (
        sku.base_units
        * volume_index(store.store_id)
        * season_factor(sku.sku_id, day.month)
        * weekend
        * promo_response
        * wobble
    )


def unit_price(sku: Sku, on_promo: bool) -> float:
    return round(sku.base_price * (0.90 if on_promo else 1.0), 4)


def shrink_rate(store: Store, day: date) -> float:
    rate = 0.012
    if store.region == "Atlantic":
        rate += 0.0035
    if store.region == "Pacific" and day.year >= 2026:
        rate -= 0.0025
    if store.store_id == "W-122" and day.year >= 2026:
        rate += 0.007
    wobble = 0.96 + _fnv(store.store_id, day.toordinal(), modulo=5) * 0.02
    return max(rate, 0.004) * wobble


def iter_daily_facts():
    """Yield observed daily sales rows from the open date through the dataset end."""
    promos = promo_index()
    day = DATASET_START
    while day <= DATASET_END:
        for store in STORES:
            if day < store.opened:
                continue
            for sku in SKUS:
                promo = promos.get((sku.sku_id, day))
                units = daily_units(store, sku, day, promo is not None)
                price = unit_price(sku, promo is not None)
                net_sales = units * price
                cogs = units * sku.unit_cost
                shrink = net_sales * shrink_rate(store, day)
                yield {
                    "sale_date": day,
                    "store_id": store.store_id,
                    "store_name": store.name,
                    "region": store.region,
                    "opened_on": store.opened,
                    "sku_id": sku.sku_id,
                    "sku_name": sku.name,
                    "units": units,
                    "net_sales": net_sales,
                    "cogs": cogs,
                    "shrink": shrink,
                    "promo_id": promo.promo_id if promo else "",
                    "unit_cost": sku.unit_cost,
                }
        day += timedelta(days=1)


def iter_shipments():
    """Weekly inbound shipments so the Shipment class has facts to ground."""
    day = DATASET_START
    while day.weekday() != 0:
        day += timedelta(days=1)
    while day <= DATASET_END:
        for store in STORES:
            if day < store.opened:
                continue
            for sku in SKUS:
                cases = max(1, int(round(sku.base_units * volume_index(store.store_id) * 7 / 24)))
                yield {
                    "shipment_date": day,
                    "store_id": store.store_id,
                    "sku_id": sku.sku_id,
                    "cases": cases,
                    "received_units": cases * 12,
                }
        day += timedelta(days=7)


class _Bucket:
    __slots__ = ("units", "net_sales", "cogs", "shrink")

    def __init__(self) -> None:
        self.units = 0.0
        self.net_sales = 0.0
        self.cogs = 0.0
        self.shrink = 0.0

    def add(self, units: float, net_sales: float, cogs: float, shrink: float) -> None:
        self.units += units
        self.net_sales += net_sales
        self.cogs += cogs
        self.shrink += shrink


@lru_cache(maxsize=1)
def _windows() -> tuple[dict[str, _Bucket], dict[tuple[str, str], _Bucket], dict[tuple[str, str], _Bucket]]:
    """Monthly store/sku totals, plus promo and baseline totals by store."""
    monthly: dict[tuple[str, str, str], _Bucket] = {}
    promo_totals = {promo.promo_id: {} for promo in PROMOS}
    baseline_totals = {promo.promo_id: {} for promo in PROMOS}
    baseline_by_promo = {promo.promo_id: set(baseline_dates(promo)) for promo in PROMOS}
    promo_days = {
        promo.promo_id: {promo.start + timedelta(days=offset) for offset in range(promo.length_days)}
        for promo in PROMOS
    }

    for fact in iter_daily_facts():
        key = (month_key(fact["sale_date"]), fact["store_id"], fact["sku_id"])
        bucket = monthly.get(key)
        if bucket is None:
            bucket = _Bucket()
            monthly[key] = bucket
        bucket.add(fact["units"], fact["net_sales"], fact["cogs"], fact["shrink"])

        for promo in PROMOS:
            if fact["sku_id"] != promo.sku_id:
                continue
            if fact["sale_date"] in promo_days[promo.promo_id]:
                target = promo_totals[promo.promo_id]
            elif fact["sale_date"] in baseline_by_promo[promo.promo_id]:
                target = baseline_totals[promo.promo_id]
            else:
                continue
            store_bucket = target.get(fact["store_id"])
            if store_bucket is None:
                store_bucket = _Bucket()
                target[fact["store_id"]] = store_bucket
            store_bucket.add(fact["units"], fact["net_sales"], fact["cogs"], fact["shrink"])

    return monthly, promo_totals, baseline_totals


def _money(value: float) -> float:
    return round(value + 0.0, 2)


def _units(value: float) -> float:
    return round(value + 0.0, 2)


def raw_month_metric(month: str, metric: str = "net_sales", sku_id: str | None = None) -> float:
    """Month total before HB-2.1. Includes stores the governed sheets then drop."""
    monthly, _, _ = _windows()
    total = 0.0
    for (bucket_month, _store_id, bucket_sku), bucket in monthly.items():
        if bucket_month != month:
            continue
        if sku_id and bucket_sku != sku_id:
            continue
        total += getattr(bucket, metric)
    return total


def raw_promo_net_sales(promo_id: str, store_id: str | None = None) -> float:
    """Observed promo window sales before the eligibility filter."""
    _, promo_totals, _ = _windows()
    buckets = promo_totals[promo_id]
    if store_id is not None:
        bucket = buckets.get(store_id)
        return 0.0 if bucket is None else bucket.net_sales
    return sum(bucket.net_sales for bucket in buckets.values())


def eligible_stores(period_end: date) -> list[Store]:
    return [store for store in STORES if store_is_eligible(store.opened, period_end)]


def month_totals(month: str, metric: str = "net_sales") -> float:
    """Governed month total. HB-2.1 is applied at month end."""
    year, month_number = int(month[:4]), int(month[5:7])
    period_end = month_end(year, month_number)
    allowed = {store.store_id for store in eligible_stores(period_end)}
    monthly, _, _ = _windows()
    total = 0.0
    for (bucket_month, store_id, _sku_id), bucket in monthly.items():
        if bucket_month != month or store_id not in allowed:
            continue
        total += getattr(bucket, metric)
    return total


def top_sku_rows(month: str = "2026-06") -> list[dict]:
    year, month_number = int(month[:4]), int(month[5:7])
    period_end = month_end(year, month_number)
    allowed = {store.store_id for store in eligible_stores(period_end)}
    monthly, _, _ = _windows()
    rolled: dict[str, _Bucket] = {}
    for (bucket_month, store_id, sku_id), bucket in monthly.items():
        if bucket_month != month or store_id not in allowed:
            continue
        rolled.setdefault(sku_id, _Bucket()).add(bucket.units, bucket.net_sales, bucket.cogs, bucket.shrink)
    rows = []
    for sku in SKUS:
        bucket = rolled.get(sku.sku_id, _Bucket())
        units = _units(bucket.units)
        net_sales = _money(bucket.net_sales)
        rows.append(
            {
                "sku_id": sku.sku_id,
                "sku_name": sku.name,
                "units": units,
                "net_sales": net_sales,
                "unit_cost": sku.unit_cost,
                "shrink": _money(bucket.shrink),
            }
        )
    rows.sort(key=lambda row: (-(row["net_sales"] - row["units"] * row["unit_cost"]), row["sku_name"]))
    return rows


def promo_store_rows(promo: Promotion) -> list[dict]:
    """Eligible stores only. Comparison uses observed promo and baseline totals (HB-2.2)."""
    allowed = eligible_stores(promo.end)
    _, promo_totals, baseline_totals = _windows()
    sku = SKUS_BY_ID[promo.sku_id]
    rows = []
    for store in sorted(allowed, key=lambda item: item.store_id):
        promo_bucket = promo_totals[promo.promo_id].get(store.store_id, _Bucket())
        base_bucket = baseline_totals[promo.promo_id].get(store.store_id, _Bucket())
        rows.append(
            {
                "store_id": store.store_id,
                "store_name": store.name,
                "region": store.region,
                "promo_sales": _money(promo_bucket.net_sales),
                "baseline_sales": _money(base_bucket.net_sales),
                "promo_units": _units(promo_bucket.units),
                "baseline_units": _units(base_bucket.units),
                "promo_days": promo.length_days,
                "unit_cost": sku.unit_cost,
                "sku_id": sku.sku_id,
                "sku_name": sku.name,
            }
        )
    return rows


def promo_network_row(promo: Promotion) -> dict:
    rows = promo_store_rows(promo)
    return {
        "promo": promo,
        "store_count": len(rows),
        "promo_sales": _money(sum(row["promo_sales"] for row in rows)),
        "baseline_sales": _money(sum(row["baseline_sales"] for row in rows)),
        "promo_units": _units(sum(row["promo_units"] for row in rows)),
        "baseline_units": _units(sum(row["baseline_units"] for row in rows)),
        "promo_days": promo.length_days,
        "unit_cost": SKUS_BY_ID[promo.sku_id].unit_cost,
        "sku_name": SKUS_BY_ID[promo.sku_id].name,
    }


def trend_rows(metric: str = "net_sales") -> list[dict]:
    rows = []
    for start in _month_starts():
        key = month_key(start)
        rows.append({"month": key, "value": _money(month_totals(key, metric)), "metric": metric})
    return rows


def _month_starts() -> list[date]:
    from agent.catalog import month_starts

    return month_starts()


def h1_shrink(year: int) -> tuple[dict[str, float], dict[str, float]]:
    """Governed H1 shrink dollars by region and by store. Each month uses its own period end."""
    by_region = {region: 0.0 for region in ("Atlantic", "Central", "Mountain", "Pacific")}
    by_store = {store.store_id: 0.0 for store in STORES}
    monthly, _, _ = _windows()
    for month_number in range(1, 7):
        period_end = month_end(year, month_number)
        allowed = {store.store_id for store in eligible_stores(period_end)}
        month = f"{year:04d}-{month_number:02d}"
        for (bucket_month, store_id, _sku_id), bucket in monthly.items():
            if bucket_month != month or store_id not in allowed:
                continue
            by_store[store_id] += bucket.shrink
            by_region[STORES_BY_ID[store_id].region] += bucket.shrink
    return (
        {key: _money(value) for key, value in by_region.items()},
        {key: _money(value) for key, value in by_store.items()},
    )


def exception_rows() -> list[dict]:
    """Stores that fail HB-2.1 inside the published dataset window."""
    rows = []
    for start in _month_starts():
        period_end = month_end(start.year, start.month)
        for store in STORES:
            if store.opened > period_end:
                continue
            if store_is_eligible(store.opened, period_end):
                continue
            rows.append(
                {
                    "store_id": store.store_id,
                    "store_name": store.name,
                    "region": store.region,
                    "opened": store.opened.isoformat(),
                    "period": month_key(start),
                    "period_end": period_end.isoformat(),
                    "age_days": store_age_days(store.opened, period_end),
                    "rule": "HB-2.1",
                    "action": "Excluded",
                }
            )
    return rows
