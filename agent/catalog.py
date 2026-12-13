"""Governed merchandising dimensions for the AgenticWorkbook demo.

The catalog is synthetic. Identifiers are stable so the dataset generator,
the deterministic shell, and the handbook all describe the same stores,
products, and promotions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta


DATASET_START = date(2025, 1, 1)
DATASET_END = date(2026, 6, 30)
AS_OF_UTC = "2026-06-30T23:59:59Z"
MIN_STORE_AGE_DAYS = 60

W128_ID = "W-128"
W128_OPENED = date(2026, 5, 11)


@dataclass(frozen=True)
class Store:
    store_id: str
    name: str
    region: str
    city: str
    opened: date

    @property
    def label(self) -> str:
        return f"{self.store_id} {self.name}"


@dataclass(frozen=True)
class Sku:
    sku_id: str
    name: str
    unit: str
    base_price: float
    cost_ratio: float
    base_units: float

    @property
    def unit_cost(self) -> float:
        return round(self.base_price * self.cost_ratio, 4)


@dataclass(frozen=True)
class Promotion:
    promo_id: str
    name: str
    sku_id: str
    start: date
    end: date

    @property
    def length_days(self) -> int:
        return (self.end - self.start).days + 1


def _store(store_id: str, name: str, region: str, city: str, opened: str) -> Store:
    return Store(store_id, name, region, city, date.fromisoformat(opened))


STORES: tuple[Store, ...] = (
    _store("W-101", "Harbor Market", "Pacific", "Seattle", "2016-03-04"),
    _store("W-102", "Rainier Fresh", "Pacific", "Tacoma", "2017-06-15"),
    _store("W-103", "Sound Produce", "Pacific", "Bellevue", "2018-01-20"),
    _store("W-104", "Cascade Greens", "Pacific", "Portland", "2015-11-02"),
    _store("W-105", "Willamette Market", "Pacific", "Eugene", "2019-04-08"),
    _store("W-106", "Bay Basket", "Pacific", "San Francisco", "2014-08-19"),
    _store("W-107", "Front Range", "Mountain", "Denver", "2016-05-12"),
    _store("W-108", "Wasatch Produce", "Mountain", "Salt Lake City", "2018-09-01"),
    _store("W-109", "Foothill Market", "Mountain", "Boulder", "2017-02-14"),
    _store("W-110", "Mesa Greens", "Mountain", "Albuquerque", "2019-07-22"),
    _store("W-111", "Peak Produce", "Mountain", "Colorado Springs", "2015-10-30"),
    _store("W-112", "Valley Basket", "Mountain", "Boise", "2020-03-03"),
    _store("W-113", "Lakeshore", "Central", "Chicago", "2014-04-11"),
    _store("W-114", "Prairie Market", "Central", "Minneapolis", "2016-08-09"),
    _store("W-115", "River City", "Central", "St. Louis", "2018-12-01"),
    _store("W-116", "Crossroads", "Central", "Kansas City", "2017-05-18"),
    _store("W-117", "Heartland", "Central", "Des Moines", "2019-01-25"),
    _store("W-118", "Great Lakes", "Central", "Milwaukee", "2015-06-06"),
    _store("W-119", "Harbor East", "Atlantic", "Boston", "2013-09-14"),
    _store("W-120", "Piedmont", "Atlantic", "Charlotte", "2016-11-21"),
    _store("W-121", "Capital Greens", "Atlantic", "Washington", "2014-02-02"),
    _store("W-122", "Midtown Produce", "Atlantic", "Atlanta", "2018-03-17"),
    _store("W-123", "Liberty Market", "Atlantic", "Philadelphia", "2017-10-05"),
    _store("W-124", "Tidewater", "Atlantic", "Richmond", "2019-08-28"),
    _store(W128_ID, "Cedar Opening", "Atlantic", "Cedar Grove", "2026-05-11"),
)

SKUS: tuple[Sku, ...] = (
    Sku("SKU-BAN", "Bananas", "lb", 0.69, 0.62, 420),
    Sku("SKU-STR", "Strawberries 1lb", "each", 3.49, 0.58, 86),
    Sku("SKU-BLU", "Blueberries 1pt", "each", 3.99, 0.55, 64),
    Sku("SKU-AVO", "Hass Avocados", "each", 1.49, 0.60, 150),
    Sku("SKU-HON", "Honeycrisp Apples", "lb", 2.49, 0.57, 95),
    Sku("SKU-ROM", "Roma Tomatoes", "lb", 1.79, 0.61, 120),
    Sku("SKU-SPI", "Baby Spinach 5oz", "each", 3.29, 0.54, 72),
    Sku("SKU-GRP", "Seedless Grapes", "lb", 2.29, 0.59, 80),
    Sku("SKU-NAV", "Navel Oranges", "lb", 1.59, 0.56, 110),
    Sku("SKU-CAR", "Organic Carrots 2lb", "bag", 2.79, 0.52, 64),
    Sku("SKU-RAS", "Raspberries 6oz", "each", 3.79, 0.63, 42),
    Sku("SKU-PEP", "Red Bell Peppers", "each", 1.69, 0.58, 90),
)

PROMOS: tuple[Promotion, ...] = (
    Promotion("PR-2501", "Winter Citrus Push", "SKU-NAV", date(2025, 1, 15), date(2025, 1, 28)),
    Promotion("PR-2502", "Berry Burst Spring", "SKU-STR", date(2025, 4, 10), date(2025, 4, 23)),
    Promotion("PR-2503", "Summer Banana Days", "SKU-BAN", date(2025, 6, 12), date(2025, 6, 25)),
    Promotion("PR-2504", "Avocado Fiesta", "SKU-AVO", date(2025, 8, 7), date(2025, 8, 20)),
    Promotion("PR-2505", "Apple Harvest Week", "SKU-HON", date(2025, 10, 9), date(2025, 10, 22)),
    Promotion("PR-2601", "Spring Greens", "SKU-SPI", date(2026, 3, 12), date(2026, 3, 25)),
    Promotion("PR-2603", "Grape Glow", "SKU-GRP", date(2026, 5, 7), date(2026, 5, 20)),
    Promotion("PR-2602", "Blueberry Bash", "SKU-BLU", date(2026, 6, 10), date(2026, 6, 23)),
)

REGIONS: tuple[str, ...] = ("Atlantic", "Central", "Mountain", "Pacific")

STORES_BY_ID: dict[str, Store] = {store.store_id: store for store in STORES}
SKUS_BY_ID: dict[str, Sku] = {sku.sku_id: sku for sku in SKUS}
PROMOS_BY_ID: dict[str, Promotion] = {promo.promo_id: promo for promo in PROMOS}

LINEAGE_COLUMNS: tuple[str, ...] = (
    "applied_at_utc",
    "user_email",
    "target_tab",
    "prompt",
    "step",
    "as_of_utc",
    "row_count",
    "handbook_rules",
    "source",
    "sql",
)

# Prior 6 column lineage written by early demos. Clients migrate it in place.
LEGACY_LINEAGE_COLUMNS: tuple[str, ...] = (
    "applied_at_utc",
    "user_email",
    "target_tab",
    "prompt",
    "row_count",
    "sql",
)


def volume_index(store_id: str) -> float:
    """Stable store size index. Cedar Opening is a small new box."""
    if store_id == W128_ID:
        return 0.62
    number = int(store_id.split("-")[1])
    return round(0.84 + (number % 9) * 0.05, 2)


def month_end(year: int, month: int) -> date:
    if month == 12:
        following = date(year + 1, 1, 1)
    else:
        following = date(year, month + 1, 1)
    return following - timedelta(days=1)


def month_starts() -> list[date]:
    months: list[date] = []
    year, month = DATASET_START.year, DATASET_START.month
    while (year, month) <= (DATASET_END.year, DATASET_END.month):
        months.append(date(year, month, 1))
        month += 1
        if month == 13:
            month = 1
            year += 1
    return months


def month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"
