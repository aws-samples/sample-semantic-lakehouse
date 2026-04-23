"""Password policy helpers for the Lake Formation identity propagation feature.

Mirrors the Cognito password policy the feature's generated passwords must
satisfy (design §Property 3):

- length >= 16
- at least one lowercase letter
- at least one uppercase letter
- at least one digit
- at least one symbol from the allowed set

The symbol set matches SecretsManager's ``GenerateSecretString`` default
symbol alphabet, minus the characters excluded by ``infra/template.yaml``
(``"``, ``/``, ``\\``, ``@``, `````` ` ``````). The CFN secrets declare
``PasswordLength: 20``, ``RequireEachIncludedType: true``,
``ExcludePunctuation: false``, ``ExcludeCharacters: '"/\\@`'`` — so a
property test that draws passwords from :data:`ALPHABET` samples the same
character space the real deploy produces.

Exported:

- :data:`ALPHABET` — full set of characters used by Hypothesis strategies.
- :data:`SYMBOLS` — the punctuation subset of :data:`ALPHABET`.
- :data:`MIN_LENGTH` — minimum allowed password length (16).
- :func:`validates_cognito_policy` — ``True`` iff a password meets the policy.

Validates: Requirements 1.5, 1.6, 1.10
"""

from __future__ import annotations

import string

# SecretsManager's default symbol set for ``GenerateSecretString``, verbatim
# from the ``CharactersToInclude`` section of the SecretsManager API docs.
# Kept as a private module constant so the excluded-chars logic below reads
# cleanly.
_SECRETSMANAGER_SYMBOLS_DEFAULT: str = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"

# Characters stripped by ``ExcludeCharacters`` in ``infra/template.yaml``.
# Keep this in sync with both ``AdminUserPasswordSecret`` and
# ``BiUserPasswordSecret`` — tests cross-check that the template excludes
# exactly this set.
_EXCLUDED_CHARS: frozenset[str] = frozenset('"/\\@`')

SYMBOLS: str = "".join(
    c for c in _SECRETSMANAGER_SYMBOLS_DEFAULT if c not in _EXCLUDED_CHARS
)
"""Punctuation characters SecretsManager may emit, minus the CFN exclusions."""

ALPHABET: str = (
    string.ascii_lowercase
    + string.ascii_uppercase
    + string.digits
    + SYMBOLS
)
"""Full character set SecretsManager may draw from for our generated passwords.

Used as the ``alphabet`` for the Hypothesis strategy that models the real
SecretsManager generator (see design §Property 3)."""

MIN_LENGTH: int = 16
"""Minimum password length enforced by :func:`validates_cognito_policy`.

The CFN template declares ``PasswordLength: 20``; this helper only checks
``>= 16`` so that test strategies which shrink toward shorter strings still
accept anything that would pass the Cognito policy."""


def validates_cognito_policy(p: str) -> bool:
    """Return ``True`` iff ``p`` satisfies the Cognito password policy.

    Criteria, all required:

    - ``len(p) >= MIN_LENGTH`` (16)
    - contains at least one ASCII lowercase letter
    - contains at least one ASCII uppercase letter
    - contains at least one ASCII digit
    - contains at least one character in :data:`SYMBOLS`
    """
    if len(p) < MIN_LENGTH:
        return False
    if not any(c in string.ascii_lowercase for c in p):
        return False
    if not any(c in string.ascii_uppercase for c in p):
        return False
    if not any(c in string.digits for c in p):
        return False
    if not any(c in SYMBOLS for c in p):
        return False
    return True
