"""
Unit tests for data generation referential integrity and minimum record counts.

Validates: Requirements 13.2, 13.3
"""

import pytest

from scripts.generate_data import (
    NUM_CUSTOMERS,
    NUM_INTERACTIONS,
    NUM_PRODUCTS,
    NUM_PROMOTIONS,
    NUM_TRANSACTIONS,
    generate_customers,
    generate_customers_external,
    generate_customer_profiles,
    generate_interactions,
    generate_products,
    generate_promotions,
    generate_sales_transactions,
)


# ---------------------------------------------------------------------------
# Fixtures – generate data once for the entire module
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def customers_df():
    return generate_customers(NUM_CUSTOMERS)


@pytest.fixture(scope="module")
def customer_ids(customers_df):
    return customers_df["customer_id"].tolist()


@pytest.fixture(scope="module")
def products_df():
    return generate_products(NUM_PRODUCTS)


@pytest.fixture(scope="module")
def product_ids(products_df):
    return products_df["product_id"].tolist()


@pytest.fixture(scope="module")
def promotions_df():
    return generate_promotions(NUM_PROMOTIONS)


@pytest.fixture(scope="module")
def transactions_df(customer_ids, product_ids, products_df):
    return generate_sales_transactions(NUM_TRANSACTIONS, customer_ids, product_ids, products_df)


@pytest.fixture(scope="module")
def profiles_df(customer_ids):
    return generate_customer_profiles(customer_ids)


@pytest.fixture(scope="module")
def interactions_df(customer_ids):
    return generate_interactions(NUM_INTERACTIONS, customer_ids)


@pytest.fixture(scope="module")
def customers_external_df(customer_ids, customers_df):
    return generate_customers_external(customer_ids, customers_df)


# ---------------------------------------------------------------------------
# Minimum record count tests (Requirement 13.2)
# ---------------------------------------------------------------------------

class TestMinimumRecordCounts:
    """Verify each table meets the minimum record count from Requirement 13.2."""

    def test_customers_minimum_count(self, customers_df):
        assert len(customers_df) >= 1000

    def test_products_minimum_count(self, products_df):
        assert len(products_df) >= 500

    def test_promotions_minimum_count(self, promotions_df):
        assert len(promotions_df) >= 20

    def test_transactions_minimum_count(self, transactions_df):
        assert len(transactions_df) >= 5000

    def test_customer_profiles_minimum_count(self, profiles_df):
        assert len(profiles_df) >= 1000

    def test_interactions_minimum_count(self, interactions_df):
        assert len(interactions_df) >= 3000

    def test_customers_external_minimum_count(self, customers_external_df):
        assert len(customers_external_df) >= 1000


# ---------------------------------------------------------------------------
# Referential integrity tests (Requirement 13.3)
# ---------------------------------------------------------------------------

class TestReferentialIntegrity:
    """Verify all foreign key references resolve to valid parent records."""

    def test_transactions_customer_ids_valid(self, transactions_df, customer_ids):
        customer_id_set = set(customer_ids)
        invalid = set(transactions_df["customer_id"]) - customer_id_set
        assert invalid == set(), f"Transaction customer_ids not in customers: {invalid}"

    def test_transactions_product_ids_valid(self, transactions_df, product_ids):
        product_id_set = set(product_ids)
        invalid = set(transactions_df["product_id"]) - product_id_set
        assert invalid == set(), f"Transaction product_ids not in products: {invalid}"

    def test_customer_profiles_customer_ids_valid(self, profiles_df, customer_ids):
        customer_id_set = set(customer_ids)
        invalid = set(profiles_df["customer_id"]) - customer_id_set
        assert invalid == set(), f"Profile customer_ids not in customers: {invalid}"

    def test_interactions_customer_ids_valid(self, interactions_df, customer_ids):
        customer_id_set = set(customer_ids)
        invalid = set(interactions_df["customer_id"]) - customer_id_set
        assert invalid == set(), f"Interaction customer_ids not in customers: {invalid}"

    def test_customers_external_ids_match_customers(self, customers_external_df, customer_ids):
        customer_id_set = set(customer_ids)
        invalid = set(customers_external_df["customer_id"]) - customer_id_set
        assert invalid == set(), f"External customer_ids not in customers: {invalid}"
