# LiteratureManager

Local-first literature manager for Windows. **Status: P1 OPEN — not a production build.**

This repository currently holds a **minimal, security-neutral project skeleton plus documentation**. It deliberately contains no delete, overwrite, archive, staging, download or library-mutation capability: every such path is still blocked by SEC-001 / G2 / T1 review gates.

## What is here

| Path | Content |
|---|---|
| `src/literature_manager/` | package marker, version, capability gate (destructive capabilities hard-disabled) |
| `tests/` | smoke test proving the gate refuses every destructive capability |
| `tools/verify_source_recovery.py` | offline verifier for the recovered-source hash manifest |
| `docs/SOURCE_VERSION_AND_SECURITY_STATUS.md` | source version, provenance, and security status in one page |
| `docs/BASELINE_RECORD.md` | initial commit ID, file list, SHA-256 and ticket mapping |

## What is deliberately NOT here

- Recovered prototypes (PDF validator, transaction staging, SEC-001 temporary-file lab, PORT/SRC feasibility probes, B3 RC6 oracle). They live untracked under `research_imports/source_recovery_20261101/` and are **isolated research assets**, not product code.
- Real PDFs, literature libraries, historical DOIs, databases, download results and production configuration.
- Any capability that deletes, overwrites, archives or replaces a user file.

## Run

```powershell
python -m unittest discover -s tests -t . -v
python tools/verify_source_recovery.py
```

No third-party runtime or test dependency is required (standard library only).

## Security gates (unchanged by this baseline)

`P1_closed=false`, `P2_authorized=false`, `REVIEW-SEC001-03=RED_BLOCKED`, `G2-SAFE-REPLACE=BLOCKED`, `G2-TOCTOU-001=BLOCKED`, `T1=NOT_PROVEN`.

A `REPAIR_STAGED` state is never `SUCCESS`. See `docs/SOURCE_VERSION_AND_SECURITY_STATUS.md`.
