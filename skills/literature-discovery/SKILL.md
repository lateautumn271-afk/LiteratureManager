---
name: literature-discovery
description: Bilingual (EN/zh) literature discovery for LiteratureManager — query legal scholarly APIs (OpenAlex, Crossref, Semantic Scholar, PubMed, arXiv) and, optionally, a visible campus browser for CNKI/Wanfang/VIP landing pages; present a shortlist the user picks from; then write an lm.candidates.v1 file for one-click import into the download queue. Never invents DOIs, authors, years, venues or abstracts.
version: 3.2.0
license: internal
targets: [codebuddy, codex, claude]
---

# Literature Discovery (portable)

This skill is **Stage 0**: it turns a research topic into a shortlist of *real*
papers, and then into a `lm.candidates.v1` file that LiteratureManager imports in one
click. It never downloads PDFs — that is what `campus-literature-download` does.

Everything here is portable: no absolute paths, no machine-specific folders. All
locations come from environment variables the desktop app already injects into the
embedded terminal, so the same instructions work in a repo checkout, in `dist/`, and
on a portable USB root.

## Runtime contract (read this first)

| Variable | Meaning | Fallback when unset |
| --- | --- | --- |
| `LITMAN_PORTABLE_ROOT` | the portable root that owns `data/`, `config/`, `staging_discovery/` | current working directory |
| `LITMAN_CLI` | the CLI executable to drive | `<portable_root>/litman-cli.exe` |
| `LITMAN_DISCOVERY_DIR` | where `candidates.json` is written | `<portable_root>/staging_discovery` |
| `LITMAN_CHROME_PORT` | the campus browser's debugging port | `9333` |

Never use port `9222`: it is a common default for other tools and attaching to it
would drive a browser the user did not give us.

## MCP first, CLI second (V3.4)

When this terminal has the **`litman` MCP server** connected, use the tools instead of
shelling out. They run in-process against the same portable root, take structured
arguments, and return compact JSON an agent can read directly:

| Task | MCP tool | CLI fallback |
| --- | --- | --- |
| see which libraries exist | `litman_list_libraries` | `& $env:LITMAN_CLI library list --portable-root $Root --json` |
| search what is already archived | `litman_search_works` | `& $env:LITMAN_CLI library list …` + GUI |
| find the PDF of a paper | `litman_locate_pdf` | `& $env:LITMAN_CLI export …` |
| inspect one record | `litman_get_work` | — |
| hand the shortlist over | `litman_import_candidates` | `& $env:LITMAN_CLI import-candidates …` |
| fetch free/legal OA copies | `litman_run_oa_download` | `& $env:LITMAN_CLI pipeline --mode unattended …` |
| export for Zotero | `litman_zotero_export` / `litman_zotero_push` | `& $env:LITMAN_CLI zotero-export …` |

`litman_locate_pdf` is the important one for this skill: before proposing a paper, check
whether it is already on disk (`doi`, `work_key`, `work_id` or fuzzy `title`). A paper
that already has a local PDF must never be offered as "new".

The MCP surface never exposes `apply` or any destructive tool. Archiving happens only
through `litman_archive_staging` (which calls `archive_verified`); destructive plan
execution stays behind a human approval in the desktop app.

**Acquisition rules are mandatory (ADR-0005) and outrank every search or download task.**

Default state: L1 lawful channels only, in this order: publisher/journal OA pages →
preprint servers (arXiv, bioRxiv, medRxiv, ChinaXiv, SSRN) → OA aggregators (OpenAlex,
Europe PMC, Unpaywall, OpenAIRE, Semantic Scholar, CORE, BHL, Internet Archive) → the
campus library's licensed databases → interlibrary loan and NSTL → author pages and
institutional repositories. No shadow-library download logic runs in this state.

