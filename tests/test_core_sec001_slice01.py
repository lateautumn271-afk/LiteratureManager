"""No real file system mutations or native Windows calls in this suite."""
from __future__ import annotations

import dataclasses
import unittest

from literature_manager.native_boundary_contract import (
    STATUS_SUCCESS, STATUS_PENDING, STATUS_INVALID_INFO_CLASS,
    STATUS_FILE_IS_A_DIRECTORY, STATUS_ACCESS_DENIED, STATUS_NOT_IMPLEMENTED,
    BoundaryRefusal, NativeOutcome, NativeCompletionReceipt, CompletionResult,
    classify_native_ntstatus, validate_native_leaf, normalize_ntstatus,
    resolve_pending_read_only,
)
from literature_manager.sec001_restricted_core import (
    SecurityBlocked, SecurityGateSnapshot, StageSnapshot,
    observe_stage, secure_replace, secure_delete, commit_repair_staged,
    export_archival_success, require_destructive_capability,
)


class F01NativeClassificationTests(unittest.TestCase):
    def test_success(self):
        self.assertEqual(classify_native_ntstatus(STATUS_SUCCESS, call_executed=True, entry_point_available=True), NativeOutcome.SUCCESS)

    def test_unsupported_info(self):
        self.assertEqual(classify_native_ntstatus(STATUS_INVALID_INFO_CLASS, call_executed=True, entry_point_available=True), NativeOutcome.REQUEST_UNSUPPORTED)

    def test_directory_type(self):
        self.assertEqual(classify_native_ntstatus(STATUS_FILE_IS_A_DIRECTORY, call_executed=True, entry_point_available=True), NativeOutcome.REQUEST_UNSUPPORTED)

    def test_denied(self):
        self.assertEqual(classify_native_ntstatus(STATUS_ACCESS_DENIED, call_executed=True, entry_point_available=True), NativeOutcome.PERMISSION_DENIED)

    def test_not_implemented(self):
        self.assertEqual(classify_native_ntstatus(STATUS_NOT_IMPLEMENTED, call_executed=True, entry_point_available=True), NativeOutcome.API_UNAVAILABLE)

    def test_api_missing_no_call(self):
        self.assertEqual(classify_native_ntstatus(0, call_executed=False, entry_point_available=False), NativeOutcome.API_UNAVAILABLE)

    def test_spoofed_missing_entry_with_call(self):
        with self.assertRaises(BoundaryRefusal):
            classify_native_ntstatus(0, call_executed=True, entry_point_available=False)

    def test_no_call_has_status(self):
        with self.assertRaises(BoundaryRefusal):
            classify_native_ntstatus(0, call_executed=False, entry_point_available=True)

    def test_informational_never_success(self):
        self.assertEqual(classify_native_ntstatus(0x40000001, call_executed=True, entry_point_available=True), NativeOutcome.NONFINAL_INFORMATIONAL)

    def test_unknown_failure(self):
        self.assertEqual(classify_native_ntstatus(0xC00000FE, call_executed=True, entry_point_available=True), NativeOutcome.NATIVE_FAILURE)

    def test_signed_ntstatus(self):
        self.assertEqual(normalize_ntstatus(-1073741790), 0xC0000022)

    def test_reject_invalid_native_status(self):
        for bad in (None, True, '5', 1 << 36, -(1 << 37)):
            with self.subTest(bad=repr(bad)), self.assertRaises(BoundaryRefusal):
                normalize_ntstatus(bad)

    def test_reject_non_boolean_provenance(self):
        with self.assertRaises(BoundaryRefusal):
            classify_native_ntstatus(0, call_executed=1, entry_point_available=True)


class F02PrecheckTests(unittest.TestCase):
    def test_legal_nonbmp(self):
        self.assertEqual(validate_native_leaf('安全🧬.pdf'), '安全🧬.pdf'.encode('utf-16-le'))

    def test_exact_utf16_limit(self):
        self.assertEqual(len(validate_native_leaf('x'*253+'🧬', max_utf16_units=255)), 510)

    def test_oversized_utf16(self):
        with self.assertRaises(BoundaryRefusal):
            validate_native_leaf('x'*254+'🧬')

    def test_forbidden_names(self):
        names=('', '.', '..', '../x', 'x/y', r'x\y', r'\??\C:', 'a:stream', 'CON', 'con.txt', 'LPT9', 'COM¹.txt',
               '\x00', 'x\x00y', 'a.', 'a ', 'foo\x01', 'foo\x7f', 'x'*256, 'a\ud800',
               'x?y', 'x*y', 'x|y', 'x<y', 'x>y', 'x"y', 'CONOUT$')
        for name in names:
            with self.subTest(name=repr(name)), self.assertRaises(BoundaryRefusal):
                validate_native_leaf(name)

    def test_nontext_name(self):
        for bad in (None, [], b'x', 5):
            with self.subTest(bad=repr(bad)), self.assertRaises(BoundaryRefusal):
                validate_native_leaf(bad)

    def test_cannot_override_limit_to_unbounded(self):
        for x in (0, 256, None, '255', True):
            with self.subTest(x=repr(x)), self.assertRaises(BoundaryRefusal):
                validate_native_leaf('ok', max_utf16_units=x)


