"""V3-R01/R02: no missing-repo success; portable source binding and drift refusal."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / 'src') not in sys.path:
    sys.path.insert(0, str(SOURCE / 'src'))
from literature_manager.slice04_evidence_chain import verify, INTEGRATION_SOURCE

FIX = SOURCE / 'tests' / 'fixtures' / 'slice04'


class V3EvidenceFailClosed(unittest.TestCase):
    def setUp(self):
        self.ctx = tempfile.TemporaryDirectory(prefix='slice04_negative_')
        self.addCleanup(self.ctx.cleanup)
        base = Path(self.ctx.name)
        self.repo = base / 'repo'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(self.repo), 'config', 'user.email', 'test@example.invalid'], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(self.repo), 'config', 'user.name', 'Local fixture'], check=True, capture_output=True)
        (self.repo / 'README').write_text('fixture\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', 'README'], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(self.repo), 'commit', '-qm', 'source fixture'], check=True, capture_output=True)
        self.head = subprocess.check_output(['git', '-C', str(self.repo), 'rev-parse', 'HEAD'], text=True).strip()
        for rel in INTEGRATION_SOURCE:
            dst = self.repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / rel, dst)
        self.ev = json.loads((FIX / 'reference_evidence_v3.json').read_text(encoding='utf-8'))
        self.ev['root'] = str(self.repo.resolve())
        self.ev['git_head'] = self.head
        # The fixture is transplanted into a newly created repository.
        # Preserve the cross-record relation between repo and Worker path.
        for item in self.ev['results']:
            if item.get('case') in ('native_positive', 'attribute_only_worker_under_exclusive_holder'):
                item['detail']['worker_path'] = str(self.repo / 'src/literature_manager/native_probe_worker.py')
        self.ev_path = base / 'evidence.json'
        self.v3 = base / 'PATCH_OUTPUT_SHA256.json'
        self.full = base / 'REVIEWED_SOURCE_SHA256.json'
        self.collector = base / 'collector_v3.txt'
        shutil.copyfile(FIX / 'PATCH_OUTPUT_SHA256.json', self.v3)
        shutil.copyfile(FIX / 'REVIEWED_SOURCE_SHA256.json', self.full)
        shutil.copyfile(FIX / 'reference_collector_v3.txt', self.collector)
        self.save_evidence()

    def save_evidence(self):
        self.ev_path.write_text(json.dumps(self.ev, ensure_ascii=False, indent=2), encoding='utf-8')

    def run_check(self, repo=None):
        return verify(self.ev_path, repo if repo is not None else self.repo,
                      self.v3, self.full, self.collector)

    def test_exact_known_source_and_evidence_is_current_verified_lab_only(self):
        r = self.run_check()
        self.assertTrue(r['record_self_consistent'], r['record_problems'])
        self.assertTrue(r['current_source_verified'], r['source_problems'])
        self.assertEqual(r['status'], 'CURRENT_SOURCE_VERIFIED_LAB_ONLY')
        self.assertFalse(r['trusted_os_evidence'])
        self.assertFalse(r['formal_gate_approval'])
        self.assertFalse(r['t1_ancestry_proven'])

    def test_nonexistent_repo_fails_even_when_record_valid(self):
        r = self.run_check(self.repo / 'absent')
        self.assertEqual(r['status'], 'REJECTED')
        self.assertTrue(r['record_self_consistent'])
        self.assertFalse(r['current_source_verified'])
        self.assertIn('repository directory missing', ' '.join(r['source_problems']))

    def test_missing_worktree_source_refused(self):
        (self.repo / 'src/literature_manager/native_probe_worker.py').unlink()
        r = self.run_check()
        self.assertFalse(r['current_source_verified'])
        self.assertIn('source file unavailable', ' '.join(r['source_problems']))

    def test_modified_worktree_source_refused(self):
        p = self.repo / 'src/literature_manager/native_probe_worker.py'
        p.write_bytes(p.read_bytes() + b'\n# unreviewed mutation\n')
        r = self.run_check()
        self.assertFalse(r['current_source_verified'])
        self.assertIn('source content differs', ' '.join(r['source_problems']))

    def test_raw_only_line_ending_drift_not_claimed_current(self):
        p = self.repo / 'src/literature_manager/native_probe_worker.py'
        p.write_bytes(p.read_bytes().replace(b'\n', b'\r\n'))
        r = self.run_check()
        self.assertFalse(r['current_source_verified'])
        self.assertIn('evidence raw/canonical source differs', ' '.join(r['source_problems']))

    def test_reviewed_integration_source_drift_refused(self):
        p = self.repo / 'src/literature_manager/core_readonly_facade.py'
        p.write_bytes(p.read_bytes() + b'\n# changed\n')
        r = self.run_check()
        self.assertFalse(r['current_source_verified'])
        self.assertIn('source content differs', ' '.join(r['source_problems']))

    def test_altered_v3_manifest_refused(self):
        data = json.loads(self.v3.read_text())
        data['src/literature_manager/native_probe_worker.py'] = '0' * 64
        self.v3.write_text(json.dumps(data))
        r = self.run_check()
        self.assertFalse(r['current_source_verified'])
        self.assertIn('v3 manifest', ' '.join(r['source_problems']))

    def test_integration_manifest_missing_refused(self):
        self.full.unlink()
        r = self.run_check()
        self.assertFalse(r['current_source_verified'])
        self.assertIn('integration manifest unavailable', ' '.join(r['source_problems']))

    def test_collector_changed_record_rejected(self):
        self.collector.write_bytes(self.collector.read_bytes() + b'\n# fake\n')
        r = self.run_check()
        self.assertFalse(r['record_self_consistent'])
        self.assertFalse(r['current_source_verified'])
        self.assertIn('collector bytes differ', ' '.join(r['record_problems']))

    def test_evidence_head_mismatch_refused(self):
        self.ev['git_head'] = '0' * 40
        self.save_evidence()
        r = self.run_check()
        self.assertFalse(r['current_source_verified'])
        self.assertIn('Git HEAD differs', ' '.join(r['source_problems']))

    def test_evidence_root_mismatch_refused(self):
        self.ev['root'] = str(self.repo / 'wrong')
        self.save_evidence()
        self.assertFalse(self.run_check()['current_source_verified'])

    def test_evidence_source_hash_spoof_refused(self):
        self.ev['source_units']['src/literature_manager/native_probe_worker.py']['raw_sha256'] = '0'*64
        self.save_evidence()
        self.assertFalse(self.run_check()['current_source_verified'])

    def test_record_pass_not_accepted_as_source_pass(self):
        self.repo.rename(self.repo.with_name('moved'))
        r = self.run_check()
        self.assertTrue(r['record_self_consistent'])
        self.assertEqual(r['status'], 'REJECTED')
        self.assertFalse(r['current_source_verified'])

    def test_duplicate_case_cannot_pass(self):
        self.ev['results'].append(copy.deepcopy(self.ev['results'][0]))
        self.save_evidence()
        self.assertFalse(self.run_check()['record_self_consistent'])

    def test_wrong_evidence_pending_result_refused(self):
        for item in self.ev['results']:
            if item['case'] == 'simulated_status_pending_receipt':
                item['outcome'] = 'PASS'
        self.save_evidence()
        self.assertFalse(self.run_check()['record_self_consistent'])

    def test_git_root_wrong_refused(self):
        extra = self.repo / 'nested'
        extra.mkdir()
        r = self.run_check(extra)
        self.assertFalse(r['current_source_verified'])

    def test_cli_nonexistent_repo_exit_nonzero(self):
        script = SOURCE / 'tools' / 'verify_slice04_evidence.py'
        p = subprocess.run([sys.executable, str(script), '--repo', str(self.repo / 'absent'),
                            '--evidence', str(self.ev_path), '--v3-manifest', str(self.v3),
                            '--integration-manifest', str(self.full), '--collector', str(self.collector)],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertFalse(json.loads(p.stdout)['current_source_verified'])


if __name__ == '__main__':
    unittest.main()