The only switch is `enable_shadow_library_fallback`, off by default. While it is off,
shadow-library logic is fully disabled: make no attempt, and never wire in
SciHubDownloader. When the user turns it on the order still does not change — run the
entire L1 flow, record every failure reason, and only after all of it is confirmed
unobtainable may the last resort (`scihub`, LibGen and the like) be reached. That fallback
is never automatic, never in batches, and this tool never fetches it: hand it to the user
as a manual step instead of promising a PDF. Turning the switch on requires the risk
notice to be shown first (no copyright clearance, legal and security risk, the user bears
every consequence).

If no `litman` MCP server is connected, fall back to the `LITMAN_CLI` commands shown
below — the contract and the JSON shapes are identical. Do not stop because a tool is
missing; report which path was used so the user knows.

## Hard rule: no invention, ever (ADR-0002)

**Every field you show MUST come from a live response you can point at.**

- No DOI from memory. No "it is probably 10.1016/j.…". A guessed DOI is worse than a
  missing one: it silently archives somebody else's paper.
- No abstract written by you. If the API returned no abstract, say "无摘要 / no
  abstract available" — do not summarise the title into one.
- No author, year, venue or volume you did not read. Missing stays missing.
- A DOI is only "verified" after Crossref (or the DOI resolver) resolves it and
  returns that exact title. Otherwise mark it *unverified* and leave it out.
- If a query returns nothing, report nothing. An empty shortlist is a valid answer.

If you cannot ground a field, drop the field — never fill it.

## Workflow

### 1. Clarify before searching

Ask (in one short message, not an interrogation):

1. research topic / question, and 3–8 keywords;
2. language: `en`, `zh`, or `both`;
3. year range (default: last 10 years);
4. how many papers (default: 10, cap 50);
5. whether open-access-only matters.

If the user already answered, do not re-ask — restate their parameters in one line
and continue.

### 2. Query legal sources

English: see `references/en-apis.md`.
Chinese: see `references/cn-sources.md`.

Rules that apply to every source:

- **Politeness**: at most one request per second per host, and always send a
  `mailto=` / `User-Agent` identifying the tool where the API documents one.
- **Paging**: fetch one page at a time, stop as soon as you have enough *usable*
  items (not enough *raw* hits).
- **Budget**: ≤ 25 API calls per session unless the user asks for more.
- **No credential use**: no API key the user has not exported themselves, no login,
  no cookies you did not get from the user's own browser.
- **Campus browser (optional, Chinese only)**: open the landing page, read what is
  visible, and stop. Never solve or bypass a CAPTCHA, never type credentials, never
  accept a licence on the user's behalf. A login wall ends that item for this pass.

When a Chinese item has **no DOI** — which is normal for CNKI / Wanfang / VIP — record
its native identifier instead: `CSTR` (printed as `CSTR: 32123.14.…`), `文章编号`, or
the platform id (`cnki_id`, `wanfang_id`, `vip_id`). Those are what make the item
importable and later archivable.

### 3. Present the shortlist, then wait

Show a Markdown table and ask which rows to keep. Do not write the file yet.

| # | Title | Authors | Year | Venue | ID (DOI / CSTR / CNKI) | Abstract | OA |
|---|-------|---------|------|-------|------------------------|----------|----|

- Abstract column: one clause, taken from the API's abstract. No abstract → `—`.
- OA column: `OA` only when the API said so (`is_oa` / `has_fulltext` / PMC / arXiv).
  A campus-only item is `campus`, never `OA`.
- Mark unverified DOIs with `*` and exclude them from the file unless the user insists.

### 4. Write `lm.candidates.v1` and hand off

Target file: `$env:LITMAN_DISCOVERY_DIR/candidates.json`
(fallback `$env:LITMAN_PORTABLE_ROOT/staging_discovery/candidates.json`).

