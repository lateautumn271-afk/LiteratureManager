"""Destructive-capability gate for the official baseline.

Every capability that could delete, overwrite, archive, rename or stage a user
file is listed here as permanently denied in this baseline version. Callers
must go through :func:`require_capability`, which raises instead of proceeding.

The deny-list is intentionally data, not policy code: lifting an entry requires
a signed gate decision (SEC-001, G2-SAFE-REPLACE, G2-TOCTOU-001, T1) plus a new
source revision reviewed independently. Nothing in this module opens a file.
"""
from __future__ import annotations

from typing import Final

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
    """Raised when a caller requests a capability denied in this baseline."""


def is_enabled(capability: str) -> bool:
    """Return True only for capabilities that are safe in this baseline."""
    return capability not in DENIED_CAPABILITIES


def require_capability(capability: str) -> None:
    """Raise :class:`CapabilityDisabled` for every denied capability."""
    if capability in DENIED_CAPABILITIES:
        gate = CAPABILITY_GATES.get(capability, "UNMAPPED")
        raise CapabilityDisabled(
            f"capability {capability!r} is disabled in {__name__} (requires gate {gate}); "
            "this baseline performs no user-file mutation"
        )
