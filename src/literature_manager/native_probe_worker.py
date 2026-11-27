"""Slice03-R1 Windows-only isolated native worker; synthetic read-only target.

This is NOT a T1 or path-rebind-safe object authority. Never consume this
stdout for deletion, replacement, SQLite state transitions or security Gates.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import sys

from .native_readonly_probe import _validate, _SCHEMA
from .native_boundary_contract import classify_native_ntstatus

_FILE_READ_ATTRIBUTES = 0x80
_SHARE_ALL = 0x7
_OPEN_EXISTING = 3
_OPEN_REPARSE = 0x00200000
_FILE_ATTRIBUTE_REPARSE = 0x400
_FILE_INTERNAL_INFORMATION = 6
_STATUS_PENDING = 0x00000103
_STATUS_SUCCESS = 0
_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF


class FILETIME(ctypes.Structure):
    _fields_ = [('low', ctypes.c_uint32), ('high', ctypes.c_uint32)]


class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ('attributes', ctypes.c_uint32), ('creation', FILETIME),
        ('access', FILETIME), ('write', FILETIME), ('volume', ctypes.c_uint32),
        ('size_high', ctypes.c_uint32), ('size_low', ctypes.c_uint32),
        ('links', ctypes.c_uint32), ('index_high', ctypes.c_uint32),
        ('index_low', ctypes.c_uint32),
    ]


class _IOSB_U(ctypes.Union):
    _fields_ = [('status', ctypes.c_uint32), ('ptr', ctypes.c_void_p)]


class IO_STATUS_BLOCK(ctypes.Structure):
    _anonymous_ = ('u',)
    _fields_ = [('u', _IOSB_U), ('information', ctypes.c_size_t)]


def _sha(path: Path) -> str:
    raw = path.read_bytes()
    raw.decode('utf-8', 'strict')
    if b'\r' in raw.replace(b'\r\n', b''):
        raise ValueError('unexpected source line endings')
    return hashlib.sha256(raw.replace(b'\r\n', b'\n')).hexdigest()


def _provenance() -> dict:
    # __file__ when invoked via runpy (-c bootstrap) resolves to reviewed src.
    worker = Path(__file__).resolve(strict=True)
    probe = worker.with_name('native_readonly_probe.py').resolve(strict=True)
    contract = worker.with_name('native_boundary_contract.py').resolve(strict=True)
    return dict(
        pid=os.getpid(), python_executable=sys.executable,
        worker_path=str(worker), worker_sha256=_sha(worker),
        probe_sha256=_sha(probe), contract_sha256=_sha(contract),
        isolated=bool(sys.flags.isolated), no_site=bool(sys.flags.no_site),
    )


def _file_information(k, handle):
    info = BY_HANDLE_FILE_INFORMATION()
    if not k.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise OSError(ctypes.get_last_error(), 'GetFileInformationByHandle failed')
    return (int(info.volume), (int(info.index_high) << 32) | int(info.index_low),
            bool(info.attributes & _FILE_ATTRIBUTE_REPARSE))


def _receipt(**fields) -> dict:
    result = dict(
        schema=_SCHEMA, category=None, native_status_domain=None,
        ntstatus=None, native_call_attempted=False, file_id=None,
        volume_serial=None, same_handle_identity_stable=False,
        iosb_ntstatus=None, iosb_information=None,
        native_internal_index=None, win32_error=None,
        provenance=_provenance(),
    )
    result.update(fields)
    return result


def _probe(lab: str) -> dict:
    lab = _validate(lab, 'probe.txt')
    if sys.platform != 'win32':
        raise RuntimeError('Windows-only')
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    nt = ctypes.WinDLL('ntdll', use_last_error=True)
    k.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    k.GetFileAttributesW.restype = ctypes.c_uint32
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, ctypes.c_uint32, ctypes.c_uint32,
                              ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                              ctypes.c_void_p]
    k.CreateFileW.restype = ctypes.c_void_p
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    k.CloseHandle.restype = wintypes.BOOL
    k.GetFileInformationByHandle.argtypes = [ctypes.c_void_p, ctypes.POINTER(BY_HANDLE_FILE_INFORMATION)]
    k.GetFileInformationByHandle.restype = wintypes.BOOL
    nt.NtQueryInformationFile.argtypes = [ctypes.c_void_p, ctypes.POINTER(IO_STATUS_BLOCK),
                                         ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
    nt.NtQueryInformationFile.restype = ctypes.c_uint32
    # Best-effort lexical/direct-component checks, NOT an anchored path proof.
    root = lab[:2] + r'\_test'
    for path in (root, lab):
        flags = k.GetFileAttributesW(path)
        if flags == _INVALID_FILE_ATTRIBUTES or flags & _FILE_ATTRIBUTE_REPARSE:
            raise RuntimeError('synthetic directory missing or reparse point')
    path = lab + r'\probe.txt'
    flags = k.GetFileAttributesW(path)
    if flags == _INVALID_FILE_ATTRIBUTES or flags & _FILE_ATTRIBUTE_REPARSE:
        raise RuntimeError('synthetic file missing or reparse point')
    handle = k.CreateFileW(path, _FILE_READ_ATTRIBUTES, _SHARE_ALL, None,
                           _OPEN_EXISTING, _OPEN_REPARSE, None)
    invalid = ctypes.c_void_p(-1).value
    if not handle or handle == invalid:
        err = int(ctypes.get_last_error())
        if err <= 0:
            raise RuntimeError('no valid Win32 open error code')
        return _receipt(category='WIN32_OPEN_FAILED', native_status_domain='WIN32',
                        win32_error=err)
    try:
        before = _file_information(k, handle)
        if before[2] or before[1] == 0:
            raise RuntimeError('invalid or reparse object')
        iosb = IO_STATUS_BLOCK()
        file_index = ctypes.c_uint64(0)
        status = int(nt.NtQueryInformationFile(
            handle, ctypes.byref(iosb), ctypes.byref(file_index),
            ctypes.sizeof(file_index), _FILE_INTERNAL_INFORMATION,
        )) & 0xFFFFFFFF
        if status == _STATUS_PENDING:
            os._exit(5)  # parent will refuse a nonzero worker exit
        after = _file_information(k, handle)
        if after[2] or before != after:
            raise RuntimeError('same-handle identity not stable')
        category = classify_native_ntstatus(
            status, call_executed=True, entry_point_available=True).value
        if category == 'SUCCESS':
            if (int(iosb.status) != _STATUS_SUCCESS or int(iosb.information) != 8
                    or int(file_index.value) != before[1]):
                raise RuntimeError('native success disagrees with IOSB or FileId')
            return _receipt(
                category='SUCCESS', native_status_domain='NTSTATUS',
                ntstatus=f'0x{status:08X}', native_call_attempted=True,
                file_id=before[1], volume_serial=before[0],
                same_handle_identity_stable=True,
                iosb_ntstatus=f'0x{int(iosb.status):08X}',
                iosb_information=int(iosb.information),
                native_internal_index=int(file_index.value),
            )
        # A non-success NT query cannot authorize using IOSB or file_index.
        return _receipt(
            category=category, native_status_domain='NTSTATUS',
            ntstatus=f'0x{status:08X}', native_call_attempted=True,
            file_id=before[1], volume_serial=before[0],
            same_handle_identity_stable=True,
        )
    finally:
        k.CloseHandle(handle)


def main() -> int:
    if len(sys.argv) != 2:
        return 2
    try:
        result = _probe(sys.argv[1])
    except Exception as e:
        print(json.dumps(dict(schema=_SCHEMA,
                              error_type=type(e).__name__,
                              category='NATIVE_FAILURE', native_call_attempted=False)))
        return 3
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
