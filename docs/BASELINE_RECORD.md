# Baseline record

## Commits

| Commit | Short | Content |
|---|---|---|
| 1 (source baseline) | `e7cbadb` | 9 files: skeleton, capability gate, tests, verifier, docs |
| 2 (this record) | see `git log -1` | adds this file, the CORE F01–F03 result and its evidence JSON |

Full ID of the source baseline: `e7cbadb6ca791318ed06d9c8b995a82565e44a3e`.

## Files in the baseline commit (SHA-256 of the committed content)

| Path | SHA-256 | Ticket |
|---|---|---|
| `.gitignore` | `7bf73d579a31d079325afe3aafa1f07ee3adb7b58b8f4b805eb9b93fec3d40cf` | P0-ARCH-02 (repo hygiene) |
| `README.md` | `fb328d7c8964bafc6ad8d2d6c68a0a5d6e93c2b9227e44de148712227bd07df8` | P0-ARCH-02 |
| `pyproject.toml` | `aa1cd5d901442dd2204934767b6ecfdbf7bb590f5d27f2b3d310a06d4b72aaf9` | P0-ARCH-02 |
| `src/literature_manager/__init__.py` | `c65b8da24a5b0ceb5027a150508801c43e7288052e633119429a4ff577b71681` | P0-ARCH-02 |
| `src/literature_manager/capabilities.py` | `b46a3720d77b5c48c832ca5bd32206d2a39ebf81d5f16e68be7dfbf364acccab` | SEC-001 / G2 / T1 (negative control) |
| `tests/__init__.py` | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` (empty) | P0-ACPT-03 |
| `tests/test_baseline_capability_gate.py` | `5bfba697c32207aa33e030a6c7c970c6e4ae6978cb4808a3329c60b2c99b5360` | SEC-001 / G2 / T1 |
| `tools/verify_source_recovery.py` | `0f3d6e80114d95f63bb933ac5f053ea3fd6cb34a35a4dce6259030ce40363f22` | P0-AUD-01 |
| `docs/SOURCE_VERSION_AND_SECURITY_STATUS.md` | `da52e8feeef8aeea90d6b64331eff050255bbbd01665eed53f82aa98162739d8` | P0-ARCH-02 / P0-AUD-01 |

## Verification at baseline time

| Check | Result |
|---|---|
| Recovery manifest | 171/171 files match, 0 missing (`tools/verify_source_recovery.py`) |
| Source archives | 1/5 present locally with matching hash (SEC001 staging); PORT/SRC is bundled inside the recovery candidate ZIP; three archives absent from this host |
| Baseline tests | 4/4 pass (`python -m unittest discover -s tests -t . -v`) |
| Secret scan of staged content | no hits except the `.gitignore` deny-list words |
| Tracked binaries / real PDFs / DBs | none |

## Deliberately excluded from the baseline

`research_imports/` (171 recovered files + five prototype groups), both root ZIPs, `labs/` (CORE F01–F03 prototype and its runtime), and every generated log or cache. These remain on disk, untouched, as isolated research assets — see `docs/SOURCE_VERSION_AND_SECURITY_STATUS.md` §4.

## Ticket mapping (P1)

| Ticket | Baseline state |
|---|---|
| P0-AUD-01 / P0-ARCH-02 / P0-ACPT-03 | COMPLETE_P0 (historical); repo hygiene and audit tooling refreshed here |
| P1-PDF-01 | validator prototype excluded; G1 REVIEW_REQUIRED |
| P1-TXN-02 | transaction prototype excluded; BLOCKED |
| P1-TMP-03 | SEC-001 lab excluded; BLOCKED |
| P1-PORT-04 | feasibility probes excluded; manual IME/mouse/keyboard NOT_RUN |
| P1-SRC-05 | mock-only client; no real full-text permission |
| CORE-NATIVE-BOUNDARY-01 | F01–F03 isolated PASS; F04 EVIDENCE_INCOMPLETE; no production effect |
| P2-* and later | not started; `p2_entry_permitted=NO` |

## Gate statement

`P1_closed=false`, `P2_authorized=false`, `REVIEW-SEC001-03=RED_BLOCKED`, `G2-SAFE-REPLACE=BLOCKED`, `G2-TOCTOU-001=BLOCKED`, `T1=NOT_PROVEN`. A commit cannot lift these.
