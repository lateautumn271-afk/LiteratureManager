"""CORE-NATIVE-BOUNDARY-01: non-destructive, fail-closed contract layer.

INTEGRATION CANDIDATE ONLY. The module does not call the Windows NT API, open
paths, issue leases, attest OS identity, or authorize any destructive effect.
Native measurements remain necessary before accepting any security claim.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re


STATUS_SUCCESS = 0x00000000
STATUS_PENDING = 0x00000103
STATUS_NOT_IMPLEMENTED = 0xC0000002
STATUS_INVALID_INFO_CLASS = 0xC0000003
STATUS_ACCESS_DENIED = 0xC0000022
STATUS_FILE_IS_A_DIRECTORY = 0xC00000BA


class BoundaryRefusal(ValueError):
    """A controlled pre-syscall refusal, not a native Windows status."""


class NativeOutcome(str, Enum):
    SUCCESS = 'SUCCESS'
    PENDING = 'PENDING'
    API_UNAVAILABLE = 'API_UNAVAILABLE'
    REQUEST_UNSUPPORTED = 'REQUEST_UNSUPPORTED'
    PERMISSION_DENIED = 'PERMISSION_DENIED'
    NATIVE_FAILURE = 'NATIVE_FAILURE'
    NONFINAL_INFORMATIONAL = 'NONFINAL_INFORMATIONAL'


def normalize_ntstatus(value: int) -> int:
    if type(value) is not int or value < -(1 << 31) or value > 0xFFFFFFFF:
        raise BoundaryRefusal('invalid NTSTATUS value or domain')
    return value & 0xFFFFFFFF


def classify_native_ntstatus(value: int, *, call_executed: bool, entry_point_available: bool) -> NativeOutcome:
    """F01: do not conflate API absence, unsupported requests, and denial.

    Only an attested caller may supply call_executed and entry_point_available;
    these booleans themselves are not OS evidence. Unknown statuses fail closed.
    """
    if type(call_executed) is not bool or type(entry_point_available) is not bool:
        raise BoundaryRefusal('invalid provenance flags')
    status = normalize_ntstatus(value)
    if not entry_point_available:
        if call_executed:
            raise BoundaryRefusal('cannot execute unavailable entry point')
        return NativeOutcome.API_UNAVAILABLE
    if not call_executed:
        raise BoundaryRefusal('status without a native call receipt')
    if status == STATUS_SUCCESS:
        return NativeOutcome.SUCCESS
    if status == STATUS_PENDING:
        return NativeOutcome.PENDING
    if status == STATUS_NOT_IMPLEMENTED:
        return NativeOutcome.API_UNAVAILABLE
    if status in (STATUS_INVALID_INFO_CLASS, STATUS_FILE_IS_A_DIRECTORY):
        return NativeOutcome.REQUEST_UNSUPPORTED
    if status == STATUS_ACCESS_DENIED:
        return NativeOutcome.PERMISSION_DENIED
    # NT_SUCCESS includes informational codes, but those are not final SUCCESS.
    if status < 0x80000000:
        return NativeOutcome.NONFINAL_INFORMATIONAL
    return NativeOutcome.NATIVE_FAILURE


_RESERVED = re.compile(r'^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?$', re.I)


def validate_native_leaf(name: str, *, max_utf16_units: int = 255) -> bytes:
    """F02: validate one Windows path component before *any* native dispatch.

    Returns raw UTF-16LE bytes for the caller's native UNICODE_STRING builder.
    The caller must separately query the actual FS per-volume maximum and
    validate RootDirectory HANDLE identity. Do not use absolute path fallback.
    """
    if not isinstance(name, str):
        raise BoundaryRefusal('leaf name must be text')
    if name in ('', '.', '..'):
        raise BoundaryRefusal('empty or dot component')
    if any(c in name for c in '/\\:\x00<>"|?*'):
        raise BoundaryRefusal('separator, ADS, or NUL in leaf')
    if name.endswith((' ', '.')):
        raise BoundaryRefusal('trailing space or dot')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise BoundaryRefusal('control character in leaf')
    if _RESERVED.fullmatch(name):
        raise BoundaryRefusal('Windows device name')
    if type(max_utf16_units) is not int or not (1 <= max_utf16_units <= 255):
        raise BoundaryRefusal('invalid maximum native leaf units')
    try:
        raw = name.encode('utf-16-le', errors='strict')
    except UnicodeEncodeError as exc:
        raise BoundaryRefusal('invalid UTF-16 surrogate') from exc
    units = len(raw) // 2
    if units > max_utf16_units:
        raise BoundaryRefusal('native leaf exceeds UTF-16 limit')
    return raw


@dataclass(frozen=True)
class NativeCompletionReceipt:
    """Caller-supplied *untrusted* receipt structure; not an OS attestation."""
    call_id: str
    pending_observed: bool
    native_status_domain: str
    first_ntstatus: int
    final_ntstatus: int | None
    iosb_ntstatus: int | None
    iosb_information: int | None
    event_signaled: bool
    identity_confirmed_on_consumed_object: bool
    bytes_read_from_verified_handle: int | None


class CompletionResult(str, Enum):
    NOT_FINAL = 'NOT_FINAL'
    VERIFIED_READ_ONLY = 'VERIFIED_READ_ONLY'


def resolve_pending_read_only(receipt: NativeCompletionReceipt) -> CompletionResult:
    """F03: prohibit PENDING -> SUCCESS from an unconfirmed or stale IOSB.

    A verified read-only result never authorizes REPAIR_STAGED, SUCCESS export,
    deletion or replacement; this module is not a Trusted Collector.
    """
    if not isinstance(receipt, NativeCompletionReceipt):
        raise BoundaryRefusal('missing completion receipt')
    if not isinstance(receipt.call_id, str) or not receipt.call_id.strip():
        raise BoundaryRefusal('missing native call ID')
    if receipt.native_status_domain != 'NTSTATUS':
        raise BoundaryRefusal('invalid native status domain')
    if type(receipt.pending_observed) is not bool or type(receipt.event_signaled) is not bool:
        raise BoundaryRefusal('invalid pending/event flags')
    if type(receipt.identity_confirmed_on_consumed_object) is not bool:
        raise BoundaryRefusal('invalid identity proof flag')
    if normalize_ntstatus(receipt.first_ntstatus) != STATUS_PENDING or not receipt.pending_observed:
        raise BoundaryRefusal('not an observed STATUS_PENDING operation')
    if not receipt.event_signaled:
        return CompletionResult.NOT_FINAL
    if receipt.final_ntstatus is None or receipt.iosb_ntstatus is None:
        return CompletionResult.NOT_FINAL
    if (normalize_ntstatus(receipt.final_ntstatus) != STATUS_SUCCESS or
        normalize_ntstatus(receipt.iosb_ntstatus) != STATUS_SUCCESS):
        raise BoundaryRefusal('native operation did not complete successfully')
    if not receipt.identity_confirmed_on_consumed_object:
        raise BoundaryRefusal('consumed object identity not confirmed')
    if (type(receipt.iosb_information) is not int or receipt.iosb_information < 0 or
        type(receipt.bytes_read_from_verified_handle) is not int or
        receipt.bytes_read_from_verified_handle < 0 or
        receipt.bytes_read_from_verified_handle != receipt.iosb_information):
        raise BoundaryRefusal('verified consumption bytes do not match IOSB')
    return CompletionResult.VERIFIED_READ_ONLY
