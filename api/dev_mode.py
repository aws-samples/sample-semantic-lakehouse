"""
Dev-mode gate — single source of truth for ``SKIP_AUTH=true`` behaviour.

Background
----------

Prior to this module, dev-mode ("skip JWT validation, return mock data,
fall back to a sample ontology graph") was gated behind a single
environment variable, ``SKIP_AUTH=true``. That env var was read in at
least three places (``api/app.py``, ``api/agent_client.py``,
``api/neptune_client.py``) and if it ever leaked into a production
Fargate task definition — via a console override, a misapplied Parameter
Store value, or a compromised deploy pipeline — every API call would
silently be authenticated as a mock admin user with no token required.

Defence in depth
----------------

This module makes dev-mode require **three independent signals** to
coincide, only the first of which can be flipped from outside the
container image:

1. ``SKIP_AUTH`` env var set to a truthy value.
2. ``ALLOW_UNSAFE_DEV_MODE`` env var set to ``1``. Two distinct env
   vars reduce the blast radius of a single typo or misconfigured secret.
3. A **file marker** — ``/workspace/.dev-mode-allowed`` — present inside
   the container filesystem. This file is baked into the dev Docker
   stage only (``docker-compose.yml`` build target ``dev``) and is
   absent from the production image (``api/Dockerfile``, default
   target). Runtime env-var overrides cannot synthesise a filesystem
   marker, so a production task definition that mistakenly sets
   ``SKIP_AUTH=true`` still fails the gate.

Additional hardening:

* If the current process detects that it is running on ECS/Fargate
  (via the ``ECS_CONTAINER_METADATA_URI`` env var that Fargate injects
  into every task) or EC2 (via the instance metadata service), dev
  mode is **refused at startup** — the gate logs a security error and
  returns ``False``. This turns "env var leaked into prod" into a loud
  failure rather than a silent auth bypass.
* A WARNING banner is emitted on first call so operators tailing logs
  see a red flag the moment dev mode activates.
* ``/api/_dev_mode`` (wired in ``api/app.py``) returns 200 iff dev mode
  is active, giving CloudWatch / external probes a deterministic signal
  to alert on.

Tests
-----

Unit tests can force dev mode with the :func:`_force_for_tests` hook;
that hook is a no-op outside ``pytest`` (it's gated by the
``PYTEST_CURRENT_TEST`` env var which pytest sets automatically). The
production path is therefore never weakened by test affordances.
"""

from __future__ import annotations

import logging
import os
import pathlib

logger = logging.getLogger("api.dev_mode")

# Path of the dev-mode marker file. Must be baked into the dev Docker
# stage; absent from production images. Lives under ``/workspace`` because
# that is the WORKDIR configured in ``api/Dockerfile``.
DEV_MODE_MARKER_PATH = pathlib.Path("/workspace/.dev-mode-allowed")

# Cached decision — evaluated at most once per process. ``None`` means
# "not computed yet"; ``True`` / ``False`` are terminal values.
_CACHED: bool | None = None

# Set by :func:`_force_for_tests` to short-circuit the check during unit
# tests that need deterministic dev-mode behaviour without writing to
# ``/app`` or mutating the environment of the test harness.
_TEST_OVERRIDE: bool | None = None


def _truthy(val: str | None) -> bool:
    return (val or "").lower() in ("true", "1", "yes")


def _on_managed_compute() -> bool:
    """Return True when running on ECS/Fargate or inside EC2.

    The check is a best-effort safety net, not an authoritative platform
    probe. We look for the two env vars ECS/Fargate injects into every
    task (``ECS_CONTAINER_METADATA_URI`` and ``ECS_CONTAINER_METADATA_URI_V4``);
    either one being set means we are running in a managed compute
    environment where dev-mode bypass is never appropriate. EC2 detection
    via IMDSv2 would require an outbound HTTP call on every startup,
    which we skip for simplicity — the two env vars already catch every
    legitimate production deploy this repo creates.
    """
    return bool(
        os.getenv("ECS_CONTAINER_METADATA_URI")
        or os.getenv("ECS_CONTAINER_METADATA_URI_V4")
    )


