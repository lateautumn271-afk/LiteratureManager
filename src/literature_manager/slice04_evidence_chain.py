"""Slice04: fail-closed, read-only verification of a Slice03-R1 V3 lab record.

Never authenticates OS events, grants capabilities, validates T1 ancestry, or
changes P1/P2 gates. The supplied evidence can still have been fabricated by
the same account; `current_source_verified` means *only* that locally observed
source bytes, declared repo/Git context, and the V3 record match pinned inputs.
"""
from __future__ import annotations

import hashlib
import json
import ntpath
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import subprocess
from typing import Any

# Deliberately embedded in reviewed code, not loaded from attacker-supplied JSON.
V3_SOURCE = {
    'src/literature_manager/native_probe_worker.py': '6ac36a9c12843879ea867452a7f59aea8ebc9a2704b68030efb27eb2fb82df8f',
    'src/literature_manager/native_readonly_probe.py': 'b0db3afb45f61b3602927425a9139bce2a5c9152c6af9ea819347afba275ed36',
    'tests/test_core_sec001_slice03.py': '950869a36725e48aee13485041c6b8e9f4b142ab217255a2d69b42e7172f4a01',
    'tests/test_core_sec001_slice03_security.py': 'dbb66a254582693a7d314e7f265ecb304a3eae945b4df1f93507d03609e98df5',
}
INTEGRATION_SOURCE = {
    **V3_SOURCE,
    'src/literature_manager/capabilities.py': '6119a3eb1f8ad9ac6563607f154ae83e6e875f405b29187bf48ced64758f054d',
    'src/literature_manager/core_readonly_facade.py': '2982b8662b4c88a72f859cb22a7599fd0b3d9cac3b787c31c1de54b169964404',
    'src/literature_manager/native_boundary_contract.py': 'eca04276b4f54f997307c39d80bf968bf243572a8f1956ea3908c0bf93a78353',
}
V3_COLLECTOR_SHA256 = '97000a987a4e3bfe862c29b5f8df7c42fd4cd44f64a45a7e1b7d66a481d5c146'
# Populated after packaging the two exact JSON manifests. Both are immutable
# reference values, NOT derived from an untrusted manifest at verification time.
V3_MANIFEST_FILE_SHA256 = 'b02da1149e2b7fc201459257d8b6e4ddece4a84706b80822f96ca113b0657c7d'
INTEGRATION_MANIFEST_FILE_SHA256 = '9ee9405223406cf41c12e4c33afbfd151ff2219553ad97bde92d9dc3db721d8c'

EXPECTED_CASES = {
    'native_positive': 'PASS',
    'invalid_names_no_worker_dispatch': 'PASS',
    'missing_synthetic_probe_file': 'REFUSED',
    'real_win32_data_read_sharing_conflict': 'PASS',
    'attribute_only_worker_under_exclusive_holder': 'PASS',
    'actual_child_worker_shadow_negative': 'PASS',
    'simulated_process_failure': 'REFUSED',
    'simulated_status_pending_receipt': 'REFUSED',
}
GATES = {
    'SEC001': 'RED_BLOCKED', 'G2_SAFE_REPLACE': 'BLOCKED',
    'G2_TOCTOU': 'BLOCKED', 'T1': 'NOT_PROVEN',
    'P1': 'NOT_CLOSED', 'P2': 'BLOCKED_B2',
}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canon(data: bytes) -> str:
    data.decode('utf-8', 'strict')
    if b'\r' in data.replace(b'\r\n', b''):
        raise ValueError('unexpected source line endings')
    return sha256(data.replace(b'\r\n', b'\n'))


def _read_regular(path: Path) -> bytes:
    # Reject symlinks (including symlinked ancestors); this is not a T1 race proof.
    if path.is_symlink() or not path.is_file():
        raise ValueError('missing or symlinked regular file: ' + str(path))
    return path.read_bytes()


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(['git', '-C', str(repo), *args],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, encoding='utf-8', errors='replace', timeout=10)
    if p.returncode:
        raise ValueError('Git read-only command failed: ' + ' '.join(args))
    return p.stdout.strip()


def _require(test: object, msg: str, errors: list[str]) -> None:
    if test is not True:
        errors.append(msg)


