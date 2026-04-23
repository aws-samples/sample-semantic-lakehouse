"""
Root pytest configuration.

Registers a Hypothesis profile named "fast" that caps property-based tests at
25 examples (down from the per-test default of 100) and disables Hypothesis's
deadline checks. The profile is loaded by default so `uv run pytest` stays
snappy; override per-run with `HYPOTHESIS_PROFILE=default uv run pytest ...`
when you want the full 100-example sweep.

Per-test `@settings(max_examples=100)` calls are ignored when the active
profile's cap is lower — Hypothesis uses `min(profile.max_examples,
per_test.max_examples)`. That means we can dial the whole suite down from one
place without editing each property test.
"""

from __future__ import annotations

import os

from hypothesis import HealthCheck, settings


settings.register_profile(
    "fast",
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "fast"))
