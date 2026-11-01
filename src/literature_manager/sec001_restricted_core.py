"""SEC-001 adapter: refuse destructive capabilities until trusted native proof.

This is a deliberately *non-effecting* integration slice. Historical stage
status is a snapshot, not a VerifiedCandidateLease. No OS or DB writes occur.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class SecurityBlocked(PermissionError):
    """Destructive action is blocked by an unsatisfied security gate."""


class Gate(str, Enum):
    SEC001 = 'REVIEW-SEC001-03'
    SAFE_REPLACE = 'G2-SAFE-REPLACE'
    TOCTOU = 'G2-TOCTOU-001'
    T1 = 'T1'


@dataclass(frozen=True)
class SecurityGateSnapshot:
    sec001: str = 'RED_BLOCKED'
    safe_replace: str = 'BLOCKED'
    toctou: str = 'BLOCKED'
    t1: str = 'NOT_PROVEN'

    @property
    def destructive_ready(self) -> bool:
        # Even a later gate snapshot with all PASS cannot bypass OS proof and
        # review by calling this old interface: this adapter NEVER enables it.
        return False


@dataclass(frozen=True)
class StageSnapshot:
    stage_id: str
    persisted_state: str
    content_sha256: str | None = None
    file_id: str | None = None


@dataclass(frozen=True)
class StageObservation:
    stage_id: str
    classification: str
    reason: str
    authorizes_any_effect: bool = False


def observe_stage(snapshot: StageSnapshot) -> StageObservation:
    """SEC-001 race mitigation: no stage snapshot can confer capability.

    Historical REPAIR_STAGED can become stale after the verification handles
    close. A snapshot MUST NOT be used as a lease or permission token.
    """
    if not isinstance(snapshot, StageSnapshot):
        raise SecurityBlocked('SEC001_INVALID_STAGE_SNAPSHOT')
    if snapshot.persisted_state == 'REPAIR_STAGED':
        return StageObservation(snapshot.stage_id, 'REVIEW_ONLY', 'STALE_SNAPSHOT_POSSIBLE')
    return StageObservation(snapshot.stage_id, 'REVIEW_ONLY', 'NO_VERIFIED_NATIVE_LEASE')


def require_destructive_capability(operation: str, *, gates: SecurityGateSnapshot | None = None) -> None:
    """Common choke point: no path-API fallback and no destructive syscall."""
    _ = gates
    if not isinstance(operation, str) or not operation:
        raise SecurityBlocked('SEC001_INVALID_OPERATION')
    raise SecurityBlocked('SEC001_NATIVE_PROOF_MISSING:' + operation)


def secure_replace(*args: object, **kwargs: object) -> None:
    require_destructive_capability('replace')


def secure_delete(*args: object, **kwargs: object) -> None:
    require_destructive_capability('delete')


def commit_repair_staged(*args: object, **kwargs: object) -> None:
    require_destructive_capability('commit_repair_staged')


def export_archival_success(*args: object, **kwargs: object) -> None:
    require_destructive_capability('export_archival_success')
