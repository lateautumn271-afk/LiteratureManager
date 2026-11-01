"""Smoke tests for the official baseline (stdlib unittest only).

They assert the negative property that matters: the baseline cannot mutate a
user file because every destructive capability raises before doing I/O.

Run: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from literature_manager import __status__, __version__  # noqa: E402
from literature_manager.capabilities import (  # noqa: E402
    CAPABILITY_GATES,
    DENIED_CAPABILITIES,
    CapabilityDisabled,
    is_enabled,
    require_capability,
)


class BaselineTest(unittest.TestCase):
    def test_version_is_baseline_and_status_is_open(self):
        self.assertEqual(__version__, "0.1.0-baseline")
        self.assertEqual(__status__, "P1_OPEN_NOT_PRODUCTION")

    def test_every_destructive_capability_is_denied(self):
        expected = {
            "delete_file",
            "delete_tree",
            "overwrite_file",
            "replace_file",
            "rename_ancestor",
            "archive_move",
            "stage_candidate",
            "commit_staged_repair",
            "download_fulltext",
            "write_library_index",
        }
        self.assertLessEqual(expected, DENIED_CAPABILITIES)
        for capability in expected:
            with self.subTest(capability=capability):
                self.assertFalse(is_enabled(capability))

    def test_require_capability_raises_and_names_the_gate(self):
        for capability in sorted(DENIED_CAPABILITIES):
            with self.subTest(capability=capability):
                with self.assertRaises(CapabilityDisabled) as ctx:
                    require_capability(capability)
                message = str(ctx.exception)
                self.assertIn(capability, message)
                self.assertIn(CAPABILITY_GATES[capability], message)

    def test_unknown_capability_is_not_denied_by_default(self):
        # Unknown names are not destructive by themselves, and no
        # implementation for them exists in this tree.
        self.assertTrue(is_enabled("read_metadata"))


if __name__ == "__main__":
    unittest.main()
