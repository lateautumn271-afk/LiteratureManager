"""Slice03 native collector: only synthetic Windows read-only observations."""
import json
import subprocess
import sys
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch
SRC = Path(__file__).resolve().parents[1] / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from literature_manager.capabilities import (ALLOWED_CAPABILITIES, CapabilityDisabled,
                                             inspect_core_native_synthetic_read_only)
from literature_manager.native_readonly_probe import (
    NativeProbeRefusal, NativeReadOnlyObservation, probe_synthetic_readonly,
    _reviewed_sources, _WorkerRun)
from literature_manager.native_boundary_contract import BoundaryRefusal

LAB = r'E:\_test\LM_CORE03_SYNTH_0123456789abcdef0123456789abcdef'

class NativeEntryTests(unittest.TestCase):
    def test_windows_abi_struct_sizes(self):
        import ctypes
        from literature_manager.native_probe_worker import BY_HANDLE_FILE_INFORMATION, IO_STATUS_BLOCK
        self.assertEqual(ctypes.sizeof(BY_HANDLE_FILE_INFORMATION),52)
        self.assertEqual(ctypes.sizeof(IO_STATUS_BLOCK), 16 if ctypes.sizeof(ctypes.c_void_p)==8 else 8)

    def test_allow_list_unchanged(self):
        self.assertEqual(ALLOWED_CAPABILITIES, frozenset({'read_metadata'}))

    def test_invalid_names_refused_before_dispatch(self):
        for leaf in ('..','a/b','a\\b', 'a:stream','CON','probe.txt.','\ud800', '安全.pdf',''):
            with self.subTest(leaf=repr(leaf)):
                with patch('literature_manager.native_readonly_probe._invoke_worker') as spy:
                    with self.assertRaises((BoundaryRefusal,NativeProbeRefusal)):
                        inspect_core_native_synthetic_read_only(LAB, leaf)
                    spy.assert_not_called()

    def test_only_explicit_synthetic_root(self):
        for root in ('E:\\', 'C:\\Windows', r'E:\__Matters__\LiteratureManager',
                     r'E:\_test\..\other', r'E:\_test\LM_CORE03_SYNTH_abc',
                     'E:/_test/LM_CORE03_SYNTH_0123456789abcdef0123456789abcdef',
                     'E:\\_test\\LM_CORE03_SYNTH_0123456789abcdef0123456789abcdef\\'):
            with self.subTest(root=root):
                with patch('literature_manager.native_readonly_probe._invoke_worker') as spy:
                    with self.assertRaises(NativeProbeRefusal):
                        probe_synthetic_readonly(root)
                    spy.assert_not_called()

    def test_non_windows_refuses(self):
        with patch('literature_manager.native_readonly_probe.sys.platform','linux'):
            with patch('literature_manager.native_readonly_probe._invoke_worker') as spy:
                with self.assertRaises(NativeProbeRefusal):
                    probe_synthetic_readonly(LAB)
                spy.assert_not_called()

    def test_capability_is_checked_first(self):
        with patch('literature_manager.capabilities.require_capability',side_effect=CapabilityDisabled('closed')):
            with patch('literature_manager.native_readonly_probe._invoke_worker') as spy:
                with self.assertRaises(CapabilityDisabled):
                    inspect_core_native_synthetic_read_only(LAB)
                spy.assert_not_called()

    def _run_mock(self, obj, code=0):
        obj = dict(obj)
        obj.setdefault('iosb_ntstatus', None)
        obj.setdefault('iosb_information', None)
        obj.setdefault('native_internal_index', None)
        obj.setdefault('win32_error', None)
        obj.setdefault('provenance', dict(
            pid=1234567, python_executable=sys.executable,
            worker_path=str(_reviewed_sources()['paths']['worker']),
            worker_sha256=_reviewed_sources()['hashes']['worker'],
            probe_sha256=_reviewed_sources()['hashes']['probe'],
            contract_sha256=_reviewed_sources()['hashes']['contract'],
            isolated=True, no_site=True,
        ))
        obj['schema'] = obj.get('schema')
        result = _WorkerRun(code,json.dumps(obj),'',1234567)
        with patch('literature_manager.native_readonly_probe.sys.platform','win32'):
            with patch('literature_manager.native_readonly_probe._invoke_worker',return_value=result):
                return inspect_core_native_synthetic_read_only(LAB)

    def test_native_success_always_nonauthorizing(self):
        d=self._run_mock(dict(schema='LM-CORE03-NATIVE-OBS-R1',category='SUCCESS',
            native_status_domain='NTSTATUS',native_call_attempted=True,
            ntstatus='0x00000000',iosb_ntstatus='0x00000000',iosb_information=8,native_internal_index=123,file_id=123,volume_serial=456,
            same_handle_identity_stable=True))
        self.assertIsInstance(d,NativeReadOnlyObservation)
        self.assertEqual(d.category,'SUCCESS')
        self.assertFalse(d.trusted_os_evidence)
        self.assertFalse(d.authorizes_any_effect)
        self.assertFalse(d.formal_gate_approval)
        with self.assertRaises(FrozenInstanceError):
            d.authorizes_any_effect=True

    def test_fake_success_refused(self):
        for updates in [dict(native_call_attempted=False), dict(file_id=0),
                        dict(volume_serial='bad'),dict(same_handle_identity_stable=False),
                        dict(ntstatus='0x00000103'),dict(native_status_domain='WIN32'),
                        dict(iosb_ntstatus='0x00000103'),dict(iosb_information=0),
                        dict(native_internal_index=999)]:
            obj=dict(schema='LM-CORE03-NATIVE-OBS-R1',category='SUCCESS',
                native_status_domain='NTSTATUS',native_call_attempted=True,
                ntstatus='0x00000000',iosb_ntstatus='0x00000000',iosb_information=8,native_internal_index=123,file_id=123,volume_serial=456,
                same_handle_identity_stable=True)
            obj.update(updates)
            with self.subTest(updates=updates):
                with self.assertRaises(NativeProbeRefusal): self._run_mock(obj)

    def test_worker_failure_and_timeout_refused(self):
        with patch('literature_manager.native_readonly_probe.sys.platform','win32'):
            with patch('literature_manager.native_readonly_probe._invoke_worker',side_effect=subprocess.TimeoutExpired(['x'],10)):
                with self.assertRaises(NativeProbeRefusal): probe_synthetic_readonly(LAB)
            with patch('literature_manager.native_readonly_probe._invoke_worker',return_value=subprocess.CompletedProcess([],5,'','pending')):
                with self.assertRaises(NativeProbeRefusal): probe_synthetic_readonly(LAB)

    def test_worker_refusal_classification_non_authority(self):
        d=self._run_mock(dict(schema='LM-CORE03-NATIVE-OBS-R1',category='WIN32_OPEN_FAILED',
            native_status_domain='WIN32',native_call_attempted=False,win32_error=5,
            ntstatus=None,file_id=None,volume_serial=None,same_handle_identity_stable=False))
        self.assertFalse(d.native_call_attempted)
        self.assertFalse(d.authorizes_any_effect)

    def test_provenance_scheme_invalid(self):
        with self.assertRaises(NativeProbeRefusal):
            self._run_mock(dict(schema='fake',category='SUCCESS',
                 native_status_domain='NTSTATUS',native_call_attempted=True,
                 ntstatus='0x00000000',iosb_ntstatus='0x00000000',iosb_information=8,native_internal_index=123,file_id=123,volume_serial=456,
                 same_handle_identity_stable=True))

if __name__ == '__main__': unittest.main()
