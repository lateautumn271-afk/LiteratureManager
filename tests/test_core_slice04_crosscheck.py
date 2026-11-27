"""S04-B01 independently authored mutation assertions (NOT Reviewer source)."""
from __future__ import annotations
import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tests.test_core_slice04_evidence import V3EvidenceFailClosed


class S04CrosscheckMutations(V3EvidenceFailClosed):
    """Reuse the source-bound synthetic test fixture; mutate one field at a time."""

    def test_full_record_baseline_remains_consistent(self):
        got = self.run_check()
        self.assertTrue(got['record_self_consistent'], got['record_problems'])
        self.assertTrue(got['current_source_verified'], got['source_problems'])
        self.assertFalse(got['trusted_os_evidence'])

    def test_four_cli_crosscheck_escape_classes_are_rejected(self):
        # This covers four classes from the supplied Planner instructions.
        # NOT a claim to have run the absent independent Reviewer reproduction.
        cases = (
            ('wrong worker exit', 'native_positive', 'worker_exit_code', 9),
            ('wrong experiment volume', 'native_positive', 'volume_serial', 123),
            ('wrong worker source', 'native_positive', 'contract_source_sha256', 'a'*64),
            ('invalid evidence type', 'native_positive', 'evidence_type', 'SYNTHETIC_NEGATIVE'),
        )
        cli = Path(__file__).resolve().parents[1] / 'tools' / 'verify_slice04_evidence.py'
        for tag, case, field, replacement in cases:
            with self.subTest(case=tag):
                original=copy.deepcopy(self.ev)
                item=next(x for x in self.ev['results'] if x['case']==case)
                obj=item if field=='evidence_type' else item['detail']
                obj[field]=replacement
                self.save_evidence()
                run=subprocess.run([sys.executable,str(cli),'--repo',str(self.repo),
                                    '--evidence',str(self.ev_path),'--v3-manifest',str(self.v3),
                                    '--integration-manifest',str(self.full),'--collector',str(self.collector)],
                                   capture_output=True,text=True)
                self.assertEqual(run.returncode, 2, (tag,run.stdout,run.stderr))
                result=json.loads(run.stdout)
                self.assertFalse(result['record_self_consistent'], tag)
                self.assertFalse(result['current_source_verified'], tag)
                self.ev=original

    def test_extended_field_mutations_rejected(self):
        positive = lambda: next(x for x in self.ev['results'] if x['case']=='native_positive')
        attribute = lambda: next(x for x in self.ev['results'] if x['case']=='attribute_only_worker_under_exclusive_holder')
        shadow = lambda: next(x for x in self.ev['results'] if x['case']=='actual_child_worker_shadow_negative')
        scenarios = [
            ('positive pid', lambda:positive()['detail'].__setitem__('worker_pid',0)),
            ('positive exit bool', lambda:positive()['detail'].__setitem__('worker_exit_code',False)),
            ('positive python path', lambda:positive()['detail'].__setitem__('python_executable','C:/fake/python.exe')),
            ('positive worker path', lambda:positive()['detail'].__setitem__('worker_path','C:/fake/native_probe_worker.py')),
            ('positive worker hash',lambda:positive()['detail'].__setitem__('worker_source_sha256','1'*64)),
            ('positive probe hash',lambda:positive()['detail'].__setitem__('probe_source_sha256','1'*64)),
            ('positive win32 error',lambda:positive()['detail'].__setitem__('win32_error',5)),
            ('positive identity',lambda:positive()['detail'].__setitem__('volume_serial',385)),
            ('volume top',lambda:self.ev['volume'].__setitem__('volume_serial',385)),
            ('python version',lambda:self.ev.__setitem__('python_version','Python 3.11 x86')),
            ('platform',lambda:self.ev.__setitem__('platform','Linux-x86_64')),
            ('windows version',lambda:self.ev.__setitem__('windows_version','foo')),
            ('collector pid',lambda:self.ev.__setitem__('process_pid',False)),
            ('python digest',lambda:self.ev.__setitem__('python_executable_sha256','bad')),
            ('attribute pid',lambda:attribute()['detail'].__setitem__('worker_pid','10')),
            ('attribute exit',lambda:attribute()['detail'].__setitem__('worker_exit_code',3)),
            ('attribute contract digest',lambda:attribute()['detail'].__setitem__('contract_source_sha256','b'*64)),
            ('attribute worker identity',lambda:attribute()['detail'].__setitem__('file_id',70)),
            ('shadow worker pid',lambda:shadow().__setitem__('worker_pid',0)),
            ('shadow worker source',lambda:shadow().__setitem__('source_sha256','1'*64)),
            ('shadow evidence type',lambda:shadow().__setitem__('evidence_type','SYNTHETIC_NEGATIVE')),
            ('precheck evidence type',lambda:next(x for x in self.ev['results'] if x['case']=='invalid_names_no_worker_dispatch').__setitem__('evidence_type','REAL_WINDOWS_NTQUERY')),
            ('pending missing message',lambda:next(x for x in self.ev['results'] if x['case']=='simulated_status_pending_receipt').pop('error_message')),
            ('false preservation',lambda:self.ev.__setitem__('lab_files_preserved',False)),
        ]
        for tag, change in scenarios:
            with self.subTest(tag=tag):
                old=copy.deepcopy(self.ev)
                change()
                self.save_evidence()
                got=self.run_check()
                self.assertFalse(got['record_self_consistent'], (tag,got))
                self.assertFalse(got['current_source_verified'], tag)
                self.ev=old

    def test_legitimate_attribute_win32_open_failure_is_expressible(self):
        attr = next(x for x in self.ev['results'] if x['case']=='attribute_only_worker_under_exclusive_holder')['detail']
        attr.update(category='WIN32_OPEN_FAILED',native_status_domain='WIN32',native_call_attempted=False,
                    same_handle_identity_stable=False,win32_error=32)
        for field in ('ntstatus','iosb_ntstatus','iosb_information','file_id','volume_serial','native_internal_index'):
            attr[field]=None
        self.save_evidence()
        got=self.run_check()
        self.assertTrue(got['record_self_consistent'], got['record_problems'])
        self.assertTrue(got['current_source_verified'], got['source_problems'])
        self.assertFalse(got['trusted_os_evidence'])

    def test_failed_attribute_open_with_native_success_bits_rejected(self):
        attr = next(x for x in self.ev['results'] if x['case']=='attribute_only_worker_under_exclusive_holder')['detail']
        attr.update(category='WIN32_OPEN_FAILED',native_status_domain='WIN32',native_call_attempted=False,
                    same_handle_identity_stable=False,win32_error=32)
        for field in ('ntstatus','iosb_ntstatus','iosb_information','file_id','volume_serial','native_internal_index'):
            attr[field]=None
        attr['ntstatus']='0x00000000'
        self.save_evidence()
        self.assertFalse(self.run_check()['record_self_consistent'])
