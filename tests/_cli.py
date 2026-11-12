"""Entry point for subprocess tests: register the fake driver, then run the real CLI."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gorde.cli.main import main
from gorde.sources import registry
from tests.fake_driver import FakeDriver

registry.register(FakeDriver)
main()
