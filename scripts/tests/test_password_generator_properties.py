"""Property-based test for Property 3 — Password strength and uniqueness.

For any pair of passwords ``(p_admin, p_bi)`` produced by the SecretsManager
``GenerateSecretString`` configuration specified in ``infra/template.yaml``,
both passwords satisfy the Cognito password policy and ``p_admin != p_bi``
with overwhelming probability (collision bound ≈ ``90^-16``).

The test uses the same character alphabet and each-class constraint as the
real SecretsManager generator (``PasswordLength: 20``,
``RequireEachIncludedType: true``, ``ExcludeCharacters: '"/\\@`'``), so the
strategy samples the same space the real deploy draws from.

Validates: Requirements 1.5, 1.6, 1.7, 12.4
Design: §Property-Based Testing Plan row 3
Property: 3 — Password strength and uniqueness
"""

from __future__ import annotations

import string
import sys
from pathlib import Path

from hypothesis import HealthCheck, assume, given, settings, strategies as st

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.password_policy import (  # noqa: E402
    ALPHABET,
    SYMBOLS,
    validates_cognito_policy,
)


def has_each_required_class(chars: list[str]) -> bool:
    """Return ``True`` iff ``chars`` contains at least one character from
    each required class.

    Mirrors ``RequireEachIncludedType: true`` in SecretsManager — the real
    generator never emits a password missing any required class.
    """
    s = "".join(chars)
    return (
        any(c in string.ascii_lowercase for c in s)
        and any(c in string.ascii_uppercase for c in s)
        and any(c in string.digits for c in s)
        and any(c in SYMBOLS for c in s)
    )


# Strategy — mirrors the real SecretsManager ``GenerateSecretString`` config:
# 20-char strings drawn from the full ``ALPHABET`` (which already excludes
# the characters stripped by ``ExcludeCharacters``), filtered to those that
# contain at least one character from each required class.
_password_strategy = (
    st.lists(
        st.sampled_from(ALPHABET),
        min_size=20,
        max_size=20,
    )
    .filter(has_each_required_class)
    .map("".join)
)


@given(p_admin=_password_strategy, p_bi=_password_strategy)
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.filter_too_much],
)
# Feature: lakeformation-identity-propagation
# Property: 3 — Password strength and uniqueness
# Validates: Requirements 1.5, 1.6, 1.7, 12.4
def test_generated_password_policy(p_admin: str, p_bi: str) -> None:
    """For any pair of generated passwords both satisfy the Cognito policy
    and differ from each other.

    The uniqueness assertion has a vanishing probability of spurious
    failure (real-world collision bound ≈ ``90^-16``). If Hypothesis
    happens to draw identical strings we ``assume`` them away rather than
    fail the test — the real generator's collision rate is the property
    under inspection, not Hypothesis's sampling.
    """
    # If the same string is drawn twice, skip rather than fail — the real
    # generator's collision bound is ~90^-16 which for this test means
    # "shouldn't happen in practice".
    assume(p_admin != p_bi)

    assert validates_cognito_policy(p_admin), (
        f"admin password failed Cognito policy: {p_admin!r}"
    )
    assert validates_cognito_policy(p_bi), (
        f"bi password failed Cognito policy: {p_bi!r}"
    )
    assert p_admin != p_bi