class F03CompletionTests(unittest.TestCase):
    def receipt(self, **changes):
        base = NativeCompletionReceipt(
            call_id='call001', pending_observed=True, native_status_domain='NTSTATUS',
            first_ntstatus=STATUS_PENDING, final_ntstatus=STATUS_SUCCESS,
            iosb_ntstatus=STATUS_SUCCESS, iosb_information=18,
            event_signaled=True, identity_confirmed_on_consumed_object=True,
            bytes_read_from_verified_handle=18)
        return dataclasses.replace(base, **changes)

    def test_read_only_completion(self):
        self.assertEqual(resolve_pending_read_only(self.receipt()), CompletionResult.VERIFIED_READ_ONLY)

    def test_event_not_signaled(self):
        self.assertEqual(resolve_pending_read_only(self.receipt(event_signaled=False)), CompletionResult.NOT_FINAL)

    def test_pending_unchanged(self):
        self.assertEqual(resolve_pending_read_only(self.receipt(final_ntstatus=None)), CompletionResult.NOT_FINAL)

    def test_iosb_unavailable(self):
        self.assertEqual(resolve_pending_read_only(self.receipt(iosb_ntstatus=None)), CompletionResult.NOT_FINAL)

    def test_pipe_identity_not_verified(self):
        with self.assertRaises(BoundaryRefusal):
            resolve_pending_read_only(self.receipt(identity_confirmed_on_consumed_object=False))

    def test_outcome_not_success(self):
        for k in ('final_ntstatus','iosb_ntstatus'):
            with self.subTest(k=k), self.assertRaises(BoundaryRefusal):
                resolve_pending_read_only(self.receipt(**{k: STATUS_ACCESS_DENIED}))

    def test_wrong_byte_count(self):
        with self.assertRaises(BoundaryRefusal):
            resolve_pending_read_only(self.receipt(bytes_read_from_verified_handle=17))

    def test_wrong_domain(self):
        with self.assertRaises(BoundaryRefusal):
            resolve_pending_read_only(self.receipt(native_status_domain='WIN32'))

    def test_did_not_really_pending(self):
        with self.assertRaises(BoundaryRefusal):
            resolve_pending_read_only(self.receipt(first_ntstatus=STATUS_SUCCESS))

    def test_blank_call_id(self):
        with self.assertRaises(BoundaryRefusal):
            resolve_pending_read_only(self.receipt(call_id=' '))

    def test_zero_byte_read_is_final_but_not_destructive(self):
        self.assertEqual(resolve_pending_read_only(self.receipt(iosb_information=0, bytes_read_from_verified_handle=0)), CompletionResult.VERIFIED_READ_ONLY)


class SEC001SafetyTests(unittest.TestCase):
    def test_staged_is_only_historical(self):
        x=observe_stage(StageSnapshot('s1', 'REPAIR_STAGED', 'abc', '99'))
        self.assertEqual(x.classification,'REVIEW_ONLY')
        self.assertFalse(x.authorizes_any_effect)
        self.assertEqual(x.reason, 'STALE_SNAPSHOT_POSSIBLE')

    def test_unknown_stage_is_not_authority(self):
        self.assertFalse(observe_stage(StageSnapshot('s2','SUCCESS')).authorizes_any_effect)

    def test_no_native_lease_issued(self):
        self.assertFalse(SecurityGateSnapshot().destructive_ready)
        self.assertFalse(SecurityGateSnapshot(sec001='PASS',safe_replace='PASS',toctou='PASS',t1='PASS').destructive_ready)

    def test_destructive_operations_never_called(self):
        for fn in (secure_replace, secure_delete, commit_repair_staged, export_archival_success):
            with self.subTest(fn=fn.__name__), self.assertRaises(SecurityBlocked):
                fn('anything')

    def test_new_destructive_operations_blocked(self):
        for action in ('stage', 'replace', 'unlink', 'delete', 'export_success', 'create_hardlink'):
            with self.subTest(action=action), self.assertRaises(SecurityBlocked):
                require_destructive_capability(action)

    def test_invalid_snapshot(self):
        with self.assertRaises(SecurityBlocked):
            observe_stage({'state':'REPAIR_STAGED'})


if __name__=='__main__':
    unittest.main()
