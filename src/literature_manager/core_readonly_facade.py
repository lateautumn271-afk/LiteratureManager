"""CORE Slice02: diagnostic-only facade for the official baseline.

Every input (including native status and identity claims) is untrusted.
No OS call, path resolution, database action, lease or user-file mutation.
Results deliberately cannot be promoted to security authorizations.
"""
from __future__ import annotations

from dataclasses import dataclass

from .native_boundary_contract import (
    NativeCompletionReceipt, classify_native_ntstatus,
    resolve_pending_read_only, validate_native_leaf,
)
from .sec001_restricted_core import StageSnapshot, observe_stage


class DiagnosticRefusal(ValueError):
    """Unsupported or malformed diagnostic request: no implicit dispatch."""


@dataclass(frozen=True)
class NativeStatusClaim:
    """Untrusted caller assertion; never a trusted native event receipt."""
    ntstatus: int
    call_executed: bool
    entry_point_available: bool


@dataclass(frozen=True)
class ReadOnlyCoreDiagnostic:
    kind: str
    outcome: str
    detail: str
    authorizes_any_effect: bool = False
    trusted_os_evidence: bool = False
    formal_gate_approval: bool = False


def inspect_read_only_claim(kind: object, evidence: object) -> ReadOnlyCoreDiagnostic:
    """Only called behind capabilities.inspect_core_read_only's allow-list.

    Do not expose this helper as a trusted collector or as an action dispatcher.
    The result has three constant-false authorization fields, regardless of
    apparently positive native or stage input.
    """
    if type(kind) is not str:
        raise DiagnosticRefusal('diagnostic kind must be a string')
    if kind == 'stage':
        if not isinstance(evidence, StageSnapshot):
            raise DiagnosticRefusal('expected StageSnapshot')
        stage = observe_stage(evidence)
        return ReadOnlyCoreDiagnostic('stage', stage.classification, stage.reason)
    if kind == 'leaf':
        if not isinstance(evidence, str):
            raise DiagnosticRefusal('expected leaf text')
        encoded = validate_native_leaf(evidence)
        return ReadOnlyCoreDiagnostic(
            'leaf', 'PRECHECK_ACCEPTED_NOT_DISPATCHED',
            'utf16_units=' + str(len(encoded) // 2) + '; per_volume_limit_unverified'
        )
    if kind == 'ntstatus':
        if not isinstance(evidence, NativeStatusClaim):
            raise DiagnosticRefusal('expected NativeStatusClaim')
        classification = classify_native_ntstatus(
            evidence.ntstatus, call_executed=evidence.call_executed,
            entry_point_available=evidence.entry_point_available,
        )
        return ReadOnlyCoreDiagnostic(
            'ntstatus', 'CALLER_CLAIM_' + classification.value,
            'status is supplied by caller, no native receipt observed',
        )
    if kind == 'pending':
        if not isinstance(evidence, NativeCompletionReceipt):
            raise DiagnosticRefusal('expected NativeCompletionReceipt')
        outcome = resolve_pending_read_only(evidence)
        return ReadOnlyCoreDiagnostic(
            'pending', 'CALLER_CLAIM_' + outcome.value,
            'IOSB/event/identity are untrusted caller claims',
        )
    raise DiagnosticRefusal('unsupported diagnostic kind: fail closed')
