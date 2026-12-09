---
name: campus-literature-download
description: Two-pass, publisher-grouped campus-network PDF download for LiteratureManager — low-friction publishers first, human-likely publishers second, up to six gated tabs, polite pacing, zero CAPTCHA/login bypass, one consolidated [LM_ATTENTION] report at the end of Pass 1.
version: 3.2.0
license: internal
targets: [codebuddy, codex, claude]
---

# Campus Literature Download (portable)

This skill turns an "unresolved" manifest exported by **LiteratureManager** into PDFs that
sit in a staging folder, ready for the GUI's *批量校验归档* button. It is the Stage-3
bridge: the app plans and validates, this skill fetches, the app archives.

Everything below is **portable**: no absolute paths, no machine-specific folders. All
locations come from environment variables that the desktop app already injects into the
embedded terminal, so the same instructions work in a repo checkout, in `dist/`, and on a
portable USB root.

## Runtime contract (read this first)

| Variable | Meaning | Fallback when unset |
| --- | --- | --- |
| `LITMAN_PORTABLE_ROOT` | the portable root that owns `data/`, `config/`, `staging_browser/` | current working directory |
| `LITMAN_CLI` | the CLI executable to drive | `<portable_root>/litman-cli.exe` |
| `LITMAN_STAGING_DIR` | where fetched PDFs are written | `<cwd>/staging_browser` |
| `LITMAN_MANIFEST_PATH` | the unresolved manifest to consume | `<cwd>/unresolved.json` |
| `LITMAN_CHROME_PORT` | loopback CDP port of the campus Chrome instance | `9333` |
| `LITMAN_SKILLS_DIR` | where this skill was projected from | optional, informational |
| `LITMAN_GUI_MANAGED` | `1` when the terminal is owned by the desktop app | unset |

Resolution rules, applied literally before anything else runs. The variables are filled in
**first**, and every command afterwards reads them back through `$env:`, so one block of code
works in a checkout, in `dist/`, and on a USB root:

```powershell
if (-not $env:LITMAN_PORTABLE_ROOT) { $env:LITMAN_PORTABLE_ROOT = (Get-Location).Path }
$Root = $env:LITMAN_PORTABLE_ROOT
if (-not $env:LITMAN_CLI) { $env:LITMAN_CLI = Join-Path $Root 'litman-cli.exe' }
if (-not $env:LITMAN_STAGING_DIR) { $env:LITMAN_STAGING_DIR = Join-Path (Get-Location).Path 'staging_browser' }
if (-not $env:LITMAN_MANIFEST_PATH) { $env:LITMAN_MANIFEST_PATH = Join-Path (Get-Location).Path 'unresolved.json' }
if (-not $env:LITMAN_CHROME_PORT) { $env:LITMAN_CHROME_PORT = '9333' }
```

* `LITMAN_CHROME_PORT` is a **loopback-only** port. Never `9222`, never a remote host.
* If `LITMAN_GUI_MANAGED` is not `1` you may raise your own desktop notification; if it is
  `1` the app owns the toast, so **stay silent** and only print the marker line (see below).

## MCP first, CLI second (V3.4)

If the running agent has the **`litman` MCP server** connected, drive the hand-off with
tools rather than a command line. The portable root is already bound, so no `--portable-root`
is needed:

| Task | MCP tool |
| --- | --- |
| which works are still unresolved | `litman_get_unresolved` |
| confirm a downloaded PDF belongs to work X | `litman_locate_pdf` (`doi` / `work_key` / `title`) |
| one-shot free/legal OA fetch | `litman_run_oa_download` (`dois[]`, max 50) |
| archive the staging folder | `litman_archive_staging` |
| later: export / push to Zotero | `litman_zotero_export`, `litman_zotero_push` |

`litman_archive_staging` is the same `manual_import` path as the GUI button: it validates
each PDF and only `archive_verified` writes `SUCCESS`. It returns `archived`, `duplicate`
and `rejected` counts — report those numbers, never a claim you did not read.

**Acquisition rules are mandatory (ADR-0005) and outrank every search or download task.**

Default state: L1 lawful channels only — publisher/journal OA pages, preprint servers
(arXiv, bioRxiv, medRxiv, ChinaXiv, SSRN), OA aggregators, the campus library's licensed
databases, interlibrary loan and NSTL, author pages and institutional repositories. No
shadow-library download logic runs in this state.

The only switch is `enable_shadow_library_fallback`, off by default. While it is off,
shadow-library logic is fully disabled: no attempt, and never wire in SciHubDownloader.
When the user turns it on, the order still does not change — run the entire L1 flow,
record every failure reason, and only after all of it is confirmed unobtainable may the
last resort (`scihub`, LibGen and the like) be reached. That fallback is never automatic
and this tool never fetches it. Turning the switch on requires the risk notice to be
shown first (no copyright clearance, legal and security risk, the user bears every
consequence). The MCP surface never exposes that fallback — automation is exactly where
it must not appear — and never exposes a destructive tool: no tool moves, renames or
overwrites a user's existing PDF.

If the MCP server is not connected, use the CLI commands in the steps below. Never mix
the two halfway through a batch: pick one channel per run and say which one you used.

## Step 0 — prepare (no browser yet)

```powershell
New-Item -ItemType Directory -Force -Path $env:LITMAN_STAGING_DIR | Out-Null
& $env:LITMAN_CLI export --portable-root $Root --job latest --format unresolved --output $env:LITMAN_MANIFEST_PATH
```

* `export --format unresolved` writes `lm.unresolved_manifest.v1`. It is the only manifest
  format this skill accepts; anything else means an older build — stop and report.
