"""Dual PDF validation: technical rendering gate + bibliographic identity gate."""

from .gate import ValidationOutcome, validate_candidate
from .identity import WorkTarget, classify_identity
from .pdf_tech import VALIDATOR_VERSION, ValidationBackendUnavailable, validate_pdf_technical

__all__ = [
    "ValidationOutcome", "validate_candidate", "WorkTarget", "classify_identity",
    "VALIDATOR_VERSION", "ValidationBackendUnavailable", "validate_pdf_technical",
]