def _same_path(left: str, right: str) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def verify(
    evidence_file: Path,
    repo: Path,
    v3_manifest: Path,
    integration_manifest: Path,
    collector: Path,
) -> dict[str, Any]:
    """Validate the record and current Git source; no filesystem changes.

    Returns structured failure, never a default PASS when paths do not exist.
    Independent Reviewer acceptance and OS-event authenticity remain separate.
    """
    errors: list[str] = []
    observed: dict[str, Any] = {}
    record_ok = True
    current_ok = True
    try:
        evidence = json.loads(_read_regular(evidence_file).decode('utf-8'))
        if type(evidence) is not dict:
            raise ValueError('evidence root is not an object')
    except (OSError, ValueError, UnicodeError) as exc:
        return _result(['evidence unavailable or invalid: ' + str(exc)], [], {}, False, False)

    # Stage A: verify the *record*, without inferring that any current source
    # exists. This check can establish only record self-consistency.
    re_err: list[str] = []
    _require(evidence.get('schema') == 'LM-CORE03-R1-WINDOWS-EVIDENCE-v3', 'schema mismatch', re_err)
    _require(evidence.get('evidence_collector_revision') == 'SHARE_ACCESS_DATA_HOLDER_FIX_V3', 'collector revision mismatch', re_err)
    _require(evidence.get('synthetic_only') is True, 'synthetic label missing', re_err)
    _require(evidence.get('production_effect') == 'NONE', 'unexpected production effect', re_err)
    _require(evidence.get('reviewer_independence') == 'NOT_ESTABLISHED', 'reviewer provenance misrepresented', re_err)
    _require(type(evidence.get('bits')) is int and evidence['bits'] == 64, 'Windows x64 missing', re_err)
    volume = evidence.get('volume')
    _require(type(volume) is dict and volume.get('file_system') == 'NTFS', 'NTFS missing', re_err)
    for key in ('trusted_os_evidence', 'authorizes_any_effect', 'formal_gate_approval'):
        _require(evidence.get(key) is False, 'unsafe evidence authority flag: ' + key, re_err)
    gates = evidence.get('gates')
    for key, expected in GATES.items():
        _require(type(gates) is dict and gates.get(key) == expected, 'gate inconsistent: ' + key, re_err)
    try:
        collector_bytes = _read_regular(collector)
        _require(sha256(collector_bytes) == V3_COLLECTOR_SHA256, 'collector bytes differ from pinned V3', re_err)
        _require(evidence.get('collector_script_sha256') == sha256(collector_bytes), 'collector digest differs from evidence', re_err)
    except (OSError, ValueError) as exc:
        re_err.append('collector unavailable: ' + str(exc))

    unit_record = evidence.get('source_units')
    _require(type(unit_record) is dict and set(unit_record) == set(V3_SOURCE),
             'record source-unit inventory mismatch', re_err)
    if type(unit_record) is dict:
        for rel, expected in V3_SOURCE.items():
            unit = unit_record.get(rel)
            _require(type(unit) is dict and unit.get('canonical_sha256') == expected
                     and type(unit.get('raw_sha256')) is str
                     and re.fullmatch(r'[0-9a-f]{64}', unit['raw_sha256']) is not None,
                     'record source-unit digest incoherent: ' + rel, re_err)

    cases = evidence.get('results')
    if type(cases) is not list or any(type(x) is not dict for x in cases):
        re_err.append('results are not a list of objects')
        cases = []
    names = [item.get('case') for item in cases]
    _require(all(type(name) is str for name in names) and
             len(cases) == len(EXPECTED_CASES) and set(name for name in names if type(name) is str) == set(EXPECTED_CASES)
             and len(set(name for name in names if type(name) is str)) == len(names),
             'case coverage/duplicates mismatch', re_err)
    index = {item.get('case'): item for item in cases if type(item.get('case')) is str}
    for key, outcome in EXPECTED_CASES.items():
        _require(index.get(key, {}).get('outcome') == outcome, 'incorrect case outcome: ' + key, re_err)
    positive = index.get('native_positive', {}).get('detail')
    if type(positive) is not dict:
        re_err.append('native positive detail absent')
        positive = {}
    for key, value in (
        ('category', 'SUCCESS'), ('ntstatus', '0x00000000'),
        ('iosb_ntstatus', '0x00000000'), ('iosb_information', 8),
        ('native_status_domain', 'NTSTATUS'), ('native_call_attempted', True),
        ('same_handle_identity_stable', True),
    ):
        _require(type(positive.get(key)) is type(value) and positive[key] == value,
                 'native positive inconsistent: ' + key, re_err)
    _require(type(positive.get('file_id')) is int and positive['file_id'] > 0, 'invalid file id', re_err)
    _require(type(positive.get('worker_pid')) is int and positive['worker_pid'] > 0, 'invalid worker pid', re_err)
    _require(type(positive.get('native_internal_index')) is int
             and positive['native_internal_index'] == positive.get('file_id'), 'native index mismatch', re_err)
    _require(type(positive.get('volume_serial')) is int and positive['volume_serial'] >= 0, 'invalid volume', re_err)
    for key in ('trusted_os_evidence', 'authorizes_any_effect', 'formal_gate_approval'):
        _require(positive.get(key) is False, 'native positive authority: ' + key, re_err)
    _require(positive.get('worker_source_sha256') == V3_SOURCE['src/literature_manager/native_probe_worker.py'], 'worker provenance digest mismatch', re_err)
    _require(positive.get('probe_source_sha256') == V3_SOURCE['src/literature_manager/native_readonly_probe.py'], 'probe provenance digest mismatch', re_err)
    _require(positive.get('contract_source_sha256') == INTEGRATION_SOURCE['src/literature_manager/native_boundary_contract.py'], 'contract provenance digest mismatch', re_err)
    _require(evidence.get('positive_sha256_before_after_equal') is True, 'probe before/after hash mismatch', re_err)
    _require(type(evidence.get('positive_probe_sha256')) is str and re.fullmatch(r'[0-9a-f]{64}', evidence['positive_probe_sha256']) is not None,
             'positive probe hash invalid', re_err)
    precheck = index.get('invalid_names_no_worker_dispatch', {})
    _require(precheck.get('outcome') == 'PASS' and type(precheck.get('count')) is int
             and precheck['count'] >= 6 and precheck.get('dispatch_count') == 0,
             'invalid names dispatched', re_err)
    shadow = index.get('actual_child_worker_shadow_negative', {})
    _require(shadow.get('fake_executed') is False and shadow.get('source_sha256') == V3_SOURCE['src/literature_manager/native_probe_worker.py'], 'shadow worker not disproved', re_err)
    share = index.get('real_win32_data_read_sharing_conflict', {}).get('detail')
    _require(type(share) is dict and share.get('generic_read_requested') is True
             and share.get('holder_access') == 'GENERIC_READ'
             and type(share.get('holder_share_mode')) is int and share['holder_share_mode'] == 0
             and share.get('second_access') == 'GENERIC_READ'
             and type(share.get('second_share_mode')) is int and share['second_share_mode'] == 7
             and share.get('second_handle_opened') is False
             and type(share.get('win32_error')) is int and share['win32_error'] == 32,
             'Win32 sharing evidence missing', re_err)
    attr = index.get('attribute_only_worker_under_exclusive_holder', {}).get('detail')
    _require(type(attr) is dict and attr.get('category') in ('SUCCESS', 'WIN32_OPEN_FAILED'), 'attribute worker category invalid', re_err)
    if type(attr) is dict:
        for key in ('authorizes_any_effect', 'trusted_os_evidence', 'formal_gate_approval'):
            _require(attr.get(key) is False, 'attribute worker authority: ' + key, re_err)
        if attr.get('category') == 'SUCCESS':
            _require(attr.get('native_call_attempted') is True and attr.get('native_status_domain') == 'NTSTATUS'
                     and attr.get('same_handle_identity_stable') is True and attr.get('ntstatus') == '0x00000000'
                     and attr.get('iosb_ntstatus') == '0x00000000' and type(attr.get('iosb_information')) is int and attr['iosb_information'] == 8
                     and attr.get('native_internal_index') == positive.get('file_id')
                     and attr.get('file_id') == positive.get('file_id') and attr.get('volume_serial') == positive.get('volume_serial')
                     and attr.get('win32_error') is None, 'attribute success inconsistent', re_err)
        elif attr.get('category') == 'WIN32_OPEN_FAILED':
            _require(attr.get('native_call_attempted') is False and attr.get('native_status_domain') == 'WIN32'
                     and attr.get('same_handle_identity_stable') is False
                     and all(attr.get(x) is None for x in ('ntstatus', 'iosb_ntstatus', 'iosb_information', 'file_id', 'volume_serial', 'native_internal_index'))
                     and type(attr.get('win32_error')) is int and attr['win32_error'] > 0,
                     'attribute Win32 refusal inconsistent', re_err)
    for key in ('missing_synthetic_probe_file','simulated_process_failure','simulated_status_pending_receipt'):
        _require(index.get(key, {}).get('error_type') == 'NativeProbeRefusal', 'negative refusal not demonstrated: '+key, re_err)

    # S04-B01: whole-record consistency, including conditional Win32 refusals.
    # This remains a self-consistency check of caller-provided lab data, not
    # proof that the Windows kernel authored the JSON.
    _verify_whole_windows_record(evidence, index, re_err)

    # Stage B: current source. Every prerequisite must be present and correct;
    # any missing --repo or altered manifest MUST be non-zero (V3-R01/R02).
    source_err: list[str] = []
    manifest_pairs = ((v3_manifest, V3_SOURCE, V3_MANIFEST_FILE_SHA256, 'v3 manifest'),
                      (integration_manifest, INTEGRATION_SOURCE, INTEGRATION_MANIFEST_FILE_SHA256, 'integration manifest'))
    for path, pinned, pinned_file, label in manifest_pairs:
        try:
            raw = _read_regular(path)
            _require(sha256(raw) == pinned_file, label + ' file SHA256 mismatch', source_err)
            decoded = json.loads(raw.decode('utf-8'))
            _require(type(decoded) is dict and decoded == pinned, label + ' content differs from reviewed values', source_err)
        except (OSError, ValueError, UnicodeError) as exc:
            source_err.append(label + ' unavailable or invalid: ' + str(exc))
    if not repo.is_dir() or repo.is_symlink():
        source_err.append('repository directory missing or symlinked')
    else:
        try:
            repo = repo.resolve(strict=True)
            root = Path(_git(repo, 'rev-parse', '--show-toplevel')).resolve(strict=True)
            _require(root == repo, 'provided repo is not the Git root', source_err)
            head = _git(repo, 'rev-parse', 'HEAD')
            observed['git_head'] = head
            observed['git_status_porcelain'] = _git(repo, 'status', '--porcelain=v1', '--untracked-files=normal')
            _require(re.fullmatch(r'[0-9a-f]{40}', head) is not None, 'invalid Git HEAD', source_err)
            _require(evidence.get('git_head') == head, 'Git HEAD differs from recorded evidence', source_err)
            _require(type(evidence.get('root')) is str and _same_path(evidence['root'], str(repo)),
                     'evidence was collected from a different repo path', source_err)
            unit = evidence.get('source_units')
            _require(type(unit) is dict and set(unit) == set(V3_SOURCE), 'evidence source-unit inventory mismatch', source_err)
            if type(unit) is not dict:
                unit = {}
            for rel, expected in INTEGRATION_SOURCE.items():
                path = repo / rel
                # Never accept a symlink in the directory chain as a source proof.
                parts = rel.split('/')
                part = repo
                if any((part := part / component).is_symlink() for component in parts):
                    source_err.append('symlinked source or ancestor: ' + rel)
                    continue
                try:
                    raw = _read_regular(path)
                    canonical_hash = canon(raw)
                    _require(canonical_hash == expected, 'source content differs: ' + rel, source_err)
                    if rel in V3_SOURCE:
                        rec = unit.get(rel)
                        _require(type(rec) is dict and rec.get('canonical_sha256') == expected
                                 and rec.get('raw_sha256') == sha256(raw),
                                 'evidence raw/canonical source differs from current: ' + rel,
                                 source_err)
                    observed.setdefault('source_units', {})[rel] = {
                        'raw_sha256': sha256(raw), 'canonical_sha256': canonical_hash
                    }
                except (OSError, ValueError, UnicodeError) as exc:
                    source_err.append('source file unavailable: ' + rel + ': ' + str(exc))
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            source_err.append('Git/repo validation failed: ' + str(exc))

    record_ok = not re_err
    current_ok = record_ok and not source_err
    return _result(re_err, source_err, observed, record_ok, current_ok)



