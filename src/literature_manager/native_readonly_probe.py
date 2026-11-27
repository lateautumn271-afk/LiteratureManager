"""Slice03-R1: strictly nonauthorizing Windows-native read-only diagnostic.

This service accepts only the explicit E:\\_test synthetic lab name. The file
system lineage is not anchored with directory handles; never use the outcome
as a T1 proof, trusted lease, SEC-001 action, or formal Gate approval.

The child runs in isolated Python mode, with reviewed source import path pinned
and the known Worker + contract bytes verified. This addresses module-shadow
loading, not same-account modifications of the interpreter/source at runtime.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import ntpath
import os
from pathlib import Path
import re
import subprocess
import sys

from .native_boundary_contract import (
    BoundaryRefusal, NativeOutcome, classify_native_ntstatus, validate_native_leaf,
)

_LAB_PATTERN = re.compile(r'^E:\\_test\\LM_CORE03_SYNTH_[0-9a-f]{32}$', re.I)
_ALLOWED_LEAF = 'probe.txt'
_SCHEMA = 'LM-CORE03-NATIVE-OBS-R1'
_WORKER_SHA256 = '6ac36a9c12843879ea867452a7f59aea8ebc9a2704b68030efb27eb2fb82df8f'
_CONTRACT_SHA256 = 'eca04276b4f54f997307c39d80bf968bf243572a8f1956ea3908c0bf93a78353'
_BOOTSTRAP = (
    'import sys,runpy\n'
    'source=sys.argv[1]\n'
    'lab=sys.argv[2]\n'
    'sys.path.insert(0,source)\n'
    'sys.argv=["native_probe_worker",lab]\n'
    'runpy.run_module("literature_manager.native_probe_worker",run_name="__main__")\n'
)


class NativeProbeRefusal(ValueError):
    """Controlled diagnostic refusal, never a file-system success claim."""


@dataclass(frozen=True)
class NativeReadOnlyObservation:
    category: str
    ntstatus: str | None
    native_status_domain: str
    native_call_attempted: bool
    file_id: int | None
    volume_serial: int | None
    same_handle_identity_stable: bool
    worker_exit_code: int
    iosb_ntstatus: str | None = None
    iosb_information: int | None = None
    native_internal_index: int | None = None
    win32_error: int | None = None
    worker_pid: int | None = None
    worker_source_sha256: str | None = None
    probe_source_sha256: str | None = None
    contract_source_sha256: str | None = None
    worker_path: str | None = None
    python_executable: str | None = None

    # These are deliberately NOT dataclass fields, constructor parameters, or
    # capability tokens. Python objects are not security authorities.
    @property
    def authorizes_any_effect(self) -> bool:
        return False

    @property
    def trusted_os_evidence(self) -> bool:
        return False

    @property
    def formal_gate_approval(self) -> bool:
        return False


def _validate(lab_dir: object, leaf: object) -> str:
    validate_native_leaf(leaf)
    if leaf != _ALLOWED_LEAF:
        raise NativeProbeRefusal('only synthetic probe.txt is accepted')
    if type(lab_dir) is not str or not _LAB_PATTERN.fullmatch(lab_dir):
        raise NativeProbeRefusal('only E:/_test/LM_CORE03_SYNTH_<32hex> is allowed')
    if ntpath.normpath(lab_dir) != lab_dir or lab_dir.endswith('\\'):
        raise NativeProbeRefusal('noncanonical synthetic lab')
    return lab_dir


def _paths() -> dict[str, Path]:
    pkg = Path(__file__).resolve(strict=True)
    root = pkg.parents[1]
    return dict(
        probe=pkg,
        worker=pkg.with_name('native_probe_worker.py').resolve(strict=True),
        contract=pkg.with_name('native_boundary_contract.py').resolve(strict=True),
        source_root=root,
    )


def _sha(path: Path) -> str:
    raw = path.read_bytes()
    raw.decode('utf-8', 'strict')
    if b'\r' in raw.replace(b'\r\n', b''):
        raise NativeProbeRefusal('unexpected source line endings')
    return hashlib.sha256(raw.replace(b'\r\n', b'\n')).hexdigest()


def _reviewed_sources() -> dict:
    paths = _paths()
    if paths['worker'].parent != paths['probe'].parent or paths['contract'].parent != paths['probe'].parent:
        raise NativeProbeRefusal('reviewed package layout mismatch')
    hashes = {name: _sha(paths[name]) for name in ('probe', 'worker', 'contract')}
    if hashes['worker'] != _WORKER_SHA256 or hashes['contract'] != _CONTRACT_SHA256:
        raise NativeProbeRefusal('worker or boundary source not equal to reviewed bytes')
    return dict(paths=paths, hashes=hashes)


@dataclass(frozen=True)
class _WorkerRun:
    returncode: int
    stdout: str
    stderr: str
    pid: int


def _invoke_worker(lab_dir: str) -> _WorkerRun:
    review = _reviewed_sources()
    root = review['paths']['source_root']
    env = os.environ.copy()
    for name in ('PYTHONPATH', 'PYTHONHOME', 'PYTHONUSERBASE', 'PYTHONSTARTUP'):
        env.pop(name, None)
    # -I: isolated (no CWD/PYTHONPATH/user site); -S: no site.py/.pth;
    # -B: do not write bytecode. The *only* explicit import root is source_root.
    cmd = [sys.executable, '-I', '-S', '-B', '-c', _BOOTSTRAP, str(root), lab_dir]
    with subprocess.Popen(cmd, cwd=str(root), env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, encoding='utf-8', errors='replace') as child:
        try:
            stdout, stderr = child.communicate(timeout=10)
        except subprocess.TimeoutExpired as exc:
            child.kill()
            child.communicate()
            raise NativeProbeRefusal('native worker exceeded time budget') from exc
        return _WorkerRun(child.returncode, stdout, stderr, child.pid)


def _valid_sha(value: object) -> bool:
    return type(value) is str and re.fullmatch('[0-9a-f]{64}', value) is not None


def _required_provenance(r: dict, child: _WorkerRun, review: dict) -> None:
    provenance = r.get('provenance')
    if type(provenance) is not dict or set(provenance) != {
        'pid', 'python_executable', 'worker_path', 'worker_sha256',
        'probe_sha256', 'contract_sha256', 'isolated', 'no_site',
    }:
        raise NativeProbeRefusal('missing or malformed child-source provenance')
    if type(child.pid) is not int or child.pid <= 0 or type(provenance['pid']) is not int or provenance['pid'] != child.pid:
        raise NativeProbeRefusal('native child PID mismatch')
    if provenance['isolated'] is not True or provenance['no_site'] is not True:
        raise NativeProbeRefusal('child was not launched with isolated interpreter flags')
    if (type(provenance['python_executable']) is not str
            or os.path.normcase(os.path.abspath(provenance['python_executable']))
            != os.path.normcase(os.path.abspath(sys.executable))):
        raise NativeProbeRefusal('unrecognized Python interpreter path')
    if (type(provenance['worker_path']) is not str or
        os.path.normcase(os.path.abspath(provenance['worker_path'])) !=
        os.path.normcase(str(review['paths']['worker']))):
        raise NativeProbeRefusal('worker resolved outside reviewed package')
    for name in ('worker', 'probe', 'contract'):
        actual = provenance[f'{name}_sha256']
        if not _valid_sha(actual) or actual != review['hashes'][name]:
            raise NativeProbeRefusal('child source digest mismatch')
    # Re-read afterwards: detects ordinary source drift during the process;
    # it does NOT establish a same-user adversarial race-proof trust boundary.
    if any(_sha(review['paths'][name]) != review['hashes'][name]
           for name in ('worker', 'probe', 'contract')):
        raise NativeProbeRefusal('source changed during native observation')


def _validate_receipt(r: object, child: _WorkerRun, review: dict) -> None:
    if type(r) is not dict or r.get('schema') != _SCHEMA:
        raise NativeProbeRefusal('unknown worker receipt schema')
    expected = {
        'schema', 'category', 'native_status_domain', 'native_call_attempted',
        'ntstatus', 'file_id', 'volume_serial', 'same_handle_identity_stable',
        'iosb_ntstatus', 'iosb_information', 'native_internal_index',
        'win32_error', 'provenance',
    }
    if set(r) != expected:
        raise NativeProbeRefusal('incomplete or unexpected worker fields')
    _required_provenance(r, child, review)
    attempted = r['native_call_attempted']
    stable = r['same_handle_identity_stable']
    if type(attempted) is not bool or type(stable) is not bool:
        raise NativeProbeRefusal('invalid dispatch or identity flag')
    category = r['category']
    if type(category) is not str:
        raise NativeProbeRefusal('invalid outcome category')
    if category == 'WIN32_OPEN_FAILED':
        if (attempted or stable or r['native_status_domain'] != 'WIN32'
                or r['ntstatus'] is not None or r['file_id'] is not None
                or r['volume_serial'] is not None or r['iosb_ntstatus'] is not None
                or r['iosb_information'] is not None or r['native_internal_index'] is not None
                or type(r['win32_error']) is not int or not 1 <= r['win32_error'] <= 0xFFFFFFFF):
            raise NativeProbeRefusal('incoherent Win32 open failure')
        return
    if (not attempted or not stable or r['native_status_domain'] != 'NTSTATUS'
            or r['win32_error'] is not None):
        raise NativeProbeRefusal('non-Win32 result without native dispatch')
    status = r['ntstatus']
    if type(status) is not str or not re.fullmatch(r'0x[0-9A-F]{8}', status):
        raise NativeProbeRefusal('noncanonical native status')
    code = int(status, 16)
    if code == 0x103:
        raise NativeProbeRefusal('STATUS_PENDING is never final evidence')
    try:
        expected_category = classify_native_ntstatus(code, call_executed=True,
                                                     entry_point_available=True).value
    except BoundaryRefusal as exc:
        raise NativeProbeRefusal('invalid NTSTATUS result') from exc
    if category != expected_category or category not in {
        NativeOutcome.SUCCESS.value, NativeOutcome.REQUEST_UNSUPPORTED.value,
        NativeOutcome.PERMISSION_DENIED.value, NativeOutcome.API_UNAVAILABLE.value,
        NativeOutcome.NATIVE_FAILURE.value, NativeOutcome.NONFINAL_INFORMATIONAL.value,
    }:
        raise NativeProbeRefusal('native category contradicts returned NTSTATUS')
    if type(r['file_id']) is not int or r['file_id'] <= 0 or type(r['volume_serial']) is not int or not 0 <= r['volume_serial'] <= 0xFFFFFFFF:
        raise NativeProbeRefusal('invalid same-handle file identity')
    if category == 'SUCCESS':
        if (not stable or r['iosb_ntstatus'] != '0x00000000'
                or type(r['iosb_information']) is not int or r['iosb_information'] != 8
                or type(r['native_internal_index']) is not int
                or r['native_internal_index'] != r['file_id']):
            raise NativeProbeRefusal('incoherent successful native observation')
    else:
        # NT failed or returned nonfinal status: the IOSB and output buffer
        # are not trustworthy completion evidence, and MUST be absent.
        if (r['iosb_ntstatus'] is not None or r['iosb_information'] is not None
                or r['native_internal_index'] is not None):
            raise NativeProbeRefusal('failed native call provided completion evidence')


def probe_synthetic_readonly(lab_dir: object, leaf: object = 'probe.txt') -> NativeReadOnlyObservation:
    """Read-only synthetic NT query, NEVER a lease or safe-replace authority."""
    from .capabilities import require_capability
    require_capability('read_metadata')  # protect direct helper in ordinary use
    lab = _validate(lab_dir, leaf)
    if sys.platform != 'win32':
        raise NativeProbeRefusal('Windows-only native diagnostic; NOT_RUN here')
    try:
        review = _reviewed_sources()
        child = _invoke_worker(lab)
    except (OSError, subprocess.TimeoutExpired, NativeProbeRefusal) as exc:
        raise NativeProbeRefusal('native worker could not complete safely') from exc
    if child.returncode != 0 or len(child.stdout) > 16384:
        raise NativeProbeRefusal('native worker exited unsuccessfully or produced oversized receipt')
    try:
        r = json.loads(child.stdout)
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        raise NativeProbeRefusal('malformed native worker receipt') from exc
    _validate_receipt(r, child, review)
    return NativeReadOnlyObservation(
        category=r['category'], ntstatus=r['ntstatus'],
        native_status_domain=r['native_status_domain'],
        native_call_attempted=r['native_call_attempted'],
        file_id=r['file_id'], volume_serial=r['volume_serial'],
        same_handle_identity_stable=r['same_handle_identity_stable'],
        worker_exit_code=child.returncode,
        iosb_ntstatus=r['iosb_ntstatus'],
        iosb_information=r['iosb_information'],
        native_internal_index=r['native_internal_index'],
        win32_error=r['win32_error'],
        worker_pid=r['provenance']['pid'],
        worker_source_sha256=r['provenance']['worker_sha256'],
        probe_source_sha256=r['provenance']['probe_sha256'],
        contract_source_sha256=r['provenance']['contract_sha256'],
        worker_path=r['provenance']['worker_path'],
        python_executable=r['provenance']['python_executable'],
    )
