#!/usr/bin/env python3
"""
Upload Parquet data to the demo S3 data bucket under ``raw/<table>/``.

The Glue Iceberg job (``${EnvironmentName}-iceberg-convert``) reads from this
prefix and writes proper Iceberg tables under ``iceberg/<table>/``, registering
them with the Glue Catalog (with ``metadata_location`` so Athena can read them).

Usage:
    uv run python scripts/upload_data.py --bucket my-bucket --region us-east-1
"""

from __future__ import annotations

import argparse
import os
import sys

import boto3

OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")

TABLE_FILES = {
    "customers": "customers.parquet",
    "customers_external": "customers_external.parquet",
    "sales_transactions": "sales_transactions.parquet",
    "customer_profiles": "customer_profiles.parquet",
    "products": "products.parquet",
    "promotions": "promotions.parquet",
    "interactions": "interactions.parquet",
}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Upload Parquet data to the demo S3 data bucket.",
    )
    parser.add_argument("--bucket", required=True, help="S3 data bucket name")
    parser.add_argument("--region", required=True, help="AWS region")
    # Accepted for backward-compat; the Glue job owns the catalog now.
    parser.add_argument("--database", default=None, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    s3 = boto3.Session(region_name=args.region).client("s3")

    ok, err = 0, 0
    for table_name, filename in TABLE_FILES.items():
        filepath = os.path.join(OUTPUT_DIR, filename)
        if not os.path.isfile(filepath):
            print(f"✗ Skipping '{table_name}': file not found at {filepath}")
            err += 1
            continue
        key = f"raw/{table_name}/{filename}"
        print(f"  Uploading {filepath} → s3://{args.bucket}/{key}")
        try:
            s3.upload_file(filepath, args.bucket, key)
        except Exception as exc:
            print(f"  ✗ Upload failed: {exc}")
            err += 1
            continue
        ok += 1

    print(f"\nDone. {ok} uploaded, {err} failed.")
    if err > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
