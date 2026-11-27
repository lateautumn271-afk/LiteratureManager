"""Destructive-capability gate for the official baseline.

The policy is a **fail-closed allow-list**: only the small set of read-only
capabilities in :data:`ALLOWED_CAPABILITIES` is enabled. Everything else --
including every name in :data:`DENIED_CAPABILITIES`, every unknown name, and
every non-string value -- is refused by :func:`require_capability`.

Names are compared after :func:`normalize_capability` (strip, case-fold, `-`
and spaces to `_`), so ``"DELETE_FILE"``, ``"Delete File"`` and
``"delete_file "`` are all the same denied capability. An earlier revision used
a case-sensitive deny-list, which meant an unknown spelling silently passed.

Lifting an entry requires a signed gate decision (SEC-001, G2-SAFE-REPLACE,
G2-TOCTOU-001, T1) plus a new source revision reviewed independently. Nothing in
this module opens a file.
"""
from __future__ import annotations

from typing import Final

#: The only capabilities this baseline enables. Keep this list read-only.
ALLOWED_CAPABILITIES: Final[frozenset[str]] = frozenset({"read_metadata"})

#: Policy identifier recorded in docs/evidence so a change is visible.
CAPABILITY_POLICY: Final[str] = "FAIL_CLOSED_ALLOWLIST_ONLY"

DENIED_CAPABILITIES: Final[frozenset[str]] = frozenset(
    {
        "delete_file",
        "delete_tree",
        "overwrite_file",
        "replace_file",
        "rename_ancestor",
        "archive_move",
        "stage_candidate",
        "commit_staged_repair",
        "download_fulltext",
        "write_library_index",
    }
)

#: Gate that must be signed before each capability may even be implemented.
CAPABILITY_GATES: Final[dict[str, str]] = {
    "delete_file": "SEC-001",
    "delete_tree": "SEC-001",
    "overwrite_file": "G2-SAFE-REPLACE",
    "replace_file": "G2-SAFE-REPLACE",
    "rename_ancestor": "G2-TOCTOU-001",
    "archive_move": "G2-SAFE-REPLACE",
    "stage_candidate": "SEC-001",
    "commit_staged_repair": "SEC-001",
    "download_fulltext": "SRC-05",
    "write_library_index": "P2-FOUND-01",
}


class CapabilityDisabled(RuntimeError):
    """Raised when a caller requests a capability this baseline does not allow."""


def normalize_capability(capability: object) -> str | None:
    """Return the canonical name, or ``None`` when the value is not a string."""
    if not isinstance(capability, str):
        return None
    return capability.strip().casefold().replace("-", "_").replace(" ", "_")


def is_enabled(capability: object) -> bool:
    """Return True only for an explicitly allowed capability name."""
    return normalize_capability(capability) in ALLOWED_CAPABILITIES


def require_capability(capability: object) -> None:
    """Return for allow-listed names; raise :class:`CapabilityDisabled` otherwise."""
    name = normalize_capability(capability)
    if name in ALLOWED_CAPABILITIES:
        return
    gate = CAPABILITY_GATES.get(name or "", "NOT_REGISTERED")
    shown = capability if isinstance(capability, str) else repr(capability)
    raise CapabilityDisabled(
        f"capability {shown!r} is not allowed in {__name__} "
        f"(policy {CAPABILITY_POLICY}, gate {gate}); "
        "this baseline performs no user-file mutation"
    )


def inspect_core_read_only(kind: object, evidence: object):
    """Official allow-listed CORE diagnostic entrypoint (NO native or DB I/O).

    Only the existing ``read_metadata`` capability is used. Caller-provided
    NTSTATUS, event, byte and identity flags are *claims*, never trusted OS
    receipts. The returned diagnostic never grants a lease, stage promotion,
    destructive permission or SUCCESS export. Unsupported kinds fail closed.

    This is integration of a NON-AUTHORIZING path, not integration of the
    Windows native backend or remediation of the historical SEC-001 race.
    """
    require_capability("read_metadata")
    from .core_readonly_facade import inspect_read_only_claim
    return inspect_read_only_claim(kind, evidence)


def inspect_core_native_synthetic_read_only(lab_dir: object, leaf: object = "probe.txt"):
    """Slice03 Windows native diagnostic on a fresh synthetic lab only.

    Runs under the existing ``read_metadata`` gate; refuses all effect and
    security authorization even if a real NT query returns STATUS_SUCCESS.
    On non-Windows systems the call refuses without any native dispatch.
    """
    require_capability("read_metadata")
    from .native_readonly_probe import probe_synthetic_readonly
    return probe_synthetic_readonly(lab_dir, leaf)