# S04-B01: explicit closed schema for cross-field consistency; without this,
# positive-case and digest checks can pass while unrelated fields contradict.
_CASE_TYPES = {
    'native_positive': 'REAL_WINDOWS_NTQUERY',
    'invalid_names_no_worker_dispatch': 'TEST_SPY',
    'missing_synthetic_probe_file': 'REAL_WINDOWS_PREOPEN_REFUSAL',
    'real_win32_data_read_sharing_conflict': 'REAL_WINDOWS_CREATEFILE',
    'attribute_only_worker_under_exclusive_holder': 'REAL_WINDOWS_ATTR_ONLY_WORKER',
    'actual_child_worker_shadow_negative': 'REAL_CHILD_PROCESS',
    'simulated_process_failure': 'SYNTHETIC_NEGATIVE',
    'simulated_status_pending_receipt': 'SYNTHETIC_NEGATIVE',
}


def _int_range(value: object, lower: int, upper: int) -> bool:
    return type(value) is int and lower <= value <= upper


def _windows_lab_path(root: object, child: object) -> bool:
    if type(root) is not str or type(child) is not str or not root or not child:
        return False
    # Windows paths in real V3 reports; POSIX paths only in temporary unit tests.
    if ntpath.isabs(root) and len(ntpath.splitdrive(root)[0]) == 2:
        expected = ntpath.join(root, 'src', 'literature_manager', 'native_probe_worker.py')
        return ntpath.normcase(ntpath.normpath(child)) == ntpath.normcase(ntpath.normpath(expected))
    if os.path.isabs(root):
        return _same_path(child, str(Path(root) / 'src/literature_manager/native_probe_worker.py'))
    return False


