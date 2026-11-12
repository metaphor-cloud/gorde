"""Generated documentation must match the code."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_capability_matrix_and_config_reference_are_current() -> None:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "gen_docs.py"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_capability_matrix_lists_every_engine() -> None:
    from gorde.sources.registry import available_engines

    text = (ROOT / "docs" / "capabilities.md").read_text(encoding="utf-8")
    for engine in available_engines():
        if engine == "fake":  # registered by the test suite only
            continue
        assert f"| {engine} " in text or f" {engine} |" in text
