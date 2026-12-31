"""Upload Parquet and context files, then register Glue tables."""

from __future__ import annotations

import argparse
from pathlib import Path

import boto3

from common import ROOT, account_id, demo_bucket, region

TABLES = {
    "daily_sales": [
        ("sale_date", "date"),
        ("store_id", "string"),
        ("sku_id", "string"),
        ("region", "string"),
        ("units", "double"),
        ("net_sales", "double"),
        ("cogs", "double"),
        ("shrink", "double"),
        ("promo_id", "string"),
    ],
    "stores": [
        ("store_id", "string"),
        ("store_name", "string"),
        ("region", "string"),
        ("city", "string"),
        ("opened_on", "date"),
    ],
    "products": [
        ("sku_id", "string"),
        ("sku_name", "string"),
        ("unit", "string"),
        ("base_price", "double"),
        ("unit_cost", "double"),
    ],
    "promotions": [
        ("promo_id", "string"),
        ("promo_name", "string"),
        ("sku_id", "string"),
        ("start_date", "date"),
        ("end_date", "date"),
    ],
    "shipments": [
        ("shipment_date", "date"),
        ("store_id", "string"),
        ("sku_id", "string"),
        ("cases", "bigint"),
        ("received_units", "bigint"),
    ],
    "promo_ledger": [
        ("promo_id", "string"),
        ("ledger_net_sales", "double"),
        ("as_of_utc", "string"),
    ],
}


def _storage(bucket: str, prefix: str, table: str, columns: list[tuple[str, str]]) -> dict:
    return {
        "Columns": [{"Name": name, "Type": kind} for name, kind in columns],
        "Location": f"s3://{bucket}/{prefix}/{table}/",
        "InputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat",
        "OutputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat",
        "SerdeInfo": {
            "SerializationLibrary": "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe",
            "Parameters": {"serialization.format": "1"},
        },
    }


def _ensure_database(glue, name: str) -> None:
    try:
        glue.create_database(DatabaseInput={"Name": name, "Description": "AgenticWorkbook produce facts"})
    except glue.exceptions.AlreadyExistsException:
        return


def _ensure_table(glue, database: str, table: str, descriptor: dict) -> None:
    table_input = {
        "Name": table,
        "TableType": "EXTERNAL_TABLE",
        "Parameters": {"classification": "parquet", "EXTERNAL": "TRUE"},
        "StorageDescriptor": descriptor,
    }
    try:
        glue.create_table(DatabaseName=database, TableInput=table_input)
    except glue.exceptions.AlreadyExistsException:
        glue.update_table(DatabaseName=database, TableInput=table_input)


def main() -> None:
    parser = argparse.ArgumentParser(description="Provision S3 objects and Glue tables.")
    parser.add_argument("--data", default="build/dataset")
    parser.add_argument("--prefix", default="merchandising")
    parser.add_argument("--database", default="merchandising")
    args = parser.parse_args()
    bucket = demo_bucket()
    aws_region = region()
    account_id()
    data = Path(args.data)
    if not data.is_absolute():
        data = Path.cwd() / data
    s3 = boto3.client("s3", region_name=aws_region)
    for table in TABLES:
        parquet = data / table / "data.parquet"
        if not parquet.is_file():
            raise SystemExit(f"Missing {parquet}. Run scripts/generate_dataset.py first.")
        s3.upload_file(str(parquet), bucket, f"{args.prefix}/{table}/data.parquet")
    context_root = ROOT / "context"
    for path in context_root.rglob("*"):
        if path.is_file():
            key = f"{args.prefix}/context/{path.relative_to(context_root).as_posix()}"
            s3.upload_file(str(path), bucket, key)
    glue = boto3.client("glue", region_name=aws_region)
    _ensure_database(glue, args.database)
    for table, columns in TABLES.items():
        _ensure_table(glue, args.database, table, _storage(bucket, args.prefix, table, columns))
    print(f"s3://{bucket}/{args.prefix}/ ready in Glue database {args.database}")


if __name__ == "__main__":
    main()