```json
{
  "schema": "lm.candidates.v1",
  "topic": "CRISPR 作物育种 / CRISPR crop breeding",
  "generated_at": "2026-01-01T00:00:00Z",
  "items": [
    {
      "doi": "10.1016/j.gep.2020.119064",
      "title": "Genome editing in crops",
      "authors": ["Jane Smith", "Wei Zhang"],
      "first_author_family": "Smith",
      "year": 2020,
      "journal": "Journal of Genetical Plant Breeding",
      "abstract": "…verbatim from the API…",
      "language": "en",
      "landing_url": "https://doi.org/10.1016/j.gep.2020.119064"
    },
    {
      "title": "基于CRISPR的基因编辑技术研究",
      "authors": ["张三", "李四"],
      "first_author_family": "张三",
      "year": 2024,
      "journal": "中国农业科学",
      "external_ids": {"cstr": "32123.14.2024.0301", "cnki_id": "CNKI123"},
      "language": "zh",
      "landing_url": "https://kns.cnki.net/…"
    }
  ]
}
```

Field rules the importer enforces (do not fight them — a rejected file wastes a turn):

- `schema` is exactly `lm.candidates.v1`.
- `items` is a list; each item needs **`title` or `doi`** — an item with neither is
  skipped and reported.
- `authors` may be a list or a `;` / `,` separated string.
- `first_author_family` may be omitted; it is derived (Chinese keeps the full name,
  Latin takes the family name).
- `year`: integer 1800–2100, or omitted.
- `doi`: normalised; a truncated or malformed DOI is dropped to `null` rather than
  polluting the database.
- `external_ids`: object with `cstr` / `cnki_id` / `wanfang_id` / `vip_id` / `arxiv` /
  `pmid`. Top-level `cstr`, `cnki_id`, `wanfang_id`, `vip_id` are promoted too.
- `landing_url`: `http://` or `https://` only; anything else (`javascript:`, `file:`
  …) is dropped to empty.
- `language`: `zh` when the title has CJK, else `en`; overriding is allowed.
- Duplicates by work key (DOI → CSTR/CNKI/… → title+author+year fingerprint) are
  collapsed, first occurrence wins.

Then pick **one** of the two hand-offs:

**A. GUI (recommended for a human at the desktop).** Tell the user:

> 清单已写到 `candidates.json`。回到 LiteratureManager 的「文献发现」页，点
> **「导入 Agent 调研清单」** 即可入队。

**B. CLI (works headless).**

```powershell
& $env:LITMAN_CLI import-candidates `
    "$env:LITMAN_DISCOVERY_DIR\candidates.json" `
    --portable-root $env:LITMAN_PORTABLE_ROOT `
    --library <library_id> --json
```

`--library` must be an id the app already knows (`& $env:LITMAN_CLI library list
--portable-root ... --json`). Add `--no-job` to import metadata only, without
creating a download job.

### 5. Report what actually happened

Finish with a two-line summary:

```
候选 12 条（中文 4 / 英文 8，含 DOI 9）→ 已创建作业 #37，其中 3 条无 DOI（CNKI/CSTR）。
下一步：export --format unresolved 交给 campus-literature-download 抓 PDF。
```

Never claim "已下载" — this skill does not download anything.

## Failure modes and what to say

| Situation | What you do |
| --- | --- |
| API rate-limits or 5xx | retry once after a pause, then report "部分来源不可用" and continue with the rest |
| Crossref has the DOI but no title | treat the DOI as unverified, exclude it, say so |
| Only CNKI has the item | record `cnki_id` + `landing_url`, language `zh`; it will still be importable |
| Campus browser hits a login wall / CAPTCHA | stop that item, mark `campus`, tell the user to finish it in `campus-literature-download` |
| `candidates.json` rejected | show the error code (`E_CANDIDATES_SCHEMA` / `E_CANDIDATES_ITEMS`) and rewrite the file — never "fix" it by hand-editing the DB |

## Attribution

The query conventions and verification discipline in these references are adapted
from open-source academic agent skills; see `THIRD_PARTY_NOTICES.md` at the repo root
for the exact projects, licences and what was (and was not) taken from each.
