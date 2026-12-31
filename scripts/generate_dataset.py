"""Write the deterministic merchandising dataset as Parquet.

The generator calls the same fact functions as the agent shell, so a Glue
table and a local workbook answer describe one dataset.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from common import ROOT  # noqa: F401  (puts the repo root on sys.path)
from agent.catalog import AS_OF_UTC, PROMOS, SKUS, STORES
from agent.metrics import iter_daily_facts, iter_shipments, promo_network_row


def _table(rows: list[dict]):
    import pyarrow as pa
    import pyarrow.parquet as pq

    return pa.Table.from_pylist(rows), pq


def _write(directory: Path, name: str, rows: list[dict]) -> int:
    table, pq = _table(rows)
    path = directory / name
    path.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path / "data.parquet")
    return table.num_rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate the AgenticWorkbook Parquet dataset.")
    parser.add_argument("--out", default="build/dataset", help="Output directory")
    args = parser.parse_args()
    try:
        import pyarrow  # noqa: F401
    except ImportError as exc:
        raise SystemExit("Install pyarrow from scripts/requirements.txt before generating Parquet.") from exc

    out = Path(args.out)
    if not out.is_absolute():
        out = Path.cwd() / out
    sales = []
    for fact in iter_daily_facts():
        sales.append(
            {
                "sale_date": fact["sale_date"],
                "store_id": fact["store_id"],
                "sku_id": fact["sku_id"],
                "region": fact["region"],
                "units": fact["units"],
                "net_sales": fact["net_sales"],
                "cogs": fact["cogs"],
                "shrink": fact["shrink"],
                "promo_id": fact["promo_id"],
            }
        )
    stores = [
        {
            "store_id": store.store_id,
            "store_name": store.name,
            "region": store.region,
            "city": store.city,
            "opened_on": store.opened,
        }
        for store in STORES
    ]
    products = [
        {
            "sku_id": sku.sku_id,
            "sku_name": sku.name,
            "unit": sku.unit,
            "base_price": sku.base_price,
            "unit_cost": sku.unit_cost,
        }
        for sku in SKUS
    ]
    promotions = [
        {
            "promo_id": promo.promo_id,
            "promo_name": promo.name,
            "sku_id": promo.sku_id,
            "start_date": promo.start,
            "end_date": promo.end,
        }
        for promo in PROMOS
    ]
    shipments = list(iter_shipments())
    ledger = [
        {
            "promo_id": promo.promo_id,
            "ledger_net_sales": promo_network_row(promo)["promo_sales"],
            "as_of_utc": AS_OF_UTC,
        }
        for promo in PROMOS
    ]
    counts = {
        "daily_sales": _write(out, "daily_sales", sales),
        "stores": _write(out, "stores", stores),
        "products": _write(out, "products", products),
        "promotions": _write(out, "promotions", promotions),
        "shipments": _write(out, "shipments", shipments),
        "promo_ledger": _write(out, "promo_ledger", ledger),
    }
    (out / "manifest.json").write_text(json.dumps(counts, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"out": str(out), "counts": counts}, indent=2))


if __name__ == "__main__":
    main()
