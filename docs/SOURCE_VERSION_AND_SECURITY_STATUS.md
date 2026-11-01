# Source version and security status

Baseline source version: `0.1.0-baseline` (official tree) — recovered prototypes are **not** part of it.

## 1. Provenance of the recovered assets

Package: `research_imports/source_recovery_20261101/` — 171 files, all verified against `SHA256_MANIFEST.csv` (`tools/verify_source_recovery.py`).
Five source archives are recorded in `SOURCE_PROVENANCE.json`; **two are present locally**, three are referenced but absent.

| Group | Files | Recovered | Original ZIP (SHA-256 prefix) | Local ZIP |
|---|---|---|---|---|
| P1_PDF_01 | 101 | 101 | `9b72de34…` | absent |
| P1_TXN_02_REV1 | 16 | 16 | `03509778…` | absent |
| SEC001_STAGING_RR01_RR04 | 29 | 29 | `c5bb05bb…` | present, hash matches |
| PORT_SRC_FEASIBILITY | 11 | 11 | `ccc88419…` | bundled in the recovery candidate ZIP `233d6cb2…` |
| B3_RC6_FROZEN | 11 | 11 | `ba7c0493…` | absent |

The three absent archives mean provenance for those groups rests on the recorded hash plus the verified extraction, not on a re-hashable local archive.

## 2. Security status (unchanged by this baseline)

| Item | Status |
|---|---|
| P1 | OPEN, `P1_closed=false` |
| P2 | `P2_authorized=false`, `BLOCKED_B2` |
| REVIEW-SEC001-03 (staging/recovery state-commit race) | **RED / BLOCKED** |
| G2-SAFE-REPLACE | BLOCKED |
| G2-TOCTOU-001 | BLOCKED |
| SEC-001 / P1-TMP-03 | BLOCKED |
| T1 (same-account trust) | NOT_PROVEN |
| G1 (PDF exact-case rasterizer + reviewer signoff) | REVIEW_REQUIRED |
| PORT-04 manual IME / mouse / keyboard | NOT_RUN |
| SRC-05 real full-text permission | NOT_PROVEN |
| CORE-NATIVE-BOUNDARY-01 F01–F03 | isolated implementation, Windows-native evidence only — never production |

`REPAIR_STAGED` is a pending state, never `SUCCESS`.

## 3. What the official baseline contains

- `src/literature_manager/` — version marker and a deny-list gate for delete, overwrite, replace, ancestor rename, archive move, staging, staged repair, full-text download and index writes. `require_capability()` raises `CapabilityDisabled` before any I/O; there is no implementation behind the names.
- `tests/` — proves every destructive capability is denied.
- `tools/verify_source_recovery.py` — read-only verifier for the recovery manifest and locally available ZIPs.
- Docs.

The baseline therefore cannot delete, overwrite, archive, stage or download anything. That is intentional: enabling any of it needs a signed gate plus an independently reviewed revision.

## 4. Isolated research assets (untracked)

`research_imports/source_recovery_20261101/isolated_source_candidates/` keeps five prototype groups and is git-ignored:

| Group | Acceptance boundary |
|---|---|
| P1_PDF_01 | synthetic fixtures only; G1 not signed |
| P1_TXN_02_REV1 | isolated transaction prototype; not a safe replacement |
| SEC001_STAGING_RR01_RR04 | contains the RED state-commit race; no production delete/overwrite |
| PORT_SRC_FEASIBILITY | PORT manual items NOT_RUN; SRC has no real-source permission |
| B3_RC6_FROZEN | synthetic proof-obligation oracle only |

## 5. Ticket mapping

| Ticket | Baseline relevance |
|---|---|
| P0-AUD-01 / P0-ARCH-02 / P0-ACPT-03 | COMPLETE_P0, historical record only |
| P1-PDF-01 | validator prototype excluded; G1 still REVIEW_REQUIRED |
| P1-TXN-02 | transaction prototype excluded; BLOCKED |
| P1-TMP-03 | SEC-001 lab excluded; BLOCKED |
| P1-PORT-04 | feasibility probes excluded; manual items NOT_RUN |
| P1-SRC-05 | mock-only client; rights incomplete |
| CORE-NATIVE-BOUNDARY-01 | see `docs/CORE_F01_F03_ISOLATED_RESULT.md` |
| P2-* and later | not started, `p2_entry_permitted=NO` |

## 6. Rules that stay in force

1. No real PDF, literature library, historical DOI or production configuration is modified.
2. The original ZIPs and historical failure evidence are kept.
3. Research prototypes are never described as integrated product code.
4. `REPAIR_STAGED` never equals `SUCCESS`.
5. SEC-001 / G2 / T1 blocks are not lifted by a commit.
6. No P2 lab and no formal P2 ticket is opened.
