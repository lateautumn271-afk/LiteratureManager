# Baseline record

## Commits

| Commit | Short | Content |
|---|---|---|
| 1 (source baseline) | `e7cbadb` | 9 files: skeleton, capability gate, tests, verifier, docs |
| 2 (evidence record) | `13eddca` | adds this file, the CORE F01–F03 result and its evidence JSON |
| 3 (revision 2) | `6c05247` | corrects the independent-review findings B-1, M-1…M-6, m-1…m-3 |
| 4 (record update) | `0d48ce7` | records commit 3's ID, corrects `original_code_revision`, adds the reviewer response |
| 5 (re-review) | `be1c87b` | README accuracy, F03 `file_id`, N-1…N-7 dispositions |
| 6 (this record) | see `git log --oneline` | replaces the hash table with committed-blob hashes |

Full ID of the source baseline: `e7cbadb6ca791318ed06d9c8b995a82565e44a3e`.
Full ID of the evidence record: `13eddca07793f29e294c1e1860fbf1010540d450`.

## Files in the baseline commit (SHA-256 of the content committed in `e7cbadb`)

Historical: these are the hashes as committed in commit 1. Revision 2 changed four of
these files (`.gitignore`, `capabilities.py`, the test module, the verifier) and
`SOURCE_VERSION_AND_SECURITY_STATUS.md`; the current hashes are in the next section.

| Path | SHA-256 (commit 1) | Ticket |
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

## Revision 2 — review corrections (commit 3)

Trigger: independent review of `13eddca` returned `ACCEPT_WITH_BLOCKERS`
(1 BLOCKER, 6 MAJOR, 6 MINOR, 3 INFO). Disposition of every finding:

| Finding | Change | File |
|---|---|---|
| B-1 aggregate literals | `f02_refusals` counts cases whose precheck is not ok; `syscall_dispatched.f02_refusals` sums measured per-case deltas; zero-dispatch cases and refusal cases counted separately | `labs/core_f01_f03_20261101/run_native_tests.py` (lab, untracked) |
| M-1 path-hash revision | `patched_code_revision` derived from source content hashes | same |
| M-2 runner outside hash | `source_version_sha256` covers the runner and every `corelab/*.py`, list published as `source_units` | same |
| M-3 tampered ZIP passes | archive hash mismatch is a `problem` (exit 1); unsafe/duplicate manifest paths fail too; absent archives stay `note`s | `tools/verify_source_recovery.py` |
| M-4 fail-open deny-list | replaced by `FAIL_CLOSED_ALLOWLIST_ONLY`: only `read_metadata` allowed, names normalised (case/space/hyphen folded), unknown names and non-strings refused | `src/literature_manager/capabilities.py`, `tests/test_baseline_capability_gate.py` |
| M-5 `api_available` conflation | `call_executed` / `entry_point_available` / `request_supported` separated; `STATUS_INVALID_INFO_CLASS` is `REQUEST_UNSUPPORTED` | `labs/.../corelab/classify.py`, docs |
| M-6 F03 identity overstated | doc states the pending pipe operation has `identity_confirmed=false`; confirmation comes from the separate file-handle test | `docs/CORE_F01_F03_ISOLATED_RESULT.md` |
| m-1 archive counts | "one present-and-matching, one bundled in the recovery candidate ZIP, three absent" | `docs/SOURCE_VERSION_AND_SECURITY_STATUS.md` |
| m-2 171 vs 168 | 171 = 168 candidate files + 3 package-level files | same |
| m-3 host-absolute paths | evidence records repo-relative paths; `drive_letter` only | runner + evidence JSON |
| (self-found) PDF allow-rule | removed `!docs/fixtures/**`; no PDF can be tracked without a reviewed `.gitignore` change | `.gitignore` |

## Committed blob hashes (table taken at commit `be1c87b`, still valid at HEAD `f124afe`)

These are SHA-256 values of the **git blobs** stored in the commit, i.e. after the
repository's own LF normalisation, so they do not depend on the worktree's CRLF
setting. Reproduce any row with:

```powershell
git cat-file blob HEAD:<path> | Out-File -Encoding Byte tmp.bin   # or: git show HEAD:<path>
Get-FileHash tmp.bin -Algorithm SHA256
```

| Path | SHA-256 (committed blob) |
|---|---|
| `.gitignore` | `b7bf781a28a31d223e75bdfe65ad014805d29fff523fdf02ef4c10deb25bb06` |
| `README.md` | `cd9a12ada45cdf4706ecfda5437e4e6c682d01320b54614a8b982c500798b37f` |
| `docs/CORE_F01_F03_ISOLATED_RESULT.md` | `f6f09a9484d5ea57d70b6d3ae40429daff3db55804eb8da92dc7ed31dfb96dce` |
| `docs/CORE_F01_F03_WINDOWS_EVIDENCE.json` | `d83d4821143c94bffc0b47375ea2983e2d6b474da9566b1877f3d98a36c60c65` |
| `docs/REVIEWER_RESPONSE.md` | `4d5d272695abf8f938042339c4d95d6385750e02ce7db415cacad8f0f73a2b93` |
| `docs/SOURCE_VERSION_AND_SECURITY_STATUS.md` | `f5ac011e7846379a3079a9cfb86c74c483ece563aaa22196772262ea71d87af7` |
| `pyproject.toml` | `aa1cd5d901442dd2204934767b6ecfdbf7bb590f5d27f2b3d310a06d4b72aaf9` |
| `src/literature_manager/__init__.py` | `c65b8da24a5b0ceb5027a150508801c43e7288052e633119429a4ff577b71681` |
| `src/literature_manager/capabilities.py` | `f473f6276777cbdedebebf975d35b3e2f6399b78ecdbd5d1f1f25c9bb4c3813c` |
| `tests/__init__.py` | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` (empty) |
| `tests/test_baseline_capability_gate.py` | `bb6aa3f969a7a80c3094c720d02dae1e7adb54c0971b731e6197c20cdbb9d274` |
| `tools/verify_source_recovery.py` | `1b23e069cebf4737cf68bf8fedb3cda191676c5afa15523fed3334f599cd3324` |

`docs/BASELINE_RECORD.md` (this file) cannot list its own blob hash; commit 6
changes only this file, so every row above remains valid at `be1c87b` and at
commit 6. Query this file with `git cat-file blob HEAD:docs/BASELINE_RECORD.md`.

## Verification at baseline time

| Check | Result |
|---|---|
| Recovery manifest | 171/171 files match, 0 missing (`tools/verify_source_recovery.py`) |
| Source archives | 1/5 present locally with matching hash (SEC001 staging); PORT/SRC ships inside the recovery candidate ZIP; three archives absent from this host; a tampered local archive makes the verifier fail (probed: exit 1) |
| Baseline tests | 4/4 pass at commit 1; 7/7 pass at revision 2 (`python -m unittest discover -s tests -t . -v`) |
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
