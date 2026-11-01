"""Smoke tests for the official baseline (stdlib unittest only).

They assert the negative property that matters: the baseline cannot mutate a
user file because every non-allow-listed capability raises before doing I/O.

Run: python -m unittest discover -s tests -t . -v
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
    ALLOWED_CAPABILITIES,
    CAPABILITY_GATES,
    CAPABILITY_POLICY,
    DENIED_CAPABILITIES,
    CapabilityDisabled,
    is_enabled,
    require_capability,
)


class BaselineTest(unittest.TestCase):
    def test_version_is_baseline_and_status_is_open(self):
        self.assertEqual(__version__, "0.1.0-baseline")
        self.assertEqual(__status__, "P1_OPEN_NOT_PRODUCTION")

    def test_policy_is_fail_closed_allow_list(self):
        self.assertEqual(CAPABILITY_POLICY, "FAIL_CLOSED_ALLOWLIST_ONLY")
        self.assertEqual(ALLOWED_CAPABILITIES, frozenset({"read_metadata"}))
        self.assertFalse(ALLOWED_CAPABILITIES & DENIED_CAPABILITIES)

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
        self.assertEqual(expected, set(DENIED_CAPABILITIES))
        for capability in expected:
            with self.subTest(capability=capability):
                self.assertFalse(is_enabled(capability))
                with self.assertRaises(CapabilityDisabled):
                    require_capability(capability)

    def test_require_capability_raises_and_names_the_gate(self):
        for capability in sorted(DENIED_CAPABILITIES):
            with self.subTest(capability=capability):
                with self.assertRaises(CapabilityDisabled) as ctx:
                    require_capability(capability)
                message = str(ctx.exception)
                self.assertIn(capability, message)
                self.assertIn(CAPABILITY_GATES[capability], message)

    def test_name_variants_are_denied_not_aliased_away(self):
        # The previous deny-list compared raw strings, so these spellings
        # passed. Normalisation must fold them onto the denied name.
        for variant in (
            "DELETE_FILE",
            "Delete_File",
            "delete_file ",
            " delete_file",
            "delete-file",
            "Delete File",
            "DLETE_FILE",  # typo: unknown names are refused too
            "frobnicate",
            "",
            "   ",
        ):
            with self.subTest(variant=variant):
                self.assertFalse(is_enabled(variant))
                with self.assertRaises(CapabilityDisabled):
                    require_capability(variant)

    def test_non_string_capability_is_denied(self):
        for value in (None, 0, b"read_metadata", ["read_metadata"], object()):
            with self.subTest(value=value):
                self.assertFalse(is_enabled(value))
                with self.assertRaises(CapabilityDisabled):
                    require_capability(value)

    def test_only_allow_listed_capability_is_enabled(self):
        self.assertTrue(is_enabled("read_metadata"))
        self.assertTrue(is_enabled(" READ_METADATA "))
        self.assertIsNone(require_capability("read_metadata"))


if __name__ == "__main__":
    unittest.main()