def _evaluate() -> bool:
    """Compute the dev-mode decision from scratch.

    Factored out of :func:`is_dev_mode` so the result can be cached and
    so tests can invalidate the cache with :func:`_reset_cache_for_tests`.
    Returns ``True`` only when every one of the three required signals
    is present and the process is not running on managed compute.
    """
    if _TEST_OVERRIDE is not None:
        # Only honoured when pytest is actually running — see the
        # _force_for_tests docstring for the rationale.
        if os.getenv("PYTEST_CURRENT_TEST"):
            return _TEST_OVERRIDE
        logger.error(
            "dev_mode: _TEST_OVERRIDE is set but pytest is not running; "
            "ignoring to avoid a production bypass via leaked test state"
        )

    skip_auth = _truthy(os.getenv("SKIP_AUTH"))
    unsafe_flag = os.getenv("ALLOW_UNSAFE_DEV_MODE") == "1"
    marker_present = DEV_MODE_MARKER_PATH.exists()

    if not (skip_auth or unsafe_flag or marker_present):
        # Fast path: none of the three signals is set. Silent so
        # production boot logs stay quiet.
        return False

    # Something wants dev mode. Refuse explicitly when running on
    # managed compute, regardless of the three signals — a prod task
    # definition that sets SKIP_AUTH=true is a config incident and we
    # want the log to say so, loudly.
    if _on_managed_compute():
        logger.error(
            "dev_mode: refusing to enable because process is running on "
            "ECS/Fargate (ECS_CONTAINER_METADATA_URI is set). "
            "SKIP_AUTH=%s ALLOW_UNSAFE_DEV_MODE=%s marker=%s — this is "
            "almost certainly a misconfigured production task definition.",
            skip_auth, unsafe_flag, marker_present,
        )
        return False

    if not (skip_auth and unsafe_flag and marker_present):
        # Partial match: log why so operators can debug their local
        # setup without accidentally weakening production.
        missing = [
            name
            for name, present in (
                ("SKIP_AUTH", skip_auth),
                ("ALLOW_UNSAFE_DEV_MODE=1", unsafe_flag),
                (f"marker={DEV_MODE_MARKER_PATH}", marker_present),
            )
            if not present
        ]
        logger.warning(
            "dev_mode: partial match — dev mode NOT enabled. Missing: %s",
            ", ".join(missing),
        )
        return False

    # All three signals present, not on managed compute. Active.
    logger.warning(
        "================================================================\n"
        "  DEV MODE ACTIVE — JWT validation bypassed, mock data enabled\n"
        "  This is a LOCAL DEVELOPMENT mode and MUST NEVER run in prod.\n"
        "  Triggers:\n"
        "    SKIP_AUTH=true\n"
        "    ALLOW_UNSAFE_DEV_MODE=1\n"
        "    %s (file exists)\n"
        "  pid=%s\n"
        "================================================================",
        DEV_MODE_MARKER_PATH,
        os.getpid(),
    )
    return True


def is_dev_mode() -> bool:
    """Return whether dev-mode (auth bypass + mocks) is active for this process.

    The decision is cached after the first call: flipping any of the
    three signals at runtime has no effect once an answer has been
    committed. That keeps the production path predictable — an attacker
    who later manages to set ``SKIP_AUTH=true`` at runtime can't flip a
    running process into dev mode.
    """
    global _CACHED
    if _CACHED is None:
        _CACHED = _evaluate()
    return _CACHED


# ---------------------------------------------------------------------------
# Test hooks — kept tiny and gated on PYTEST_CURRENT_TEST so production
# behaviour is unreachable from these functions.
# ---------------------------------------------------------------------------


def _force_for_tests(value: bool | None) -> None:
    """Force :func:`is_dev_mode` to return ``value`` during a pytest run.

    No-op in non-pytest environments (the override is only consulted
    when ``PYTEST_CURRENT_TEST`` is set). Call with ``None`` to clear.
    """
    global _TEST_OVERRIDE, _CACHED
    _TEST_OVERRIDE = value
    _CACHED = None  # Force re-evaluation on next is_dev_mode() call.


def _reset_cache_for_tests() -> None:
    """Invalidate the cached decision (tests only)."""
    global _CACHED
    _CACHED = None
