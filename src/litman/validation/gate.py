"""Dual-gate coordinator with sha256 + validator-version caching (§6.3)."""

from __future__ import annotations

from dataclasses import dataclass

from .identity import IdentityResult, WorkTarget, classify_identity
from .pdf_tech import VALIDATOR_VERSION, TechResult, sha256_of, validate_pdf_technical

PASSING = ("MATCHED_BY_DOI", "MATCHED_BY_COMPOSITE_EVIDENCE")
HARD_FAIL = ("INVALID_PDF", "ENCRYPTED")


@dataclass
class ValidationOutcome:
    decision: str
    passed: bool
    tech: TechResult
    identity: IdentityResult
    cached: bool = False

    def as_dict(self) -> dict:
        return {"decision": self.decision, "passed": self.passed, "cached": self.cached,
                "tech": self.tech.as_dict(), "identity": self.identity.as_dict()}


def _decide(tech: TechResult, identity: IdentityResult) -> tuple:
    if tech.status in HARD_FAIL:
        return False, "INVALID_PDF"
    if tech.status == "SUSPICIOUS_CONTENT":
        return False, "NEED_REVIEW"
    if identity.method in ("CONFLICT", "INSUFFICIENT_EVIDENCE"):
        return False, "NEED_REVIEW"
    if tech.status == "OK" and identity.method in PASSING:
        return True, "VERIFIED"
    return False, "NEED_REVIEW"


def validate_candidate(pdf_path, target: WorkTarget, *, db=None, job_item_id: int | None = None,
                       work_id: int | None = None, validator_version: str = VALIDATOR_VERSION,
                       backend=None) -> ValidationOutcome:
    """Run both gates, cache the technical half by (sha256, validator_version)."""
    sha = sha256_of(pdf_path)
    tech = None
    cached = False

    if db is not None:
        row = db.get_validation_cache(sha, validator_version)
        if row is not None:
            tech = TechResult(status=row["status"], page_count=row["page_count"],
                              has_text_layer=bool(row["has_text_layer"]),
                              is_image_scan=bool(row["is_image_scan"]),
                              anomalies=list(row["anomalies"]), metadata=dict(row["metadata"]),
                              text_sample=row["text_sample"], sha256=sha,
                              validator_version=validator_version, backend="cache")
            cached = True

    if tech is None:
        tech = validate_pdf_technical(pdf_path, backend=backend)
        tech.sha256 = sha
        tech.validator_version = validator_version
        if db is not None:
            db.put_validation_cache(sha256=sha, validator_version=validator_version,
                                    status=tech.status, page_count=tech.page_count,
                                    has_text_layer=tech.has_text_layer,
                                    is_image_scan=tech.is_image_scan,
                                    anomalies=tech.anomalies, metadata=tech.metadata,
                                    text_sample=tech.text_sample)

    identity = classify_identity(tech.metadata, tech.text_sample, target,
                                 page_count=tech.page_count,
                                 has_text_layer=tech.has_text_layer)
    passed, decision = _decide(tech, identity)

    if db is not None:
        db.record_identity_evidence(work_id, identity.method, identity.evidence)
        if job_item_id is not None:
            if decision == "VERIFIED":
                db.update_item_stage(job_item_id, "VERIFIED", state="VERIFIED")
            elif decision == "INVALID_PDF":
                db.update_item_stage(job_item_id, "INVALID_PDF", state="FAILED",
                                     error_code=tech.status)
            else:
                db.update_item_stage(job_item_id, "NEED_REVIEW",
                                     error_code=identity.method)

    return ValidationOutcome(decision=decision, passed=passed, tech=tech,
                             identity=identity, cached=cached)
