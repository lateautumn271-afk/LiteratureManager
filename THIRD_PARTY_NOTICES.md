# Third-Party Notices

LiteratureManager ships two built-in, **portable** agent skills under `skills/`:

| Skill | Purpose |
| --- | --- |
| `skills/campus-literature-download/` | Stage-3 browser bridge: turn an unresolved manifest into PDFs in a staging folder. |
| `skills/literature-discovery/` | Stage-0 discovery: query legal scholarly APIs, present a shortlist, write `lm.candidates.v1` for one-click import. |

`skills/literature-discovery/` was **adapted from** the open-source academic agent
skill projects listed below. "Adapted" means: we read their published instruction
text, query templates, verification discipline and bilingual conventions, and rewrote
them for our own portable runtime contract (environment-variable driven paths, no
hardcoded machine paths, no network calls made for us — the agent makes them).

We did **not** vendor, copy verbatim, or link against their source code, and we ship
no code from them. Every text file in `skills/literature-discovery/` is our own
wording, written to the same discipline they document.

---

## K-Dense-AI / claude-scientific-skills — MIT License

- Source: https://github.com/K-Dense-AI/claude-scientific-skills
- License: MIT
- Adapted for: the multi-database literature-review workflow and the citation
  verification discipline — "search several indexes, reconcile identifiers, never
  report a field you did not read from a live response", and the habit of separating
  *retrieval* (an API answered) from *judgement* (this is the right paper).

## google-deepmind / science-skills — `literature-search-openalex`, Apache-2.0 License

- Source: https://github.com/google-deepmind/science-skills
- License: Apache License 2.0
- Adapted for: OpenAlex query and filtering conventions — `search` vs `filter`,
  `mailto` politeness parameter, cursor paging, `is_oa` / `has_fulltext` / `language`
  filters, and reconstructing an abstract from `abstract_inverted_index`.
- Apache-2.0 attribution: no files from this project are redistributed here; the
  conventions above are re-expressed in our own reference text.

## yy / scholar-kit — MIT License

- Source: https://github.com/yy/scholar-kit
- License: MIT
- Adapted for: the DOI verification and bibliographic lookup workflow — resolve a
  DOI through Crossref before showing it, treat a Crossref `message.title` as the
  only trustworthy title, and never "fix" a DOI by guessing a digit.

## O0000-code / awesome-academic-skills — `paper-search-pro` — MIT License

- Source: https://github.com/O0000-code/awesome-academic-skills
- License: MIT
- Adapted for: bilingual discovery conventions — English-first (OpenAlex / Crossref /
  Semantic Scholar / PubMed / arXiv) with a Chinese path (OpenAlex `language:zh`,
  Crossref CN DOIs, and publisher PDF landing pages), including the Chinese
  identifier namespaces `CSTR` and `文章编号` used by domestic journals.

---

## What this project does **not** do

The adapted discipline is deliberately narrower than some upstream projects:

- **No Sci-Hub, no shadow libraries, no credential sharing.** A candidate that is
  not open access is reported as "needs campus access", never fetched.
- **No CAPTCHA, login or paywall bypass.** A login wall in the campus browser ends
  that item for this pass and is reported to the user.
- **No fabricated metadata.** An item is only returned when a live API response (or
  a human-visible page inspection) carried the field. Missing is missing.

If you believe an adaptation above exceeds what the upstream licence allows, open an
issue: attribution text and reference wording are cheap to correct, and we would
rather over-credit than under-credit.
