"""Pytest config for ``infra/tests``.

Ensures ``infra/lambdas`` is on ``sys.path`` so that:

1. ``password_setter.py`` can ``import cfnresponse`` at test time and pick up
   the local stub rather than failing because the AWS-provided runtime module
   is not present off-Lambda.
2. ``from password_setter import handler`` works without turning the
   directory into a full package (the directory does have an ``__init__.py``
   so both forms work, but the ``sys.path`` tweak keeps the import path
   identical to the one the Lambda runtime sees).
"""

from __future__ import annotations

import sys
from pathlib import Path

LAMBDAS_DIR = Path(__file__).resolve().parents[1] / "lambdas"

# Prepend so the local stub beats anything else named ``cfnresponse``.
if str(LAMBDAS_DIR) not in sys.path:
    sys.path.insert(0, str(LAMBDAS_DIR))
