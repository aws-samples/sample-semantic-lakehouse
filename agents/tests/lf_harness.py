"""
Shared test harness for Lake Formation data-plane property tests.

Provides:
- `LFPolicyEvaluator` — encodes the admin/BI persona access matrix (design
  §Data Models) and returns "allow"/"deny" for a given role + referenced columns.
- `TABLE_SCHEMAS` — column lists mirroring scripts/generate_data.py.
- `QueryGenerator` — Hypothesis composite strategies that yield
  (sql, referenced_cols).
- `FakeAthena` — in-memory query executor that seeds DataFrames, consults the
  policy evaluator, and returns rows or a simulated Athena denial.

Validates: Requirements 12.2, 12.3
Design: §Property-Based Testing Plan rows 4, 5 — Fixtures
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

import pandas as pd
from hypothesis import strategies as st

# ---------------------------------------------------------------------------
# Persona role ARNs — these mirror what set_caller_context validates.
# Tests may override them via env or by constructing LFPolicyEvaluator
# directly; these defaults are stable across the suite.
# ---------------------------------------------------------------------------

ADMIN_ROLE = "arn:aws:iam::123456789012:role/admin-role"
BI_ROLE = "arn:aws:iam::123456789012:role/bi-role"

# Column lists mirror scripts/generate_data.py. Keep these in sync with
# that generator; drift there only affects the harness if a new column
# becomes PII-sensitive.
TABLE_SCHEMAS: dict[str, list[str]] = {
    "customers": [
        "customer_id", "first_name", "last_name", "email",
        "phone", "age", "region", "created_at",
    ],
    "customers_external": [
        "customer_id", "first_name", "last_name",
        "credit_score", "household_size", "income_bracket",
    ],
    "products": ["product_id", "product_name", "category", "price"],
    "promotions": [
        "promotion_id", "campaign_name", "discount_type",
        "discount_value", "start_date", "end_date",
    ],
    "sales_transactions": [
        "transaction_id", "customer_id", "product_id",
        "quantity", "amount", "transaction_date",
    ],
    "customer_profiles": [
        "customer_id", "segment", "lifetime_value",
        "preferred_channel", "churn_risk",
    ],
    "interactions": [
        "interaction_id", "customer_id", "channel",
        "interaction_date", "sentiment_score",
    ],
}

# PII columns of `customers` that are excluded from BI's data-cell filter.
PII_EXCLUDED_COLUMNS: set[str] = {"email", "first_name", "last_name"}

# Tables BI is allowed to SELECT from with full access.
ALLOWED_BI_TABLES: set[str] = {
    "sales_transactions", "customer_profiles",
    "products", "promotions", "interactions",
}

# Table BI can access only through a data-cell filter (PII columns excluded).
BI_FILTERED_TABLE: str = "customers"

# Table BI has NO access to.
DENIED_BI_TABLE: str = "customers_external"


# ---------------------------------------------------------------------------
# LF Policy Evaluator
# ---------------------------------------------------------------------------


class LFPolicyEvaluator:
    """Evaluate whether a role can read the given (table, column) set.

    Encodes design §Data Models persona access matrix:
    - Admin role: allow everything.
    - BI role: allow tables in ALLOWED_BI_TABLES (all columns), deny
      customers_external, allow customers only if no PII column is
      referenced.
    - Any other role: deny by default.
    """

    def authorize(
        self,
        role_arn: str,
        referenced_cols: set[tuple[str, str]],
    ) -> Literal["allow", "deny"]:
        """Return "allow" or "deny" for this role + column set.

        referenced_cols is a set of (table, column) tuples.
        """
        if role_arn == ADMIN_ROLE:
            return "allow"

        if role_arn != BI_ROLE:
            return "deny"

        # BI role — inspect every referenced table + column.
        tables = {table for (table, _col) in referenced_cols}
        for table in tables:
            if table == DENIED_BI_TABLE:
                return "deny"
            if table == BI_FILTERED_TABLE:
                # BI can access `customers` only through the filter —
                # reject any reference to an excluded PII column.
                for (t, c) in referenced_cols:
                    if t == BI_FILTERED_TABLE and c in PII_EXCLUDED_COLUMNS:
                        return "deny"
                continue
            if table not in ALLOWED_BI_TABLES:
                return "deny"

        return "allow"


# ---------------------------------------------------------------------------
# Query Generator (Hypothesis composite strategies)
# ---------------------------------------------------------------------------

# Tables the generator samples from — ALLOWED_BI_TABLES ∪ {customers, customers_external}.
_SAMPLABLE_TABLES: list[str] = [
    *sorted(ALLOWED_BI_TABLES),
    "customers",
    "customers_external",
]


@st.composite
def query_with_columns(draw) -> tuple[str, set[tuple[str, str]]]:
    """Generate (sql, referenced_cols) for a single-table SELECT.

    Tables drawn from ``ALLOWED_BI_TABLES ∪ {customers, customers_external}``;
    columns drawn from the schemas in ``scripts/generate_data.py``.

    Returns:
        (sql_string, set of (table, column) tuples referenced by the SELECT)
    """
    table = draw(st.sampled_from(_SAMPLABLE_TABLES))
    cols = TABLE_SCHEMAS[table]
    projected = draw(
        st.lists(
            st.sampled_from(cols),
            min_size=1,
            max_size=len(cols),
            unique=True,
        )
    )
    col_list = ", ".join(projected)
    sql = f"SELECT {col_list} FROM {table}"
    referenced = {(table, c) for c in projected}
    return sql, referenced


@st.composite
def query_referencing_pii(draw) -> tuple[str, set[tuple[str, str]]]:
    """Generate a SELECT that BI must be denied on.

    Either references ≥1 PII column of ``customers`` or any column of
    ``customers_external``. Used by Property 5 tests (authorization
    differentiation).
    """
    choice = draw(st.sampled_from(["customers_pii", "customers_external"]))
    if choice == "customers_pii":
        pii_col = draw(st.sampled_from(sorted(PII_EXCLUDED_COLUMNS)))
        other_cols = draw(
            st.lists(
                st.sampled_from(TABLE_SCHEMAS["customers"]),
                min_size=0,
                max_size=len(TABLE_SCHEMAS["customers"]) - 1,
                unique=True,
            )
        )
        projected = list({pii_col, *other_cols})
        col_list = ", ".join(projected)
        sql = f"SELECT {col_list} FROM customers"
        referenced = {("customers", c) for c in projected}
        return sql, referenced

    cols = draw(
        st.lists(
            st.sampled_from(TABLE_SCHEMAS["customers_external"]),
            min_size=1,
            max_size=len(TABLE_SCHEMAS["customers_external"]),
            unique=True,
        )
    )
    col_list = ", ".join(cols)
    sql = f"SELECT {col_list} FROM customers_external"
    referenced = {("customers_external", c) for c in cols}
    return sql, referenced


@st.composite
def query_on_allowed_bi_subset(draw) -> tuple[str, set[tuple[str, str]]]:
    """Generate a SELECT restricted to the BI-readable subset.

    Constraints:
    - Table is in ``ALLOWED_BI_TABLES``, OR
    - Table is ``customers`` with NO PII column projected.

    Used by Property 4 (semantic equivalence on allowed subset).
    """
    table = draw(
        st.sampled_from(sorted(ALLOWED_BI_TABLES) + ["customers"])
    )
    if table == "customers":
        non_pii = [
            c for c in TABLE_SCHEMAS["customers"]
            if c not in PII_EXCLUDED_COLUMNS
        ]
        cols = draw(
            st.lists(
                st.sampled_from(non_pii),
                min_size=1,
                max_size=len(non_pii),
                unique=True,
            )
        )
    else:
        cols = draw(
            st.lists(
                st.sampled_from(TABLE_SCHEMAS[table]),
                min_size=1,
                max_size=len(TABLE_SCHEMAS[table]),
                unique=True,
            )
        )
    col_list = ", ".join(cols)
    sql = f"SELECT {col_list} FROM {table}"
    referenced = {(table, c) for c in cols}
    return sql, referenced


class QueryGenerator:
    """Namespace holder for the three Hypothesis composite strategies.

    Test modules can either import the bare strategy functions
    (``query_with_columns``, etc.) or use ``QueryGenerator.any_query`` etc.
    for a slightly more discoverable API.
    """

    any_query = staticmethod(query_with_columns)
    pii_reference = staticmethod(query_referencing_pii)
    bi_readable_subset = staticmethod(query_on_allowed_bi_subset)


# ---------------------------------------------------------------------------
# Fake Athena
# ---------------------------------------------------------------------------


@dataclass
class FakeAthenaResult:
    """Shape returned by ``FakeAthena.run_query``.

    Mirrors the subset of Athena semantics the property tests rely on:
    ``state`` is either ``"SUCCEEDED"`` or ``"FAILED"``, ``rows`` is a list
    of dicts matching the projected columns, and ``reason`` is the
    state-change reason surfaced to the agent when ``state == "FAILED"``.
    """

    state: str
    rows: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""


class FakeAthena:
    """In-memory Athena substitute backed by pandas DataFrames.

    Runs a SELECT by:
    1. Parsing table + column list from the SQL (light-weight parser).
    2. Consulting ``LFPolicyEvaluator`` with the caller's ``role_arn``.
    3. If allowed, returns rows from the in-memory DataFrame with only the
       projected columns.
    4. If denied, returns a ``FAILED`` state with
       ``"Insufficient Lake Formation permissions"`` in ``reason`` —
       matching the state-change reason the real Athena surfaces.
    """

    _SQL_RE = re.compile(
        r"SELECT\s+(?P<cols>.+?)\s+FROM\s+(?P<table>\w+)\s*;?\s*$",
        re.IGNORECASE,
    )

    def __init__(
        self,
        tables: dict[str, pd.DataFrame] | None = None,
        evaluator: LFPolicyEvaluator | None = None,
    ) -> None:
        self.tables = tables if tables is not None else self._seed_synthetic_rows()
        self.evaluator = evaluator or LFPolicyEvaluator()

    @staticmethod
    def _seed_synthetic_rows() -> dict[str, pd.DataFrame]:
        """Build 5-row in-memory DataFrames matching TABLE_SCHEMAS.

        Note: actually sourcing from scripts/generate_data.py runs heavy
        Faker code. For property tests we use deterministic synthetic
        rows — the test oracles care about column shapes and the LF
        policy evaluator, not row content.
        """
        seeds: dict[str, pd.DataFrame] = {}
        for table, cols in TABLE_SCHEMAS.items():
            rows = []
            for i in range(5):
                row: dict[str, Any] = {}
                for c in cols:
                    if c.endswith("_id"):
                        row[c] = f"{c[:1].upper()}{i:04d}"
                    elif c in (
                        "age", "quantity", "household_size", "credit_score",
                    ):
                        row[c] = 30 + i
                    elif c in (
                        "amount", "price", "discount_value",
                        "lifetime_value", "sentiment_score",
                    ):
                        row[c] = 100.0 + i
                    else:
                        row[c] = f"{c}_{i}"
                rows.append(row)
            seeds[table] = pd.DataFrame(rows, columns=cols)
        return seeds

    def run_query(self, sql: str, role_arn: str) -> FakeAthenaResult:
        """Execute a SELECT as ``role_arn``. Returns ``FakeAthenaResult``."""
        m = self._SQL_RE.match(sql.strip())
        if not m:
            return FakeAthenaResult(
                state="FAILED",
                reason=f"Could not parse SQL: {sql!r}",
            )
        col_expr = m.group("cols").strip()
        table = m.group("table").strip()

        if table not in self.tables:
            return FakeAthenaResult(
                state="FAILED",
                reason=f"Unknown table: {table}",
            )

        projected_cols = [c.strip() for c in col_expr.split(",")]
        referenced = {(table, c) for c in projected_cols}

        decision = self.evaluator.authorize(role_arn, referenced)
        if decision == "deny":
            return FakeAthenaResult(
                state="FAILED",
                reason="Insufficient Lake Formation permissions on one or more columns",
            )

        df = self.tables[table]
        try:
            projected_df = df[projected_cols]
        except KeyError as exc:
            return FakeAthenaResult(
                state="FAILED",
                reason=f"Unknown column(s): {exc}",
            )

        # For BI on `customers`, the LF filter strips PII columns from the
        # underlying rows. Our evaluator already denies any query that
        # references a PII column, so every BI-on-customers query that
        # reaches here has non-PII columns only — nothing extra to strip.

        rows = projected_df.to_dict(orient="records")
        return FakeAthenaResult(state="SUCCEEDED", rows=rows)
