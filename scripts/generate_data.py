#!/usr/bin/env python3
from __future__ import annotations
"""
Customer 360 sample data generation script.

Generates realistic sample data for all Customer 360 lakehouse tables
and outputs them as Parquet files in the scripts/output/ directory.

Tables generated:
  - customers (1000+)
  - customers_external (1000+)
  - sales_transactions (5000+)
  - customer_profiles (1000+)
  - products (500+)
  - promotions (20+)
  - interactions (3000+)

All foreign key relationships maintain referential integrity.

Usage:
    python scripts/generate_data.py
"""

import os
import random
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

import pandas as pd
from faker import Faker

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

NUM_CUSTOMERS = 1000
NUM_PRODUCTS = 500
NUM_PROMOTIONS = 25
NUM_TRANSACTIONS = 5000
NUM_INTERACTIONS = 3000

OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")

REGIONS = [
    "Northeast", "Southeast", "Midwest", "Southwest", "West",
    "Northwest", "Mid-Atlantic", "South", "Central", "Pacific",
]

SEGMENTS = ["Premium", "Standard", "Budget", "Enterprise", "New"]
CHANNELS = ["email", "phone", "web", "chat"]
CHURN_RISKS = ["low", "medium", "high"]
PREFERRED_CHANNELS = ["email", "phone", "web", "chat", "in-store"]
INCOME_BRACKETS = ["<30k", "30k-50k", "50k-75k", "75k-100k", "100k-150k", ">150k"]

PRODUCT_CATEGORIES = [
    "Electronics", "Clothing", "Home & Garden", "Sports",
    "Books", "Toys", "Food & Beverage", "Health & Beauty",
    "Automotive", "Office Supplies",
]

DISCOUNT_TYPES = ["percentage", "fixed"]

fake = Faker()
Faker.seed(42)
random.seed(42)


# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

def generate_customers(n: int) -> pd.DataFrame:
    """Generate customer records."""
    rows = []
    for i in range(n):
        customer_id = f"C{i+1:05d}"
        rows.append({
            "customer_id": customer_id,
            "first_name": fake.first_name(),
            "last_name": fake.last_name(),
            "email": fake.email(),
            "phone": fake.phone_number(),
            "age": random.randint(18, 85),
            "region": random.choice(REGIONS),
            "created_at": fake.date_time_between(
                start_date="-3y", end_date="now"
            ),
        })
    return pd.DataFrame(rows)


def generate_customers_external(customer_ids: list[str], customers_df: pd.DataFrame) -> pd.DataFrame:
    """Generate external customer enrichment records matching existing customers."""
    rows = []
    for cid in customer_ids:
        cust = customers_df[customers_df["customer_id"] == cid].iloc[0]
        rows.append({
            "customer_id": cid,
            "first_name": cust["first_name"],
            "last_name": cust["last_name"],
            "credit_score": random.randint(300, 850),
            "household_size": random.randint(1, 7),
            "income_bracket": random.choice(INCOME_BRACKETS),
        })
    return pd.DataFrame(rows)


def generate_products(n: int) -> pd.DataFrame:
    """Generate product records."""
    rows = []
    for i in range(n):
        rows.append({
            "product_id": f"P{i+1:05d}",
            "product_name": fake.catch_phrase(),
            "category": random.choice(PRODUCT_CATEGORIES),
            "price": round(random.uniform(1.99, 999.99), 2),
        })
    return pd.DataFrame(rows)


def generate_promotions(n: int) -> pd.DataFrame:
    """Generate promotion records."""
    rows = []
    for i in range(n):
        start = fake.date_between(start_date="-1y", end_date="today")
        end = start + timedelta(days=random.randint(7, 90))
        discount_type = random.choice(DISCOUNT_TYPES)
        discount_value = (
            round(random.uniform(5, 50), 2)
            if discount_type == "percentage"
            else round(random.uniform(5, 100), 2)
        )
        rows.append({
            "promotion_id": f"PROMO{i+1:04d}",
            "campaign_name": fake.bs().title(),
            "discount_type": discount_type,
            "discount_value": discount_value,
            "start_date": start,
            "end_date": end,
        })
    return pd.DataFrame(rows)


def generate_sales_transactions(
    n: int,
    customer_ids: list[str],
    product_ids: list[str],
    products_df: pd.DataFrame,
) -> pd.DataFrame:
    """Generate sales transaction records with valid FK references."""
    rows = []
    for i in range(n):
        product_id = random.choice(product_ids)
        price = products_df.loc[
            products_df["product_id"] == product_id, "price"
        ].iloc[0]
        quantity = random.randint(1, 10)
        amount = round(price * quantity, 2)
        rows.append({
            "transaction_id": f"T{i+1:06d}",
            "customer_id": random.choice(customer_ids),
            "product_id": product_id,
            "quantity": quantity,
            "amount": amount,
            "transaction_date": fake.date_time_between(
                start_date="-2y", end_date="now"
            ),
        })
    return pd.DataFrame(rows)


def generate_customer_profiles(customer_ids: list[str]) -> pd.DataFrame:
    """Generate customer profile records for every customer."""
    rows = []
    for cid in customer_ids:
        rows.append({
            "customer_id": cid,
            "segment": random.choice(SEGMENTS),
            "lifetime_value": round(random.uniform(100, 50000), 2),
            "preferred_channel": random.choice(PREFERRED_CHANNELS),
            "churn_risk": random.choice(CHURN_RISKS),
        })
    return pd.DataFrame(rows)


def generate_interactions(n: int, customer_ids: list[str]) -> pd.DataFrame:
    """Generate interaction records with valid customer FK references."""
    rows = []
    for i in range(n):
        rows.append({
            "interaction_id": f"INT{i+1:06d}",
            "customer_id": random.choice(customer_ids),
            "channel": random.choice(CHANNELS),
            "interaction_date": fake.date_time_between(
                start_date="-2y", end_date="now"
            ),
            "sentiment_score": round(random.uniform(-1.0, 1.0), 4),
        })
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    print("Generating customers …")
    customers_df = generate_customers(NUM_CUSTOMERS)
    customer_ids = customers_df["customer_id"].tolist()

    print("Generating customers_external …")
    customers_external_df = generate_customers_external(customer_ids, customers_df)

    print("Generating products …")
    products_df = generate_products(NUM_PRODUCTS)
    product_ids = products_df["product_id"].tolist()

    print("Generating promotions …")
    promotions_df = generate_promotions(NUM_PROMOTIONS)

    print("Generating sales_transactions …")
    transactions_df = generate_sales_transactions(
        NUM_TRANSACTIONS, customer_ids, product_ids, products_df
    )

    print("Generating customer_profiles …")
    profiles_df = generate_customer_profiles(customer_ids)

    print("Generating interactions …")
    interactions_df = generate_interactions(NUM_INTERACTIONS, customer_ids)

    # Write Parquet files
    tables = {
        "customers": customers_df,
        "customers_external": customers_external_df,
        "products": products_df,
        "promotions": promotions_df,
        "sales_transactions": transactions_df,
        "customer_profiles": profiles_df,
        "interactions": interactions_df,
    }

    for name, df in tables.items():
        path = os.path.join(OUTPUT_DIR, f"{name}.parquet")
        df.to_parquet(path, index=False, engine="pyarrow")
        print(f"  ✓ {name}: {len(df)} records → {path}")

    print(f"\nDone. All Parquet files written to {OUTPUT_DIR}/")


if __name__ == "__main__":
    main()
