# CORE-NATIVE-BOUNDARY-01 — F01–F03 isolated result (Windows native)

Status: **ISOLATED PROOF-ONLY**. Production effect: none. SEC-001 / G2 / T1 remain RED/BLOCKED; P1 stays open.

Revision 2 — revised after independent review (2026-11-01). Changes are listed in
[Revision 2 corrections](#revision-2-corrections); no measured NTSTATUS value changed.

## Why an isolated prototype

The recovered package (`research_imports/source_recovery_20261101/`) states in `README_START_HERE.md` that it contains **no** CORE-NATIVE-BOUNDARY-01 F01–F03 revision, and the official tree has no CORE entry sources. There is therefore no upstream patch to review. What follows is new prototype code under `labs/core_f01_f03_20261101/` (git-ignored), written to test the three behaviours against the real NT layer, never to claim integration.

## Run

| Field | Value |
|---|---|
| run_id | `20261101T045414Z_ccbc84ed` |
| generated (UTC) | 2026-11-01T04:54:14Z |
| host | Windows 10.0.22631 x64, Python 3.11.16 |
| source_version_sha256 | `704aad7bec30e1e6dc28c25d325b52ea03cfc32d7d9e871532b284624f31fbb4` |
| binary_sha256 | `6d4730b4553dc7912b5e2988222c6605991b72b4046ff6214355d4386097a488` (ntdll.dll; the prototype itself has no compiled binary) |
| original_code_revision | `13eddca07793f29e294c1e1860fbf1010540d450` (HEAD at run time, evidence-record commit) |
| patched_code_revision | `PROTOTYPE_UNTRACKED:704aad7bec30e1e6` (first 16 hex of the content digest above; not committed, no upstream patch) |
| evidence | `docs/CORE_F01_F03_WINDOWS_EVIDENCE.json` |

Runner and modules are covered by `source_units` in the evidence JSON, which now
includes `run_native_tests.py` itself:

| Unit | SHA-256 prefix … suffix |
|---|---|
| `run_native_tests.py` | `22cd2d2e4a34a011…cb565d` |
| `corelab/__init__.py` | `308bff80597da23f…feb18e` |
| `corelab/classify.py` | `50d59c8a7c777b63…0648e8` |
| `corelab/names.py` | `6257e020513196ca…2ad851` |
| `corelab/pending.py` | `271ea874703604bb…2f3356` |
| `corelab/winnt.py` | `c9f99edc9d49a042…7c75f0` |

`source_version_sha256` is computed over that full list; a change to any assertion
in the runner changes the evidence hash.

## Results

F01 — classification instead of guessing: **PASS**
- supported information class → `STATUS_SUCCESS`;
- nonexistent class `0xFF` → `0xC0000003 STATUS_INVALID_INFO_CLASS`, classified `REQUEST_UNSUPPORTED` with `call_executed=true`, `entry_point_available=true`, `request_supported=false` — the call demonstrably ran, so it is neither "API missing" nor "denied";
- directory opened as a file → `0xC00000BA STATUS_FILE_IS_A_DIRECTORY`, classified `REQUEST_UNSUPPORTED` with `entry_point_available=true`, `request_supported=false`;
- read denied by an explicit ACE → `0xC0000022 STATUS_ACCESS_DENIED`, classified `PERMISSION_DENIED`; the deny ACE was removed afterwards and a re-open returned `STATUS_SUCCESS`.

F02 — validation strictly before dispatch: **PASS**
- 15 unsafe names refused with the expected rule (`..`, separators, `\??\` prefix, ADS, trailing dot, trailing space, `CON`, `nul.txt`, `LPT9`, NUL, 300-char overlong, lone surrogate, empty, control character);
- every aggregate is derived from the per-case records, not written as a constant: `precheck_result.refusal_cases=15`, `refusals_with_non_ok_precheck=15`, `refusals_with_zero_dispatch=15`, `app_refused.f02_refusals=15`, `syscall_dispatched.f02_refusals=0` (sum of measured per-case counter deltas);
- lab directory entries unchanged;
- positive control: a safe name did dispatch (`NtCreateFile` → `STATUS_SUCCESS`, counter delta 1), so "no dispatch" is not an artefact of a broken harness.

F03 — `STATUS_PENDING` discipline: **PASS**
- real pending: `NtReadFile` on an overlapped named pipe with no data returned `0x00000103 STATUS_PENDING` (`pending_source=NATIVE_NTREADFILE_NAMED_PIPE`, `barrier_reached=true`);
- while pending, `SUCCESS`, `REPAIR_STAGED` and a consumer call were all refused, `consumer_calls=0`;
- after the event signalled and the IOSB was read, status `STATUS_SUCCESS`, `io_status_information=18`;
- **identity scope**: the pending pipe operation itself does not confirm identity (`operation.identity_confirmed=false`; pipes have no `FILE_INTERNAL_INFORMATION` index). Identity re-confirmation is proved by a separate F03 test on real file handles: same `file_id=281474977167258` and `volume_serial=385765411` (drive `E:`) before and after, `identity_confirmed=true`; a forged identity was rejected (`mismatch_accepted=false`) and `REPAIR_STAGED` refused. Production use would have to confirm identity on the object actually being repaired, which the pipe case cannot do.

Sentinel file hash is identical before and after the run; the prototype opens no database (`db_status_before_after=NOT_APPLICABLE_NO_DATABASE`).

## Observations worth carrying forward

1. A synchronous open needs `SYNCHRONIZE`; `GENERIC_READ` alone with `FILE_SYNCHRONOUS_IO_NONALERT` returns `0xC000000D`, which must not be misread as "denied" or "unsupported". This is the concrete false-positive shape F01 has to avoid.
2. `FILE_INTERNAL_INFORMATION.VolumeSerialNumber` read back as `0` on this host while `GetVolumeInformationW` returned `385765411`; identity comparison therefore uses the Win32 volume serial plus `IndexNumber`, and the struct field is recorded for transparency only.
3. `NtCreateFile` on a pipe path returns `0xC00000BE` when the NT path is built by naive UNC conversion; the NT form is `\??\pipe\<name>`. Recorded so the production layer does not repeat it.
4. The evidence JSON now carries repo-relative paths only (`lab_root`, probe paths); no host-absolute root is committed.

## Revision 2 corrections

| Review finding | Correction |
|---|---|
| B-1 aggregate literals | `f02_refusals` counts cases with a non-`ok` precheck; `syscall_dispatched.f02_refusals` sums measured per-case deltas; `refusals_with_zero_dispatch` counted separately. |
| M-1 path-hash revision | `patched_code_revision` is derived from the content hashes of all source units, so it changes when code changes. |
| M-2 runner excluded from hash | `source_version_sha256` covers `run_native_tests.py` and every `corelab/*.py`, and the list is published in `source_units`. |
| M-5 `api_available` conflation | `Classification` now separates `call_executed`, `entry_point_available`, `request_supported`; `STATUS_INVALID_INFO_CLASS` is `REQUEST_UNSUPPORTED`, not `API_UNAVAILABLE`. Category `API_UNAVAILABLE` is reserved for `STATUS_NOT_IMPLEMENTED`. |
| M-6 identity overstatement | The F03 identity bullet states that the pending pipe operation has `identity_confirmed=false` and that confirmation comes from the separate file-handle test. |
| m-3 host-absolute paths | Evidence records repo-relative paths; `drive_letter` replaces the absolute drive root. |

## What is still missing

- **F04 (ACL before/after/restore)** is not implemented. The F01 deny-ACE probe captures an ACL change and its removal, but not the full F04 evidence set, so F04 remains `EVIDENCE_INCOMPLETE`.
- No production integration, no upstream patch, no independent reviewer sign-off of this revision yet, and no change to any gate. The earlier review verdict applies to the previous revision; a re-review of revision 2 is pending.
