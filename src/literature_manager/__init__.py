"""LiteratureManager package marker.

This baseline exposes no file-mutating capability. See ``capabilities`` for the
explicit deny-list that keeps destructive operations unreachable until the
SEC-001 / G2 / T1 gates are signed off.
"""

__version__ = "0.1.0-baseline"
__status__ = "P1_OPEN_NOT_PRODUCTION"
__all__ = ["__version__", "__status__"]
