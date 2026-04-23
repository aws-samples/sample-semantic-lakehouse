"""Unit tests for :mod:`scripts.password_policy`.

Covers:

- Valid passwords (meeting all classes + length) pass.
- Each failure mode is caught (too short, missing class, empty).
- :data:`ALPHABET` exposes every required character class.
- :data:`ALPHABET` excludes the characters ``infra/template.yaml`` strips.

Validates: Requirements 1.5, 1.6, 1.10
"""

from __future__ import annotations

import string

from scripts.password_policy import (
    ALPHABET,
    MIN_LENGTH,
    SYMBOLS,
    validates_cognito_policy,
)


def test_valid_password_passes() -> None:
    # 20 chars, each class present.
    password = "Abcdef12345678!ghijk"
    assert len(password) == 20
    assert validates_cognito_policy(password)


def test_exactly_min_length_passes_when_all_classes_present() -> None:
    password = "Aa1!bcdefghijklm"
    assert len(password) == MIN_LENGTH
    assert validates_cognito_policy(password)


def test_too_short_fails() -> None:
    # 15 chars with all classes — length check still catches it.
    short = "Abcdef1234567!x"
    assert len(short) == MIN_LENGTH - 1
    assert not validates_cognito_policy(short)


def test_no_lowercase_fails() -> None:
    assert not validates_cognito_policy("ABCDEF123456789!")


def test_no_uppercase_fails() -> None:
    assert not validates_cognito_policy("abcdef123456789!")


def test_no_digit_fails() -> None:
    assert not validates_cognito_policy("Abcdefghijklmn!pqr")


def test_no_symbol_fails() -> None:
    assert not validates_cognito_policy("Abcdef1234567890abc")


def test_empty_fails() -> None:
    assert not validates_cognito_policy("")


def test_alphabet_contains_all_classes() -> None:
    assert any(c in string.ascii_lowercase for c in ALPHABET)
    assert any(c in string.ascii_uppercase for c in ALPHABET)
    assert any(c in string.digits for c in ALPHABET)
    assert any(c in SYMBOLS for c in ALPHABET)


def test_alphabet_excludes_cfn_excluded_characters() -> None:
    """``infra/template.yaml`` strips ``"``, ``/``, ``\\``, ``@``, `````` ` ``````.

    The ALPHABET (and SYMBOLS) used by the generator strategy must reflect
    that so property tests sample the same space as the real deploy."""
    for excluded in '"/\\@`':
        assert excluded not in ALPHABET
        assert excluded not in SYMBOLS


def test_alphabet_has_no_duplicates() -> None:
    assert len(ALPHABET) == len(set(ALPHABET))


def test_symbols_is_subset_of_alphabet() -> None:
    assert set(SYMBOLS).issubset(set(ALPHABET))
