#!/usr/bin/env python3
"""Run the repository's offline unit and integration tests from any working directory."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMPORT_PATHS = (
    ROOT / 'lab' / 'dev1',
    ROOT / 'optimization',
    ROOT / 'integrations' / 'opencode',
    ROOT / 'testing' / 'harness',
    ROOT / 'tools' / 'project_transfer',
)
for path in reversed(IMPORT_PATHS):
    sys.path.insert(0, str(path))


def main() -> int:
    suite = unittest.defaultTestLoader.discover(
        str(ROOT / 'testing' / 'tests'), pattern='test_*.py'
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    raise SystemExit(main())
