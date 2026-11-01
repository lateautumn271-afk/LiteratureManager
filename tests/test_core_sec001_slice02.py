"""Slice02: actual baseline entrypoint -> nonauthorizing CORE contracts."""
from __future__ import annotations
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from literature_manager.capabilities import (
    ALLOWED_CAPABILITIES, CapabilityDisabled, inspect_core_read_only,
    require_capability, is_enabled,
)
from literature_manager.core_readonly_facade import (
    NativeStatusClaim, DiagnosticRefusal, ReadOnlyCoreDiagnostic,
)
from literature_manager.native_boundary_contract import (
    NativeCompletionReceipt, BoundaryRefusal, STATUS_PENDING,
)
from literature_manager.sec001_restricted_core import StageSnapshot, SecurityBlocked, secure_delete


def pending(*, identity=True, signaled=True, iosb=18, length=18):
    return NativeCompletionReceipt(
        call_id='synthetic-receipt', pending_observed=True,
        native_status_domain='NTSTATUS', first_ntstatus=STATUS_PENDING,
        final_ntstatus=0, iosb_ntstatus=0, iosb_information=iosb,
        event_signaled=signaled,
        identity_confirmed_on_consumed_object=identity,
        bytes_read_from_verified_handle=length,
    )


class OfficialEntrypointTests(unittest.TestCase):
    def test_baseline_allow_list_is_unchanged(self):
        self.assertEqual(ALLOWED_CAPABILITIES, frozenset({'read_metadata'}))

    def test_official_stage_entry_is_review_only(self):
        for state in ('REPAIR_STAGED', 'SUCCESS', 'PENDING', 'UNKNOWN'):
            with self.subTest(state=state):
                diagnostic = inspect_core_read_only('stage', StageSnapshot('S', state))
                self.assertEqual(diagnostic.kind, 'stage')
                self.assertEqual(diagnostic.outcome, 'REVIEW_ONLY')
                self.assertFalse(diagnostic.authorizes_any_effect)
                self.assertFalse(diagnostic.trusted_os_evidence)
                self.assertFalse(diagnostic.formal_gate_approval)

    def test_non_stage_payload_rejected(self):
        for evidence in ({'persisted_state': 'SUCCESS'}, 'REPAIR_STAGED', None):
            with self.subTest(evidence=evidence):
                with self.assertRaises(DiagnosticRefusal):
                    inspect_core_read_only('stage', evidence)

    def test_official_leaf_check_does_not_dispatch(self):
        d = inspect_core_read_only('leaf', '安全文件.pdf')
        self.assertEqual(d.outcome, 'PRECHECK_ACCEPTED_NOT_DISPATCHED')
        self.assertIn('per_volume_limit_unverified', d.detail)
        self.assertFalse(d.authorizes_any_effect)

    def test_unsafe_leaves_rejected(self):
        for leaf in ('..', 'a/b', 'CON.txt', 'x:stream', 'x.', '\ud800'):
            with self.subTest(leaf=repr(leaf)):
                with self.assertRaises(BoundaryRefusal):
                    inspect_core_read_only('leaf', leaf)

    def test_ntstatus_is_explicitly_caller_claim(self):
        d = inspect_core_read_only('ntstatus', NativeStatusClaim(0, True, True))
        self.assertEqual(d.outcome, 'CALLER_CLAIM_SUCCESS')
        self.assertFalse(d.trusted_os_evidence)
        self.assertFalse(d.formal_gate_approval)

    def test_native_denial_remains_diagnostic(self):
        d = inspect_core_read_only('ntstatus', NativeStatusClaim(0xC0000022, True, True))
        self.assertEqual(d.outcome, 'CALLER_CLAIM_PERMISSION_DENIED')
        self.assertFalse(d.authorizes_any_effect)

    def test_status_without_call_rejected(self):
        with self.assertRaises(BoundaryRefusal):
            inspect_core_read_only('ntstatus', NativeStatusClaim(0, False, True))

    def test_pending_positive_is_never_native_proof(self):
        d = inspect_core_read_only('pending', pending())
        self.assertEqual(d.outcome, 'CALLER_CLAIM_VERIFIED_READ_ONLY')
        self.assertFalse(d.trusted_os_evidence)
        self.assertFalse(d.authorizes_any_effect)
        self.assertFalse(d.formal_gate_approval)

    def test_pending_not_signaled(self):
        d = inspect_core_read_only('pending', pending(signaled=False))
        self.assertEqual(d.outcome, 'CALLER_CLAIM_NOT_FINAL')

    def test_pending_identity_mismatch_rejected(self):
        with self.assertRaises(BoundaryRefusal):
            inspect_core_read_only('pending', pending(identity=False))

    def test_pending_bytes_mismatch_rejected(self):
        with self.assertRaises(BoundaryRefusal):
            inspect_core_read_only('pending', pending(length=9))

    def test_invalid_kind_fails_closed(self):
        for kind in (None, [], 0, '', 'delete', 'replace', 'stage_candidate', 'read_metadata'):
            with self.subTest(kind=kind):
                with self.assertRaises(DiagnosticRefusal):
                    inspect_core_read_only(kind, None)

    def test_invalid_payloads_fail_closed(self):
        for kind in ('leaf', 'ntstatus', 'pending'):
            with self.subTest(kind=kind):
                with self.assertRaises(DiagnosticRefusal):
                    inspect_core_read_only(kind, {'spoof': True})

    def test_read_metadata_gate_checked_before_facade(self):
        with patch('literature_manager.capabilities.require_capability',
                   side_effect=CapabilityDisabled('deny')) as g:
            with patch('literature_manager.core_readonly_facade.inspect_read_only_claim') as spy:
                with self.assertRaises(CapabilityDisabled):
                    inspect_core_read_only('stage', StageSnapshot('a','SUCCESS'))
                g.assert_called_once_with('read_metadata')
                spy.assert_not_called()

    def test_destructive_gate_and_sec001_still_block(self):
        for op in ('delete_file', 'stage_candidate', 'commit_staged_repair', 'replace_file', 'write_library_index'):
            with self.subTest(op=op):
                self.assertFalse(is_enabled(op))
                with self.assertRaises(CapabilityDisabled):
                    require_capability(op)
        with self.assertRaises(SecurityBlocked):
            secure_delete('fake')

    def test_results_are_frozen_and_untrusted(self):
        from dataclasses import FrozenInstanceError
        d = inspect_core_read_only('stage', StageSnapshot('a','REPAIR_STAGED'))
        self.assertIsInstance(d, ReadOnlyCoreDiagnostic)
        with self.assertRaises(FrozenInstanceError):
            d.authorizes_any_effect = True

    def test_no_path_or_database_side_effects(self):
        with patch('builtins.open', side_effect=AssertionError('open')):
            with patch('os.unlink', side_effect=AssertionError('unlink')):
                with patch('sqlite3.connect', side_effect=AssertionError('sqlite')):
                    d1 = inspect_core_read_only('stage', StageSnapshot('abc','REPAIR_STAGED'))
                    d2 = inspect_core_read_only('leaf', '文献.pdf')
                    self.assertFalse(d1.authorizes_any_effect)
                    self.assertFalse(d2.authorizes_any_effect)


if __name__ == '__main__':
    unittest.main()
