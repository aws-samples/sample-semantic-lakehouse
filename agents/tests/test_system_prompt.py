"""
Guards against .format() placeholder drift in the Unified Agent's
``SYSTEM_PROMPT`` template.

Background
----------

``agents.unified_agent.agent.create_unified_agent`` calls
``SYSTEM_PROMPT.format(glue_database=..., s3_table_bucket=...,
neptune_endpoint=...)`` to produce the final system prompt at runtime.
Every literal brace in the template must therefore be doubled
(``{{`` / ``}}``) — Python's format parser treats a single ``{...}``
as a named placeholder, and any field it encounters that isn't one of
the three expected names raises ``KeyError`` at agent-construction
time.

We hit that exact bug once: a prompt edit added

    Your response MUST start with ``{`` and end with ``}``

and every NLP / semantic request then failed with
``KeyError: '`` and end with\\n``'`` because the format parser thought
``{`` and end with\\n``}`` was a placeholder name.

These tests are a cheap, permanent smoke check so the same class of
error surfaces in CI rather than post-deploy.
"""

from __future__ import annotations

import string

import pytest

from agents.unified_agent.agent import SYSTEM_PROMPT


# The canonical set of placeholders create_unified_agent passes to
# .format(). If the prompt ever starts needing a new interpolation,
# this constant is the single place to extend — and the mismatch test
# below will catch any drift in the meantime.
EXPECTED_PLACEHOLDERS: frozenset[str] = frozenset(
    {"glue_database", "s3_table_bucket", "neptune_endpoint"}
)


def _parse_placeholders(template: str) -> set[str]:
    """Return the set of named placeholders in ``template``.

    Uses :class:`string.Formatter` so the detection logic matches
    exactly what ``str.format`` itself does — we don't want to second-
    guess which braces are literal vs. interpolated, we want to ask
    the real parser.
    """
    return {
        field
        for _literal, field, _spec, _conv in string.Formatter().parse(template)
        if field is not None
    }


def test_system_prompt_formats_without_keyerror() -> None:
    """``SYSTEM_PROMPT.format(...)`` with the three expected kwargs succeeds.

    This is the bug-for-bug regression guard for the KeyError we hit
    after adding bare ``{`` / ``}`` to describe the strict-JSON output
    contract. Any unescaped brace the prompt picks up later will show
    up here as a KeyError (if the parser sees a new placeholder name)
    or a ValueError (if the brace pairing is malformed).
    """
    SYSTEM_PROMPT.format(
        glue_database="dummy_db",
        s3_table_bucket="dummy-bucket",
        neptune_endpoint="dummy.endpoint",
    )


def test_system_prompt_has_only_expected_placeholders() -> None:
    """The prompt must not gain or lose placeholders without an explicit update.

    Tests both directions:

    * New placeholder sneaking in (e.g. an unescaped ``{`` that happens
      to produce a valid-looking name) → fails because the set grows.
    * Intended placeholder removed → fails because the set shrinks.

    Either way the fix is deliberate: update :data:`EXPECTED_PLACEHOLDERS`
    and the ``create_unified_agent`` call site together, in one commit.
    """
    actual = _parse_placeholders(SYSTEM_PROMPT)
    assert actual == EXPECTED_PLACEHOLDERS, (
        "SYSTEM_PROMPT placeholder set drifted.\n"
        f"  expected: {sorted(EXPECTED_PLACEHOLDERS)}\n"
        f"  actual:   {sorted(actual)}\n"
        "If this is intentional, update EXPECTED_PLACEHOLDERS in this test "
        "and the .format() call in create_unified_agent in lockstep. "
        "If it isn't, you probably left a bare `{` or `}` in the prompt — "
        "double them to `{{` / `}}`."
    )


@pytest.mark.parametrize(
    "missing_key",
    sorted(EXPECTED_PLACEHOLDERS),
)
def test_system_prompt_requires_each_placeholder(missing_key: str) -> None:
    """Omitting any single expected placeholder raises ``KeyError``.

    Negative control for the format contract: if someone accidentally
    hardcodes one of the three values in the template (e.g. replaces
    ``{glue_database}`` with the literal DB name), the placeholder
    drops out and this parametrization flips it from "KeyError" to
    "passes with a missing kwarg" — which the equality check in the
    main placeholder test above would have already caught, but
    demonstrating the inverse here documents the contract explicitly.
    """
    kwargs = {k: "x" for k in EXPECTED_PLACEHOLDERS if k != missing_key}
    with pytest.raises(KeyError):
        SYSTEM_PROMPT.format(**kwargs)
