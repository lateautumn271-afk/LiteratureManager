"""Archive: naming, two-phase plans, atomic commits, dedup and recovery."""

from .archiver import (
    ArchiveError, apply_plan, archive_verified, copy_verified_across_libraries,
    import_manual_pdf, plan_dedup, reconcile_incomplete_operations,
    replace_corrupted_pdf,
)
from .naming import DEFAULT_TEMPLATE, Naming, NamingError, build_name, classify_directory
from .planner import PlanError, apply_plan as apply_plan_file, build_plan, plan_organize

__all__ = [
    "ArchiveError", "apply_plan", "archive_verified", "copy_verified_across_libraries",
    "import_manual_pdf", "plan_dedup", "reconcile_incomplete_operations",
    "replace_corrupted_pdf", "DEFAULT_TEMPLATE", "Naming", "NamingError",
    "build_name", "classify_directory", "PlanError", "apply_plan_file",
    "build_plan", "plan_organize",
]
