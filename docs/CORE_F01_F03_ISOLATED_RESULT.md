# CORE-NATIVE-BOUNDARY-01 — F01–F03 isolated result (Windows native)

Status: **ISOLATED PROOF-ONLY**. Production effect: none. SEC-001 / G2 / T1 remain RED/BLOCKED; P1 stays open.

## Why an isolated prototype

The recovered package (`research_imports/source_recovery_20261101/`) states in `README_START_HERE.md` that it contains **no** CORE-NATIVE-BOUNDARY-01 F01–F03 revision, and the official tree has no CORE entry sources. There is therefore no upstream patch to review. What follows is new prototype code under `labs/core_f01_f03_20261101/` (git-ignored), written to test the three behaviours against the real NT layer, never to claim integration.

## Run

| Field | Value |
|---|---|
| run_id | `20261101T044422Z_9fa9b7af` |
| generated (UTC) | 2026-11-01T04:44:22Z |
| host | Windows 10.0.22631 x64, Python 3.11.16 |
| source_version_sha256 | `52be814555a0b9caff7ce75291ac72e5e745dfbb6e5e8f28de9c19f5c8b188be` |
| binary_sha256 | `6d4730b4553dc7912b5e2988222c6605991b72b4046ff6214355d4386097a488` (ntdll.dll; the prototype itself has no compiled binary) |
| original_code_revision | `e7cbadb6ca791318ed06d9c8b995a82565e44a3e` (baseline commit) |
| patched_code_revision | `PROTOTYPE_UNTRACKED:c4b534f81a1844e4` (not committed, no upstream patch) |
| evidence | `docs/CORE_F01_F03_WINDOWS_EVIDENCE.json` |

Runner: `labs/core_f01_f03_20261101/run_native_tests.py`
(`e199347d…9983`), modules `winnt.py` (`c9f99edc…c75f0`), `names.py` (`6257e020…d851`), `classify.py` (`291c041a…f43d`), `pending.py` (`271ea874…3356`).

## Results

F01 — classification instead of guessing: **PASS**
- supported information class → `STATUS_SUCCESS`;
- nonexistent class `0xFF` → `0xC0000003 STATUS_INVALID_INFO_CLASS`, classified `API_UNAVAILABLE` with `api_available=false`;
- directory opened as a file → `0xC00000BA STATUS_FILE_IS_A_DIRECTORY`, classified `UNSUPPORTED` with `api_available=true`;
- read denied by an explicit ACE → `0xC0000022 STATUS_ACCESS_DENIED`, classified `PERMISSION_DENIED`; the deny ACE was removed afterwards and a re-open returned `STATUS_SUCCESS`.

F02 — validation strictly before dispatch: **PASS**
- 15 unsafe names refused with the expected rule (`..`, separators, `\??\` prefix, ADS, trailing dot, trailing space, `CON`, `nul.txt`, `LPT9`, NUL, 300-char overlong, lone surrogate, empty, control character);
- dispatch counter delta `0` for every refusal, lab directory entries unchanged, `syscall_dispatched=false`;
- positive control: a safe name did dispatch (`NtCreateFile` → `STATUS_SUCCESS`, counter delta 1), so "no dispatch" is not an artefact of a broken harness.

F03 — `STATUS_PENDING` discipline: **PASS**
- real pending: `NtReadFile` on an overlapped named pipe with no data returned `0x00000103 STATUS_PENDING` (`pending_source=NATIVE_NTREADFILE_NAMED_PIPE`, `barrier_reached=true`);
- while pending, `SUCCESS`, `REPAIR_STAGED` and a consumer call were all refused, `consumer_calls=0`;
- after the event signalled and the IOSB was read, status `STATUS_SUCCESS`, `io_status_information=18`;
- identity re-confirmation: same `file_id` and volume serial before/after (`file_id=281474977167206`, `volume_serial=385765411` for drive `E:`); a forged identity was rejected and `REPAIR_STAGED` refused.

Sentinel file hash is identical before and after the run; the prototype opens no database (`db_status_before_after=NOT_APPLICABLE_NO_DATABASE`).

## Observations worth carrying forward

1. A synchronous open needs `SYNCHRONIZE`; `GENERIC_READ` alone with `FILE_SYNCHRONOUS_IO_NONALERT` returns `0xC000000D`, which must not be misread as "denied" or "unsupported". This is the concrete false-positive shape F01 has to avoid.
2. `FILE_INTERNAL_INFORMATION.VolumeSerialNumber` read back as `0` on this host while `GetVolumeInformationW` returned `385765411`; identity comparison therefore uses the Win32 volume serial plus `IndexNumber`, and the struct field is recorded for transparency only.
3. `NtCreateFile` on a pipe path returns `0xC00000BE` when the NT path is built by naive UNC conversion; the NT form is `\??\pipe\<name>`. Recorded so the production layer does not repeat it.

## What is still missing

- **F04 (ACL before/after/restore)** is not implemented. The F01 deny-ACE probe captures an ACL change and its removal, but not the full F04 evidence set, so F04 remains `EVIDENCE_INCOMPLETE`.
- No production integration, no upstream patch, no independent reviewer sign-off yet, and no change to any gate.
