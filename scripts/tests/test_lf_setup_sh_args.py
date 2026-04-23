"""
Unit test for the flag-peeling loop in `scripts/lf-setup.sh`.

Background
----------
`scripts/lf-setup.sh` sits between the other deploy scripts and the Python
driver `scripts/lf_setup.py`. Before calling `common.sh::parse_args` — which
only understands the project-wide flags (`--stack-name`, `--region`, `--email`,
`--env-name`, `--neptune-size`) — the wrapper peels off its own four flags
(`--dry-run`, `--revoke`, `--disable-iam-allowed-principals`, `--verbose`)
into an `LF_FLAGS` array, and forwards everything else to `parse_args` via
`_PASSTHROUGH`. See design.md §Components and Interfaces item 13.

The wrapper ends with `exec uv run python ...`, so we cannot simply `source`
the whole file and inspect state — the shell would be replaced mid-execution.
Instead, we lift the exact peeling block out of the live script at test time
(between the `LF_FLAGS=()` initializer and the closing `done`), drop it into
a self-contained harness that runs only the peeler, and assert that each
input-output pair behaves as the wrapper intends.

Validates: Requirement 11.6
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
LF_SETUP_SH = REPO_ROOT / "scripts" / "lf-setup.sh"


# ---------------------------------------------------------------------------
# Peeler extraction
# ---------------------------------------------------------------------------
#
# Pull out the snippet that runs between (and including) `LF_FLAGS=()` and the
# `done` that closes the `for arg in "$@"; do ... done` loop. Matching the
# first `done` after the `case`/`esac` is good enough because the wrapper
# contains exactly one such loop (verified by `test_peeler_block_is_unique`
# below).


_PEELER_RE = re.compile(
    r"(?ms)^LF_FLAGS=\(\).*?^done\s*$",
)


def _extract_peeler_block() -> str:
    source = LF_SETUP_SH.read_text(encoding="utf-8")
    matches = _PEELER_RE.findall(source)
    if len(matches) != 1:  # pragma: no cover - diagnostic guard
        raise AssertionError(
            f"expected exactly one LF_FLAGS peeler block in {LF_SETUP_SH}, "
            f"found {len(matches)}"
        )
    return matches[0]


@pytest.fixture(scope="module")
def peeler_block() -> str:
    return _extract_peeler_block()


@pytest.fixture(scope="module")
def bash_path() -> str:
    bash = shutil.which("bash")
    if bash is None:  # pragma: no cover - CI always has bash
        pytest.skip("bash not on PATH")
    return bash


def _run_peeler(
    bash: str, peeler_block: str, argv: list[str], tmp_path: Path
) -> tuple[list[str], list[str]]:
    """Run the extracted peeler against ``argv`` and return ``(LF_FLAGS, _PASSTHROUGH)``.

    A deterministic NUL-separated serialization of the two arrays is printed
    so that flag values containing spaces (none today, but defensively) round
    trip without ambiguity.
    """
    harness = tmp_path / "harness.sh"
    harness.write_text(
        # `set -u` catches any accidental unset-variable regression in the
        # extracted snippet. `set -e` is deliberately NOT enabled because the
        # real wrapper inherits `set -euo pipefail` from common.sh but we are
        # running the snippet in isolation.
        "#!/usr/bin/env bash\n"
        "set -u\n"
        f"{peeler_block}\n"
        # Emit each array element as a NUL-terminated token, with a sentinel
        # line separating the two arrays so the Python side can split cleanly.
        'printf "LF_FLAGS_START\\n"\n'
        'for e in ${LF_FLAGS[@]+"${LF_FLAGS[@]}"}; do printf "%s\\0" "$e"; done\n'
        'printf "\\nLF_FLAGS_END\\n"\n'
        'printf "PASSTHROUGH_START\\n"\n'
        'for e in ${_PASSTHROUGH[@]+"${_PASSTHROUGH[@]}"}; do printf "%s\\0" "$e"; done\n'
        'printf "\\nPASSTHROUGH_END\\n"\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        [bash, str(harness), *argv],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"harness exited {proc.returncode}\n"
        f"stdout: {proc.stdout!r}\nstderr: {proc.stderr!r}"
    )
    stdout = proc.stdout

    def _section(name: str) -> list[str]:
        m = re.search(
            rf"{name}_START\n(.*)\n{name}_END",
            stdout,
            flags=re.DOTALL,
        )
        assert m is not None, f"section {name} missing from harness output: {stdout!r}"
        body = m.group(1)
        if not body:
            return []
        # Tokens are NUL-terminated; drop the trailing empty from the final \0.
        tokens = body.split("\0")
        if tokens and tokens[-1] == "":
            tokens = tokens[:-1]
        return tokens

    return _section("LF_FLAGS"), _section("PASSTHROUGH")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_peeler_block_is_unique() -> None:
    """The wrapper must contain exactly one `LF_FLAGS`-peeling loop.

    This keeps the extraction regex honest: if someone adds a second
    `LF_FLAGS=()` initializer, the extractor will notice.
    """
    source = LF_SETUP_SH.read_text(encoding="utf-8")
    matches = _PEELER_RE.findall(source)
    assert len(matches) == 1, f"expected 1 peeler block, found {len(matches)}"


def test_empty_argv(bash_path: str, peeler_block: str, tmp_path: Path) -> None:
    lf, pt = _run_peeler(bash_path, peeler_block, [], tmp_path)
    assert lf == []
    assert pt == []


def test_dry_run_alone(bash_path: str, peeler_block: str, tmp_path: Path) -> None:
    lf, pt = _run_peeler(bash_path, peeler_block, ["--dry-run"], tmp_path)
    assert lf == ["--dry-run"]
    assert pt == []


def test_revoke_alone(bash_path: str, peeler_block: str, tmp_path: Path) -> None:
    lf, pt = _run_peeler(bash_path, peeler_block, ["--revoke"], tmp_path)
    assert lf == ["--revoke"]
    assert pt == []


def test_disable_iam_allowed_alone(
    bash_path: str, peeler_block: str, tmp_path: Path
) -> None:
    lf, pt = _run_peeler(
        bash_path, peeler_block, ["--disable-iam-allowed-principals"], tmp_path
    )
    assert lf == ["--disable-iam-allowed-principals"]
    assert pt == []


def test_verbose_alone(bash_path: str, peeler_block: str, tmp_path: Path) -> None:
    lf, pt = _run_peeler(bash_path, peeler_block, ["--verbose"], tmp_path)
    assert lf == ["--verbose"]
    assert pt == []


def test_mixed_flags_and_passthrough(
    bash_path: str, peeler_block: str, tmp_path: Path
) -> None:
    """Flags from both camps, interleaved, preserve their relative order."""
    argv = [
        "--dry-run",
        "--region",
        "us-east-1",
        "--revoke",
        "--stack-name",
        "demo",
        "--disable-iam-allowed-principals",
    ]
    lf, pt = _run_peeler(bash_path, peeler_block, argv, tmp_path)
    assert lf == ["--dry-run", "--revoke", "--disable-iam-allowed-principals"]
    assert pt == ["--region", "us-east-1", "--stack-name", "demo"]


def test_unknown_flags_pass_through(
    bash_path: str, peeler_block: str, tmp_path: Path
) -> None:
    """Anything we don't recognize goes to `_PASSTHROUGH` for `parse_args`."""
    argv = ["--unknown-flag", "--email", "demo@example.com", "--env-name", "demo"]
    lf, pt = _run_peeler(bash_path, peeler_block, argv, tmp_path)
    assert lf == []
    assert pt == argv


def test_all_four_lf_flags_together(
    bash_path: str, peeler_block: str, tmp_path: Path
) -> None:
    argv = ["--dry-run", "--revoke", "--disable-iam-allowed-principals", "--verbose"]
    lf, pt = _run_peeler(bash_path, peeler_block, argv, tmp_path)
    assert lf == argv
    assert pt == []


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
