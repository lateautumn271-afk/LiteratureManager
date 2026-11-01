# LiteratureManager

Local-first literature manager for Windows. **Status: P1 OPEN — not a production build.**

This repository currently holds a **minimal, security-neutral project skeleton plus documentation**. It deliberately contains no delete, overwrite, archive, staging, download or library-mutation capability: the gate is a fail-closed allow-list (`read_metadata` only), and every other path is still blocked by SEC-001 / G2 / T1 review gates.

## What is here

| Path | Content |
|---|---|
| `src/literature_manager/` | package marker, version, fail-closed capability allow-list |
| `tests/` | 7 stdlib tests: policy, name normalisation, every destructive capability refused |
| `tools/verify_source_recovery.py` | offline verifier for the recovered-source hash manifest (fails on tampered archives) |
| `docs/SOURCE_VERSION_AND_SECURITY_STATUS.md` | source version, provenance, and security status in one page |
| `docs/BASELINE_RECORD.md` | commit IDs, file list, SHA-256, revision history and ticket mapping |
| `docs/CORE_F01_F03_ISOLATED_RESULT.md` | isolated CORE F01–F03 Windows-native result (proof-only) |
| `docs/REVIEWER_RESPONSE.md` | disposition of the independent review findings |

## What is deliberately NOT here

- Recovered prototypes (PDF validator, transaction staging, SEC-001 temporary-file lab, PORT/SRC feasibility probes, B3 RC6 oracle). They live untracked under `research_imports/source_recovery_20261101/` and are **isolated research assets**, not product code.
- The CORE F01–F03 native prototype: untracked under `labs/core_f01_f03_20261101/`, proof-only, no production effect.
- Real PDFs, literature libraries, historical DOIs, databases, download results and production configuration.
- Any capability that deletes, overwrites, archives or replaces a user file.

## Run

```powershell
python -m unittest discover -s tests -t . -v
python tools/verify_source_recovery.py
```

No third-party runtime or test dependency is required (standard library only). The verifier exits `2` when the untracked recovery package is absent (e.g. a clean archive of this repository).

## Security gates (unchanged by this baseline)

`P1_closed=false`, `P2_authorized=false`, `REVIEW-SEC001-03=RED_BLOCKED`, `G2-SAFE-REPLACE=BLOCKED`, `G2-TOCTOU-001=BLOCKED`, `T1=NOT_PROVEN`, `G1=REVIEW_REQUIRED`, `CORE-F04=EVIDENCE_INCOMPLETE`.

A `REPAIR_STAGED` state is never `SUCCESS`. See `docs/SOURCE_VERSION_AND_SECURITY_STATUS.md`.
