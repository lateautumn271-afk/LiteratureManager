# LiteratureManager

[简体中文](README.md) | **English**

![Version](https://img.shields.io/badge/version-v3.0.0-blue)
![Platform](https://img.shields.io/badge/Windows%2010%2F11-portable-success)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB)
![License](https://img.shields.io/badge/license-MIT-green)

A **local-first** literature manager for researchers: it turns “find it → fetch it → verify it → archive it” into one auditable pipeline.
No installer, no account, no `%APPDATA%` writes — the app and all of its data live in a single folder you can copy anywhere and run.

---

## What it is

- **Local-first and portable**: configuration, database, cache, logs, reports and backups all stay inside the portable root. No registry entries, no `%APPDATA%` writes, no background service.
- **Two shells, one dataset**: a Windows 11–style WebView2 desktop window plus a complete non-interactive CLI, sharing the same portable root and the same database (`litman-cli.exe` with no arguments opens that same window). The Textual workbench was removed in v3.1; the terminal path is the `litman-cli.exe` subcommands.
- **Bilingual out of the box**: interface language can follow the system, or be pinned to Simplified Chinese or English; switching takes effect immediately and saves itself.
- **Windows 11 themes and theme plugins**: light / dark / follow-system built in, plus hot-reloadable custom theme plugins dropped into `themes/`.
- **L1 lawful channels are the default**: OA pages, preprint servers (arXiv, bioRxiv and friends), institutional repositories, campus databases, Unpaywall, OpenAlex, NSTL, interlibrary loan — these are the only things it touches by default, and **no shadow-library download logic is invoked**. With the switch off it never wires in SciHubDownloader. No CAPTCHA bypass, no automated verification, no fabricated authors.

---

## The three-stage workflow

### Stage 1 · Discover & import

- Inputs: DOI lists, raw citations, JSON batches, and local PDFs (references are extracted from the PDF). Drag-and-drop and one-click clipboard import included.
- **Tier filtering**: `DIRECT` (carried by the citation) / `A` (auto-confirmed) / `B` (human-confirmed) / `C` (undetermined), combined with the “confirmed / needs review / not found” state filter.
- **Inline manual review**: expand the raw citation → edit the DOI → fetch the bibliography from Crossref / OpenAlex → mark verified and select. Any change can be reverted to the parse-time snapshot.
- **Copy DOIs in one click**: deduplicated, bare DOIs from the selected rows, one per line, ready to paste anywhere.
- Optional **local GROBID**: with it running, PDF reference extraction gets noticeably more accurate; without it the built-in parser takes over and the flow never stalls.

### Stage 2 · Automatic acquisition, validation and archiving

- Sources: **12 built-in compliant sources** (OpenAlex full text/metadata, Europe PMC, Unpaywall, OpenAIRE, Semantic Scholar, CORE, BHL, Internet Archive, Wiley TDM, Elsevier TDM, campus-direct, and more) plus **custom source plugins**.
- **Same-library / cross-library reuse**: if a DOI is already archived, it is reused instead of downloaded again.
- **Dual validation**: technical PDF checks (page count, text layer, scanned pages, hash, anomalies) plus bibliographic identity checks (title similarity, author family name, year).
- Two run modes: **two-stage** (open access first, the rest left to a human or Stage 3) and **unattended**. Single-page previews are rejected so a teaser page is never archived as a full text.
- The queue can be paused and resumed at any time; progress, counts and failure reasons stay visible.

### Stage 3 · Campus-network browser completion (optional add-on)

> Stage 3 is **optional**. Stages 1 and 2 are fully usable without it.

- **Built-in terminal**: open it with <kbd>Ctrl</kbd> + <kbd>`</kbd> and let the CodeBuddy CLI drive the completion run.
- **Dedicated isolated browser**: a separate Chrome/Edge debugging instance, default debug port `9333` (**never `9222`** — that is your everyday browser's debug port). The login lives in its own profile and persists across launches.
- **Grouped by publisher**: Springer, Nature, IEEE and friends first; Wiley, Elsevier and other login-heavy publishers later.
- **Verification walls are skipped, not bypassed**: on Pass-1 the publisher is recorded, skipped, and a non-intrusive Windows notification appears in the corner. After you clear the check by hand, click “Verified, continue” to send **Pass-2** — files already on disk are skipped and only the remaining publishers are retried.
- **Batch validate & archive**: validate everything already in `staging` in one pass, with per-item pass/fail results and error codes.

---

## Library browsing and safe tidying

- **Instant search** across DOI / title / author / year / file, backed by the SQLite Schema v3 FTS5 index: 0.68 ms on a 15,000-paper library where the old row-by-row `LIKE` took 183 ms. A level-by-level disk browser is also available.
- **Conservative tidying (default)**: only loose PDFs whose file name no longer carries trustworthy bibliographic data are touched; a file that already sits in the right folder with a correct name is left alone. Tick **"strict renaming"** (CLI `--strict-rename`) to reformat every name against the template.
- **Mismatched-DOI interception**: on intake and bibliography backfill, if the file's own author/title disagrees with the record behind a DOI, nothing is written and the entry is parked as `NEED_REVIEW` (`E_METADATA_MISMATCH`) — a wrong DOI never reaches the database.
- **Two-phase safe tidying**: “build a plan” is **strictly read-only** → review (every row shows the source/target path diff) → execute only after a non-empty confirmation summary. Deduplication and tidying both go through this path; destructive work is never a guess.
- **One progress channel**: parsing, downloading, adoption, planning and applying all stream over the same SSE channel with phase name, elapsed time, ETA and current item; every step can be aborted, and aborting stops on completed items only.
- **Detail view**: file list, missing markers, validation report and archived relative path on one screen. The context menu copies paths or titles, reveals items in Explorer, and opens the PDF.
- **Review & reports**: a single desk for Stage-2 `NEED_REVIEW` / `NEED_APPROVAL` items, exporting `CSV` / `JSON` / DOI lists / unfinished manifests.

---

## Quick start (portable build · recommended)

1. Download `LiteratureManager-v3.0.0-win64-portable.zip` from **GitHub Releases** (a `SHA256SUMS.txt` is published alongside) and unzip it into any writable folder, e.g. `D:\LiteratureManager`.
2. Open the unzipped folder and double-click:

   | Executable | Purpose |
   |---|---|
   | `LiteratureManager.exe` | **Desktop window** with no console window — the one to use day to day |
   | `litman-cli.exe` | Command-line tool for terminals, scripts, CodeBuddy / Codex; running it with no arguments also opens the window |

3. Three steps, zero configuration:
   - **① Create a library**: Libraries → “Register library”, give it a name and an empty folder (e.g. a new folder under `D:\LiteratureManager\data`).
   - **② Parse**: Discover & import → paste DOIs / citations or drop a PDF → “Parse”.
   - **③ Download**: confirm the items → “Send to download queue” → pick the target library in Download & complete → “Start download”.

   The first launch creates the data folders. **Settings → Help & about** shows an environment check (GROBID, sources, CodeBuddy, libraries) plus five illustrated tutorial groups.

---

## Optional configuration (all through system environment variables)

Keys are read **only from system environment variables** and are never written into `settings.json`, logs or notifications. After setting them, click Refresh under **Settings → Sources & keys** to hot-reload from the registry — no restart needed.

| Variable | Purpose | Required |
|---|---|---|
| `UNPAYWALL_EMAIL` | Unpaywall requires a contact e-mail; widest open-access coverage | Yes, to use Unpaywall |
| `OPENALEX_API_KEY` | Higher quotas and steadier calls on OpenAlex | Optional |
| `DOFE_S2_KEY` | Semantic Scholar as an extra OA PDF locator | Optional |
| `CORE_API_KEY` | CORE repository aggregation | Yes, to use CORE |
| `BHL_API_KEY` | Biodiversity Heritage Library historical scans | Yes, to use BHL |
| `WILEY_TDM_TOKEN` | Wiley's official text-mining API | Yes, to use Wiley TDM |
| `ELSEVIER_KEY` | Elsevier official API, personal key | Personal users |
| `ELSEVIER_INSTTOKEN` | Elsevier **institutional** token | Institutional users |

> **Elsevier personal key vs institutional token**: with a personal key alone the official API returns **single-page previews**, which is not enough to archive a full text. You need an institutional `ELSEVIER_INSTTOKEN`, or explicitly set `ELSEVIER_PDF_OPT_IN=1` to accept single-page archiving (not recommended).

PowerShell example (writes per-user variables; reopen the terminal afterwards):

```powershell
setx UNPAYWALL_EMAIL "you@example.com"
setx OPENALEX_API_KEY "your-openalex-key"
setx CORE_API_KEY "your-core-key"
setx WILEY_TDM_TOKEN "your-wiley-token"
setx ELSEVIER_KEY "your-elsevier-key"
# Institutional users instead:  setx ELSEVIER_INSTTOKEN "your-institutional-token"
```

Every built-in source's required variables and application links are listed per source under **Help & about → Sources and API keys**, each with a **copy-ready** `setx` command. Every row in **Sources & keys** also has a `?` button that jumps straight to that source's guide.

---

## Optional component: local GROBID

GROBID extracts references from PDFs, which noticeably improves citation checking. **It is not required** — without it the app falls back to the built-in parser.

```bash
docker run --rm -p 127.0.0.1:8070:8070 lfoppiano/grobid:0.8.1
```

- Once it starts, open `http://127.0.0.1:8070/api/isalive` in a browser; `true` means it is ready. Then turn on the GROBID switch in Discover & import.
- **Security boundary**: it only talks to loopback `127.0.0.1:8070` and never sends your PDF text to any external server. Remote GROBID endpoints are refused.
- Without Docker, install Java 11+ and run the source build (`./gradlew run`); make sure it listens on 8070.

---

## Security, privacy and compliance

- **Loopback only**: the HTTP service binds `127.0.0.1:0` (random port), generates a fresh 256-bit session token on every launch, validates `Origin`, and sends CSP and other security headers. No external host can reach it.
- **Keys never leave the machine**: environment variables are read in memory only — never into HTTP responses, logs, settings or notifications. The settings page shows “configured / key missing”, never a value.
- **One switch for the shadow-library fallback**: `enable_shadow_library_fallback`, off by default. While it is off, shadow-library logic is fully disabled and nothing is attempted. Once you turn it on, the order does not change either — the whole L1 flow must run first with every failure reason recorded, and only when all of it is confirmed unobtainable does the fallback chain get its turn.
- **A risk notice is mandatory before turning it on**: shadow-library material is distributed without copyright clearance and carries legal and security risk; turning the switch on means you accept full responsibility for the consequences. From the CLI use `litman-cli sources enable --name scihub --acknowledge-risk`; the UI shows the same notice first. The program itself never fetches automatically.
- **No verification bypass**: no automatic CAPTCHA clicking, no automated waiting, no anti-bot circumvention. A wall makes the app skip that publisher and ask you to handle it — that step is always yours.
- **No invented bibliography** (ADR-0002): if a lookup finds nothing, fields stay empty and the row stays “needs review”. No LLM hallucination of authors, years or journals.
- **Destructive work needs explicit approval** (ADR-0003): dedup, tidying and moves always produce a read-only plan first, executed only after a human ticks and confirms.
- **`archive_verified` is the sole writer of `SUCCESS`**: only an archive that passed dual validation can flip an item to success.

---

## Portable folder layout

```text
D:\LiteratureManager\
├─ LiteratureManager.exe        # Desktop window (double-click, no console)
├─ litman-cli.exe               # CLI: litman-cli.exe where --json, every subcommand
├─ _internal\                   # Runtime dependencies (do not edit)
├─ web\                         # Packaged UI assets
├─ config\                      # settings.json and other user config
├─ data\                        # SQLite database, library roots
├─ cache\                       # Safe to delete
├─ logs\                        # Run logs (never contain keys)
├─ reports\                     # Exported CSV / JSON / manifests
├─ backups\                     # Online database backups (rotated)
├─ temp\                        # Download and staging workspace
└─ themes\                      # Custom theme plugins (optional)
```

> `config` / `data` / `cache` / `logs` / `reports` / `backups` / `temp` are created automatically on **first launch**; `themes` is created on demand.

---

## Run from source and build it yourself (developers)

Requirements: **Python 3.11+** and **Node.js 18+** (Node is only needed to build the UI).

```bash
git clone https://github.com/lateautumn271-afk/LiteratureManager.git
cd LiteratureManager

# 1) Build the UI
cd ui && npm install && npm run build && cd ..

# 2) Run from source
python ui_main.py          # WebView2 desktop window
python main.py             # Same as above: no arguments launches the GUI
python main.py ui          # Same as `litman-cli.exe ui`
python main.py --help      # CLI subcommands: init / status / intake / library / adopt / db /
                           #   validate / plan / approve / apply / manual-import /
                           #   reconcile / migrate-legacy / export / where / discover /
                           #   pipeline / sources / ui

# 3) Strict renaming (the default is conservative: a correctly named file is left alone)
python main.py plan --portable-root D:\LM --library my-lib --kind organize \
    --strict-rename --output plan.json

# 4) Tests (fully offline)
python -m unittest discover -s tests -t .
#   On Windows: set PYTHONPATH=src and add -W error::ResourceWarning
```

Build the portable package and verify it:

```bash
python tools/build_portable_exe.py --clean      # produces dist\LiteratureManager\ (two exes + web\)
python tools/verify_exe_vs_source_a29.py        # 9 consistency checks between the EXE and the source
```

---

## Contributors & Acknowledgments

Initiated and directed by [@lateautumn271-afk](https://github.com/lateautumn271-afk), built in collaboration with AI engineering partners **Antigravity** (architecture, review & verification) and **WorkBuddy** (implementation & testing).

Open-source projects grow through their users, too: thanks to everyone who files an issue, reports a bug, or suggests an improvement — you make this tool more reliable and more usable.

## License

Released under the [MIT License](LICENSE).

Copyright (c) 2026 LiteratureManager Contributors (lateautumn271-afk)
