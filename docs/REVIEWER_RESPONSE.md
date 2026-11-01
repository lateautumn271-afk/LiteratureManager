# Response to the independent review (baseline + CORE F01–F03)

Review input: `labs/review/BASELINE_AND_CORE_F01_F03_REVIEW.md` (untracked, 2026-11-01),
verdict `ACCEPT_WITH_BLOCKERS`, 1 BLOCKER · 6 MAJOR · 6 MINOR · 3 INFO, reviewed
HEAD `13eddca`.

Disposition: the code baseline `e7cbadb` stands unchanged as history; the evidence
record `13eddca` is superseded by `6c05247` (revision 2). No measured NTSTATUS
value changed between revisions; what changed is how results are aggregated,
hashed, classified and described.

## Findings and disposition

| ID | Severity | Finding | Disposition | Where |
|---|---|---|---|---|
| B-1 | BLOCKER | `f02_refusals` literals (`0`, `len(cases)`) instead of measurement | FIXED: aggregates computed from per-case records; `refusals_with_zero_dispatch` and `refusals_with_non_ok_precheck` counted separately; `syscall_dispatched.f02_refusals` is the sum of measured deltas | `labs/.../run_native_tests.py` |
| M-1 | MAJOR | `patched_code_revision` was a directory-path hash (constant) | FIXED: derived from content hashes of every source unit | same |
| M-2 | MAJOR | `source_version_sha256` excluded the runner holding the assertions | FIXED: covers `run_native_tests.py` + all `corelab/*.py`, published as `source_units` | same |
| M-3 | MAJOR | ZIP hash mismatch recorded as a note; verifier still `OK` exit 0 | FIXED: mismatch is a failure (exit 1); unsafe and duplicate manifest paths also fail; absent archives remain counted gaps. Verified with a deliberately corrupted archive: `FAILED with 1 problem(s)`, exit 1; file removed afterwards | `tools/verify_source_recovery.py` |
| M-4 | MAJOR | Deny-list was fail-open and case-sensitive; a test enshrined it | FIXED: `FAIL_CLOSED_ALLOWLIST_ONLY` (only `read_metadata`); names normalised; unknown/non-string refused; tests inverted to assert refusal | `capabilities.py`, `tests/test_baseline_capability_gate.py` |
| M-5 | MAJOR | An executed call (`STATUS_INVALID_INFO_CLASS`) was recorded as `api_available=false` | FIXED: `call_executed` / `entry_point_available` / `request_supported` separated; category `REQUEST_UNSUPPORTED`; `API_UNAVAILABLE` reserved for `STATUS_NOT_IMPLEMENTED` | `corelab/classify.py`, docs |
| M-6 | MAJOR | F03 identity bullet implied the pending operation confirmed identity | FIXED: doc states `operation.identity_confirmed=false` for the pipe case; confirmation comes from the separate file-handle test (`identity_confirmed=true`) | `docs/CORE_F01_F03_ISOLATED_RESULT.md` |
| m-1 | MINOR | Archive counts contradicted the verifier | FIXED: one present-and-matching, one bundled inside the recovery candidate ZIP, three absent | `docs/SOURCE_VERSION_AND_SECURITY_STATUS.md` |
| m-2 | MINOR | "171 files" vs per-group sum 168 | FIXED: 171 = 168 candidate files + 3 package-level files | same |
| m-3 | MINOR | Six host-absolute paths in the tracked evidence JSON | FIXED: repo-relative paths; `drive_letter` only; `icacls` output redacted to `<repo>`; scan of all tracked files for `E:\__Matters__` now returns zero | runner + evidence |
| (self) | MINOR | `.gitignore` allowed PDFs under `docs/fixtures/` | FIXED: allow-rule removed; no PDF is trackable without a reviewed `.gitignore` change | `.gitignore` |
| I-1…I-3 | INFO | observations on chain of custody, archive contents, cross-host portability | ACKNOWLEDGED, unchanged: they are outside what this repo can evidence | residual risks below |

## What the review's confirmations still hold for revision 2

- The 9-file source baseline is unchanged except for the gate, its tests, the
  verifier and `.gitignore`; `README.md`, `pyproject.toml` and `__init__.py` are
  byte-identical to `e7cbadb`.
- No PDF, database, secret or log is tracked; the ZIPs, `research_imports/` and
  `labs/` remain ignored.
- The F01/F02/F03 native results reproduce value-for-value across three
  independent runs (`…044422Z_9fa9b7af`, `…045226Z_077e55b9`, `…045414Z_ccbc84ed`);
  only run id, timestamp, HEAD and inode-derived `file_id` change.
- Gate statement unchanged: `P1_closed=false`, `P2_authorized=false`,
  `REVIEW-SEC001-03=RED_BLOCKED`, G2 both BLOCKED, `T1=NOT_PROVEN`,
  `G1=REVIEW_REQUIRED`, F04 `EVIDENCE_INCOMPLETE`.

## Residual risks / NOT_CHECKED (revision 2)

1. ZIP contents are not audited beyond hashes; four provenance archives are not
   present locally and cannot be re-hashed.
2. The 171 manifest rows are self-consistent, not independently sourced.
3. The evidence JSON has no signature or transparency log; chain of custody is
   the git history alone.
4. NTSTATUS mappings, struct layout and device-name normalisation are proven on
   this host (Windows 10.0.22631 x64, Python 3.11.16) only.
5. F04 ACL before/after/restore is not implemented; F01's deny-ACE probe is not
   a substitute.
6. Revision 2 has not itself been re-reviewed by an independent reviewer.

## Verification commands (revision 2)

```
python -m unittest discover -s tests -t . -v     # 7 tests, OK
python tools/verify_source_recovery.py           # 171/171, 1/5, OK, exit 0
python labs/core_f01_f03_20261101/run_native_tests.py   # F01/F02/F03 true, exit 0
```
