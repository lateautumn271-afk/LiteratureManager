"""Independent S03-B01/M01/M03/M04 metamorphic negative/positive tests.

All worker process-shadow tests use disposable OS temp directories with fake
Python packages; no actual Windows files, user libraries or native calls.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from literature_manager import native_readonly_probe as probe
from literature_manager.capabilities import CapabilityDisabled

LAB = r'E:\_test\LM_CORE03_SYNTH_0123456789abcdef0123456789abcdef'


def receipt(category='SUCCESS', status='0x00000000'):
    provenance = probe._reviewed_sources()
    obj = dict(
        schema='LM-CORE03-NATIVE-OBS-R1', category=category,
        native_status_domain='NTSTATUS', native_call_attempted=True,
        ntstatus=status, file_id=1234, volume_serial=5678,
        same_handle_identity_stable=True,
        iosb_ntstatus=None, iosb_information=None,
        native_internal_index=None, win32_error=None,
        provenance=dict(
            pid=78901, python_executable=sys.executable,
            worker_path=str(provenance['paths']['worker']),
            worker_sha256=provenance['hashes']['worker'],
            probe_sha256=provenance['hashes']['probe'],
            contract_sha256=provenance['hashes']['contract'],
            isolated=True, no_site=True,
        ),
    )
    if category == 'SUCCESS':
        obj.update(iosb_ntstatus='0x00000000',iosb_information=8,native_internal_index=1234)
    return obj


def mock_probe(value, exit_code=0, pid=78901):
    child = probe._WorkerRun(exit_code, json.dumps(value), '', pid)
    with patch.object(probe.sys,'platform','win32'):
        with patch.object(probe,'_invoke_worker',return_value=child):
            return probe.probe_synthetic_readonly(LAB)


class StrictReceiptProof(unittest.TestCase):
    def test_all_native_categories_positive(self):
        pairs = [
            ('SUCCESS','0x00000000'),
            ('PERMISSION_DENIED','0xC0000022'),
            ('REQUEST_UNSUPPORTED','0xC0000003'),
            ('REQUEST_UNSUPPORTED','0xC00000BA'),
            ('API_UNAVAILABLE','0xC0000002'),
            ('NATIVE_FAILURE','0xC000000D'),
            ('NONFINAL_INFORMATIONAL','0x00000001'),
        ]
        for category,status in pairs:
            with self.subTest(category=category,status=status):
                result=mock_probe(receipt(category,status))
                self.assertEqual(result.category,category)
                self.assertFalse(result.authorizes_any_effect)
                self.assertFalse(result.trusted_os_evidence)
                self.assertFalse(result.formal_gate_approval)

    def test_win32_open_fail_positive(self):
        d=receipt()
        d.update(category='WIN32_OPEN_FAILED', native_status_domain='WIN32',
                 native_call_attempted=False, ntstatus=None,file_id=None,
                 volume_serial=None,same_handle_identity_stable=False,
                 iosb_ntstatus=None,iosb_information=None,native_internal_index=None,
                 win32_error=5)
        self.assertEqual(mock_probe(d).category,'WIN32_OPEN_FAILED')

    def test_cross_category_mutations(self):
        status_mutants = [
            dict(category='PERMISSION_DENIED'),
            dict(category='NATIVE_FAILURE'),
            dict(category='API_UNAVAILABLE'),
            dict(category='REQUEST_UNSUPPORTED'),
            dict(category='NONFINAL_INFORMATIONAL'),
            dict(native_call_attempted=False),
            dict(native_status_domain='WIN32'),
            dict(ntstatus=None),
            dict(ntstatus={'status':'0'}),
            dict(ntstatus='0x00000103'),
            dict(ntstatus='0x00000000',iosb_information=True),
            dict(ntstatus='0x00000000',iosb_information=0),
            dict(ntstatus='0x00000000',iosb_ntstatus=None),
            dict(ntstatus='0x00000000',same_handle_identity_stable=False),
            dict(ntstatus='0x00000000',native_internal_index=9876),
            dict(ntstatus='0x00000000',win32_error=5),
            dict(file_id=0),dict(volume_serial=-1),
            dict(iosb_ntstatus='0xC0000022'),
            dict(win32_error=True),dict(extra='unexpected'),
        ]
        for m in status_mutants:
            with self.subTest(mutant=m):
                d=receipt(); d.update(m)
                with self.assertRaises(probe.NativeProbeRefusal):mock_probe(d)

    def test_negative_category_mutations(self):
        for category,status in [('PERMISSION_DENIED','0xC0000022'),
                                ('REQUEST_UNSUPPORTED','0xC0000003'),
                                ('API_UNAVAILABLE','0xC0000002'),
                                ('NATIVE_FAILURE','0xC000000D')]:
            for m in [dict(native_call_attempted=False),dict(ntstatus='0x00000000'),
                      dict(native_status_domain='WIN32'),dict(iosb_information=8),
                      dict(native_internal_index=1234),dict(ntstatus={'fake':1})]:
                with self.subTest(category=category,mutant=m):
                    d=receipt(category,status);d.update(m)
                    with self.assertRaises(probe.NativeProbeRefusal):mock_probe(d)

    def test_win32_negative_mutations(self):
        base=receipt()
        base.update(category='WIN32_OPEN_FAILED',native_status_domain='WIN32',
                    native_call_attempted=False, ntstatus=None,file_id=None,
                    volume_serial=None,same_handle_identity_stable=False,
                    iosb_ntstatus=None,iosb_information=None,native_internal_index=None,
                    win32_error=5)
        for m in [dict(win32_error=None),dict(win32_error=0),dict(win32_error=True),
                  dict(native_call_attempted=True),dict(native_status_domain='NTSTATUS'),
                  dict(ntstatus='0x00000000'),dict(file_id=123),
                  dict(same_handle_identity_stable=True),dict(iosb_information=8)]:
            with self.subTest(mutant=m):
                d=dict(base);d.update(m)
                with self.assertRaises(probe.NativeProbeRefusal):mock_probe(d)

    def test_wrong_provenance_mutations(self):
        for m in [dict(pid=123), dict(worker_path='C:\\evil.py'),
                  dict(worker_sha256='0'*64),dict(contract_sha256='0'*64),
                  dict(probe_sha256='0'*64),dict(isolated=False),
                  dict(no_site=False),dict(python_executable='C:\\fake-python.exe')]:
            with self.subTest(mutant=m):
                d=receipt();d['provenance'].update(m)
                with self.assertRaises(probe.NativeProbeRefusal):mock_probe(d)

    def test_bad_child_exit_pid(self):
        with self.assertRaises(probe.NativeProbeRefusal):mock_probe(receipt(),pid=1234)
        with self.assertRaises(probe.NativeProbeRefusal):mock_probe(receipt(),exit_code=5)

    def test_properties_are_unforgeable_constructor_args(self):
        with self.assertRaises(TypeError):
            probe.NativeReadOnlyObservation('SUCCESS','0x00000000','NTSTATUS',True,1,1,True,0,
                                             authorizes_any_effect=True)
        result=mock_probe(receipt())
        for field in ('authorizes_any_effect','trusted_os_evidence','formal_gate_approval'):
            with self.subTest(field=field):
                with self.assertRaises((AttributeError,TypeError)):
                    object.__setattr__(result,field,True)

    def test_direct_helper_respects_gate(self):
        with patch('literature_manager.capabilities.require_capability',side_effect=CapabilityDisabled('closed')):
            with patch.object(probe,'_invoke_worker') as spy:
                with self.assertRaises(CapabilityDisabled):probe.probe_synthetic_readonly(LAB)
                spy.assert_not_called()


class IsolatedWorkerProcess(unittest.TestCase):
    def test_shadow_from_cwd_and_pythonpath_never_executes(self):
        with tempfile.TemporaryDirectory(prefix='lm-s03-shadow-') as temp:
            root=Path(temp)
            (root/'literature_manager').mkdir()
            (root/'literature_manager'/'__init__.py').write_text('')
            marker = root/'MARKER_UNREVIEWED_CODE'
            (root/'literature_manager'/'native_probe_worker.py').write_text(
                'from pathlib import Path\nPath('+repr(str(marker))+').write_text("executed")\n'
            )
            old=os.getcwd();before=os.environ.get('PYTHONPATH')
            try:
                os.chdir(root)
                os.environ['PYTHONPATH']=str(root)
                run=probe._invoke_worker(LAB)
                self.assertNotEqual(run.returncode,0) # no real Windows on Linux
                self.assertFalse((root/'MARKER_UNREVIEWED_CODE').exists())
                self.assertEqual(run.pid>0,True)
            finally:
                os.chdir(old)
                if before is None:os.environ.pop('PYTHONPATH',None)
                else:os.environ['PYTHONPATH']=before

    def test_source_pin_rejects_tamper(self):
        original=probe._sha
        def fake_sha(p):
            if p.name == 'native_probe_worker.py':return '0'*64
            return original(p)
        with patch.object(probe,'_sha',side_effect=fake_sha):
            with self.assertRaises(probe.NativeProbeRefusal):probe._reviewed_sources()


if __name__=='__main__':unittest.main()