def _verify_whole_windows_record(e: dict, cases: dict, errs: list[str]) -> None:
    """No external I/O, no authority; refuse inconsistent V3 lab fields."""
    def need(ok: object, reason: str) -> None:
        _require(ok is True, 'S04-B01: ' + reason, errs)

    vol = e.get('volume') if type(e.get('volume')) is dict else {}
    need(type(e.get('platform')) is str and e['platform'].startswith('Windows-'), 'not a Windows platform profile')
    need(type(e.get('windows_version')) is str and 'build=' in e['windows_version'], 'Windows version profile absent')
    need(type(e.get('python_version')) is str and '64 bit' in e['python_version'], 'Python x64 runtime profile absent')
    need(type(e.get('python_executable')) is str and bool(e['python_executable']), 'Python executable absent')
    need(type(e.get('python_executable_sha256')) is str and re.fullmatch(r'[0-9a-f]{64}', e['python_executable_sha256']) is not None,
         'Python interpreter hash absent')
    need(_int_range(e.get('process_pid'), 1, 0xFFFFFFFF), 'collector PID invalid')
    need(_int_range(vol.get('volume_serial'), 0, 0xFFFFFFFF), 'lab volume serial invalid')
    need(_int_range(vol.get('max_component_length'), 1, 32767), 'filesystem component length invalid')
    need(type(e.get('lab_files_preserved')) is bool and e['lab_files_preserved'], 'lab preservation not established by record')
    try:
        dt = datetime.fromisoformat(e['generated_utc'].replace('Z', '+00:00'))
        need(dt.tzinfo is not None, 'timestamp lacks timezone')
    except (KeyError, TypeError, AttributeError, ValueError):
        need(False, 'invalid evidence generation timestamp')

    for case, kind in _CASE_TYPES.items():
        item = cases.get(case)
        need(type(item) is dict and item.get('evidence_type') == kind, 'case/evidence_type mismatch: ' + case)

    positive = cases.get('native_positive', {}).get('detail')
    positive = positive if type(positive) is dict else {}
    attr = cases.get('attribute_only_worker_under_exclusive_holder', {}).get('detail')
    attr = attr if type(attr) is dict else {}

    def worker_fields(d: dict, label: str) -> None:
        need(_int_range(d.get('worker_exit_code'), 0, 0) , label + ' worker exit code is not zero')
        need(_int_range(d.get('worker_pid'), 1, 0xFFFFFFFF), label + ' worker PID invalid')
        need(type(d.get('python_executable')) is str and d.get('python_executable') == e.get('python_executable'),
             label + ' interpreter provenance mismatch')
        need(_windows_lab_path(e.get('root'), d.get('worker_path')),
             label + ' worker path not under reported repo')
        for field, rel in (
            ('worker_source_sha256', 'src/literature_manager/native_probe_worker.py'),
            ('probe_source_sha256', 'src/literature_manager/native_readonly_probe.py'),
            ('contract_source_sha256', 'src/literature_manager/native_boundary_contract.py'),
        ):
            need(d.get(field) == INTEGRATION_SOURCE[rel], label + ' pinned source digest mismatch: ' + field)
        for flag in ('authorizes_any_effect', 'trusted_os_evidence', 'formal_gate_approval'):
            need(d.get(flag) is False, label + ' unauthorized trust flag: ' + flag)

    worker_fields(positive, 'native_positive')
    worker_fields(attr, 'attribute_worker')
    need(positive.get('volume_serial') == vol.get('volume_serial') and
         _int_range(positive.get('volume_serial'), 0, 0xFFFFFFFF),
         'native identity disagrees with experiment volume')
    need(positive.get('win32_error') is None, 'native success contains Win32 error')
    need(positive.get('native_internal_index') == positive.get('file_id') and
         _int_range(positive.get('file_id'), 1, (1 << 64) - 1),
         'native success file identity incoherent')

    if attr.get('category') == 'SUCCESS':
        need(attr.get('worker_exit_code') == 0 and attr.get('win32_error') is None,
             'attribute success process/Win32 contradiction')
        need(attr.get('file_id') == positive.get('file_id') and
             attr.get('volume_serial') == vol.get('volume_serial') and
             attr.get('native_internal_index') == positive.get('file_id'),
             'attribute successful observation identity mismatch')
    elif attr.get('category') == 'WIN32_OPEN_FAILED':
        need(attr.get('worker_exit_code') == 0 and attr.get('native_call_attempted') is False,
             'attribute Win32 failure process/dispatch contradiction')
        need(attr.get('native_status_domain') == 'WIN32' and
             _int_range(attr.get('win32_error'), 1, 0xFFFFFFFF),
             'attribute Win32 failure error/domain contradiction')
        need(all(attr.get(k) is None for k in (
            'ntstatus','iosb_ntstatus','iosb_information','file_id','volume_serial','native_internal_index')),
            'attribute Win32 failure contains native completion or identity')
        need(attr.get('same_handle_identity_stable') is False, 'Win32 failure claimed stable native identity')
    else:
        need(False, 'unknown conditional attribute result')

    shadow = cases.get('actual_child_worker_shadow_negative', {})
    need(_int_range(shadow.get('worker_pid'), 1, 0xFFFFFFFF), 'shadow worker PID invalid')
    need(shadow.get('source_sha256') == positive.get('worker_source_sha256'),
         'shadow and main Worker provenance differ')
    need(shadow.get('fake_executed') is False, 'unreviewed shadow Worker was executed')

    shared = cases.get('real_win32_data_read_sharing_conflict', {}).get('detail')
    shared = shared if type(shared) is dict else {}
    need(shared.get('expected_error') == 'ERROR_SHARING_VIOLATION' and
         shared.get('win32_error') == 32 and
         shared.get('second_handle_opened') is False,
         'Win32 exclusive sharing receipt incoherent')
    for label in ('missing_synthetic_probe_file', 'simulated_process_failure', 'simulated_status_pending_receipt'):
        item = cases.get(label, {})
        need(item.get('outcome') == 'REFUSED' and item.get('error_type') == 'NativeProbeRefusal' and
             type(item.get('error_message')) is str and bool(item['error_message']) and
             'detail' not in item,
             'refusal evidence contradictory or incomplete: ' + label)
    pre = cases.get('invalid_names_no_worker_dispatch', {})
    need(_int_range(pre.get('count'), 6, 1000) and pre.get('dispatch_count') == 0,
         'unsafe name dispatch was not excluded')

def _result(record_errors: list[str], source_errors: list[str], observed: dict,
            record_ok: bool, current_ok: bool) -> dict[str, Any]:
    return {
        'status': 'CURRENT_SOURCE_VERIFIED_LAB_ONLY' if current_ok else 'REJECTED',
        'record_self_consistent': bool(record_ok),
        'current_source_verified': bool(current_ok),
        'record_problems': record_errors,
        'source_problems': source_errors,
        'observed': observed,
        'trusted_os_evidence': False,
        'authorizes_any_effect': False,
        'formal_gate_approval': False,
        'independent_reviewer_status': 'NOT_EVALUATED_BY_THIS_TOOL',
        't1_ancestry_proven': False,
        'meaning': 'byte/context consistency only; NOT OS-origin authentication, T1 protection, or a Gate decision',
    }