* If `$env:LITMAN_CLI` points at nothing and no `litman-cli` is on `PATH`, stop and
  report a broken deployment. Never reach for a GUI executable to do CLI work.
* Read the manifest's `publisher_groups` block. It is already split into `low_friction` and
  `human_likely`; do not re-invent the split.

## Step 1 — Pass 1, low-friction publishers (`low_friction`)

Goal: take everything that almost never challenges a session, in one calm sweep.

1. Open each item's `landing_url` in the campus Chrome instance on
   `127.0.0.1:$env:LITMAN_CHROME_PORT`.
2. Save the PDF as `suggested_filename` into `$env:LITMAN_STAGING_DIR`.
3. Keep **at most 6** gated tabs at any moment. A "gated tab" is any tab that has shown a
   login wall, a terms page, a slider, or a cookie/consent interstitial. Close finished
   tabs before opening new ones; six is a ceiling, not a target.
4. Pace politely: **6–15 seconds** between navigation starts, jittered. Never hammer a
   publisher with parallel requests, never loop a retry faster than 30 seconds.
5. When a tab hits a login wall → record `reason=login`; terms page → `reason=terms`;
   slider/CAPTCHA → `reason=captcha`; 403/429/hard block → `reason=blocked`.
   Record and **move on**. Do not click, do not solve, do not wait for a human.
6. Accepted-but-empty download (0-byte, HTML masquerading as PDF) is `reason=blocked` too —
   do not retry more than once.

At the very end of Pass 1, print **one single consolidated line** (never one per item):

```
[LM_ATTENTION] publisher=<a,b,c> count=<N> reason=<login|terms|captcha|blocked> | <one sentence>
```

Group publishers into that one line; `count` is the number of items still missing. The GUI
parses this marker into a desktop toast and an in-app banner, so a second marker line in the
same run is noise — emit exactly one per pass.

## Step 2 — Pass 2, human-likely publishers (`human_likely`)

Only run Pass 2 after the human has dealt with whatever Pass 1 surfaced.

1. The human solves the challenge **in Chrome, themselves**. You never touch it.
2. Skip every item whose `suggested_filename` already exists in
   `$env:LITMAN_STAGING_DIR` (same file, do
   not re-download).
3. Retry only the publishers that Pass 1 deferred, plus anything the GUI prompt names.
4. Same tab ceiling (6), same pacing (**6–15 s**), same zero-bypass rule.
5. If a new challenge appears, record it and skip — one more `[LM_ATTENTION]` line at the
   end of Pass 2 is allowed (one, not many).

## Step 3 — hand back to the app

```powershell
& $env:LITMAN_CLI manual-import --portable-root $Root --library "<library>" --dir $env:LITMAN_STAGING_DIR --manifest $env:LITMAN_MANIFEST_PATH
```

* `--dir` batch mode claims PDFs by filename, DOI, or composite evidence. It is the only
  supported intake path here — never move files into the library by hand.
* `--manifest` scopes the candidate catalogue so a stray PDF cannot be mis-archived.
* `UNMATCHED` / `NEED_APPROVAL` / `AMBIGUOUS` are **human decisions**, not failures: report
  them and let the operator resolve them in the GUI. Only `status=ERROR` items mean the
  archive step itself broke.
* Leave the PDFs in place unless the operator passes `--move-processed`.

Then tell the operator to press *批量校验归档* in the app. That button — and only that
button — runs the dual validation gate and writes `archive_verified`.

## Hard rules (never violate)

1. **No bypass.** No CAPTCHA solving, no slider dragging, no SSO/CARSI automation, no
   anti-bot evasion, no cookie forgery, no proxy rotation to defeat a block.
2. **No waiting games.** A challenge is recorded immediately; you never sleep for minutes
   hoping a wall resolves itself.
3. **Loopback only.** `127.0.0.1:$env:LITMAN_CHROME_PORT`, and that port is never
   `9222`.
4. **One writer.** This skill never writes archive state, never edits the library DB,
   never marks anything `archive_verified`. The GUI owns that bit.
5. **PDF only.** If a platform offers only `.caj` (or another non-PDF container), mark
   `CAJ_ONLY_MANUAL` and defer it to the human report — see
   `references/publisher-routes-cn.md`.
6. **Polite pace.** 6–15 s (English publishers) / 10–15 s (Chinese platforms), jittered.
7. **Silence under the GUI.** `LITMAN_GUI_MANAGED=1` ⇒ print markers, never pop a toast.

## References

* `references/publisher-routes-en.md` — per-publisher routes, cues, pacing, pitfalls for
  Springer, Nature, CUP, RSC, IEEE, APS, ACM, OUP, SAGE, IOP, JSTOR (Tier 1) and Wiley,
  Elsevier, PNAS, Taylor & Francis, ACS, Science, AIP, APS-Physiology, Annual Reviews,
  NEJM, unknown/PQDT (Tier 2).
* `references/publisher-routes-cn.md` — CNKI, Wanfang, VIP, ChinaXiv/CSTR: PDF-only rules,
  slider/login deferral, non-DOI items via `landing_url` or title+author lookup.

## Completion checklist

- [ ] Every manifest item is either a PDF in `$env:LITMAN_STAGING_DIR` or a recorded
      deferral reason.
- [ ] Exactly one `[LM_ATTENTION]` line per pass, only when something was deferred.
- [ ] No tab left open on a challenge; finished tabs closed.
- [ ] `manual-import` ran with `--manifest`; results summarised by status.
- [ ] No library/DB writes, no `archive_verified`, no GUI executable invoked for CLI work.
