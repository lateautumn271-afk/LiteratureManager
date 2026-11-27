# CORE-SLICE04-READONLY-INTEGRATION

**Ticket status:** IMPLEMENTED_CANDIDATE / WINDOWS_AND_INDEPENDENT_REVIEW_PENDING. No change to P1/P2 phase authorization.

## Actual integration

Existing `capabilities.inspect_core_native_synthetic_read_only` from accepted Slice03 R1 remains unchanged. It permits only read-only T0 synthetic objects. This Slice04 adds a separate **read-only evidence verification implementation** (`slice04_evidence_chain.py` and `tools/verify_slice04_evidence.py`). It never issues native syscalls, writes indexes, performs staging, deletes, replaces, downloads full text, or grants capabilities. Evidence receipts are not leases or Windows-authenticated security tokens.

## V3-R01 / V3-R02 closure *candidate*

- Missing `--repo`, nonexistent repository, invalid Git root, missing source, mismatched raw/canonical source SHA-256, mismatched evidence source unit, changed HEAD, or mismatched evidence root returns `REJECTED`, `current_source_verified=false`, exit code 2.
- Collector and **both** JSON manifests must be supplied as explicit paths. Manifest file bytes and exact source keys are checked against pins in the implementation. Reference inputs are consistently laid out under `tests/fixtures/slice04/`.
- `record_self_consistent=true` alone never yields PASS; only verified current source plus record can produce `CURRENT_SOURCE_VERIFIED_LAB_ONLY` / exit 0. This is byte/context consistency **only**, not independent OS attestation.
- Strict raw SHA-256 comparison for the four V3 evidence sources means CRLF-only drift is not represented as an identical **executed** source. Canonical SHA pins alone cannot authenticate the older evidence.
- Existing restrictive capability policy is unchanged; no edits to R1 Worker, native probe, or prior user evidence.

## Known limits

T1 same-account adversaries can modify unprotected source/runtime or race verification, and Git/SHA comparisons cannot prevent TOCTOU. The record or validator cannot establish live ancestry pinning, Windows kernel event origin, `STATUS_PENDING` native completion, SEC001 race remediation, or production rights. All Gate outcomes remain unchanged without independent acceptance.
