"""
Glue PySpark job — convert raw Parquet landing files into Iceberg tables.

Reads:
    s3://<DATA_BUCKET>/raw/<table>/*.parquet
Writes:
    s3://<DATA_BUCKET>/iceberg/<table>/
and registers each table in the Glue Catalog via the ``glue_catalog`` Spark
catalog — with a proper ``metadata_location`` so Athena can query it as
Iceberg.

Run by CloudFormation-provisioned job ``${EnvironmentName}-iceberg-convert``.
Expected job args:
    --DATA_BUCKET     S3 bucket holding both landing and Iceberg data.
    --GLUE_DATABASE   Glue Catalog database name (e.g. demo_customer360).

The Spark catalog (``glue_catalog``) is configured via ``--conf`` arguments on
the Glue job itself — see ``IcebergConvertJob.DefaultArguments`` in the CFN
template.
"""

from __future__ import annotations

import sys

from awsglue.context import GlueContext  # type: ignore[import-not-found]
from awsglue.utils import getResolvedOptions  # type: ignore[import-not-found]
from pyspark.context import SparkContext

# Each entry defines a Customer 360 table to materialise as Iceberg.
# Only the table name is required — the landing prefix (``raw/<table>/``) is
# conventional and the Iceberg warehouse is ``iceberg/<table>/`` via Spark's
# catalog binding. Future additions just need the name.
TABLES = [
    "customers",
    "customers_external",
    "sales_transactions",
    "customer_profiles",
    "products",
    "promotions",
    "interactions",
]


def main() -> None:
    args = getResolvedOptions(
        sys.argv, ["JOB_NAME", "DATA_BUCKET", "GLUE_DATABASE"]
    )
    data_bucket = args["DATA_BUCKET"]
    database = args["GLUE_DATABASE"]

    sc = SparkContext.getOrCreate()
    glue_ctx = GlueContext(sc)
    spark = glue_ctx.spark_session

    # Ensure the database is known to the Iceberg catalog binding; this is
    # idempotent and harmless if the database was created earlier by CFN.
    spark.sql(f"CREATE DATABASE IF NOT EXISTS glue_catalog.{database}")

    failed: list[tuple[str, str]] = []
    for name in TABLES:
        src = f"s3://{data_bucket}/raw/{name}/"
        fq_table = f"glue_catalog.{database}.{name}"
        print(f"\n=== {name}: {src} → {fq_table} ===")

        try:
            df = spark.read.parquet(src)
        except Exception as exc:  # noqa: BLE001 — want the job to keep going
            print(f"  ✗ read failed: {exc}")
            failed.append((name, f"read: {exc}"))
            continue

        n_rows = df.count()
        print(f"  Schema: {len(df.schema)} columns, {n_rows} rows")

        # Drop the Iceberg table if it exists so we get a clean write without
        # inheriting a stale schema from earlier runs. This is fine for a
        # demo pipeline; for incremental loads we'd switch to MERGE / append.
        spark.sql(f"DROP TABLE IF EXISTS {fq_table}")

        try:
            (
                df.writeTo(fq_table)
                .using("iceberg")
                .tableProperty("format-version", "2")
                .tableProperty("write.parquet.compression-codec", "snappy")
                .createOrReplace()
            )
        except Exception as exc:  # noqa: BLE001
            print(f"  ✗ write failed: {exc}")
            failed.append((name, f"write: {exc}"))
            continue

        print(f"  ✓ Iceberg table {fq_table} written")

    if failed:
        print("\nFailures:")
        for name, err in failed:
            print(f"  - {name}: {err}")
        sys.exit(1)

    print(f"\nDone. {len(TABLES)} tables written as Iceberg in {database}.")


if __name__ == "__main__":
    main()
