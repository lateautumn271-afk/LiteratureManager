# English scholarly APIs — query templates

Five legal, key-free sources. Every template below is a **literal URL you can curl**;
substitute the angle-bracket parts. Nothing here needs a login or an API key, and none
of it should ever be described as "verified" unless the response carried the field.

Conventions shared by all five (adapted from
`google-deepmind/science-skills` → `literature-search-openalex` and
`K-Dense-AI/claude-scientific-skills`):

- one request per second per host;
- one page at a time, stop when the shortlist is full;
- send the polite identity the API documents (`mailto=`, `User-Agent`);
- read only fields you will show; never infer a missing one.

---

## 1. OpenAlex — broadest coverage, best filters

Base: `https://api.openalex.org/works`

| Goal | URL |
| --- | --- |
| keyword search | `https://api.openalex.org/works?search=<url-encoded keywords>&per-page=25&mailto=<email>` |
| title-only search | `…/works?filter=title.search:<keywords>&per-page=25&mailto=<email>` |
| year window | `…/works?search=<keywords>&filter=publication_year:2016-2026&per-page=25` |
| open access only | `…/works?search=<keywords>&filter=is_oa:true&per-page=25` |
| has full text | `…/works?search=<keywords>&filter=has_fulltext:true&per-page=25` |
| Chinese only | `…/works?search=<关键词>&filter=language:zh&per-page=25` |
| by DOI | `https://api.openalex.org/works/https://doi.org/<doi>` |
| cursor page 2 | append `&cursor=<next_cursor from the previous response>` |

Field mapping (`results[]` → our candidate fields):

| OpenAlex | Candidate | Note |
| --- | --- | --- |
| `doi` | `doi` | strip the `https://doi.org/` prefix |
| `title` / `display_name` | `title` | |
| `authorships[].author.display_name` | `authors` | ordered as returned |
| `authorships[0].author.display_name` | `first_author_family` | see below |
| `publication_year` | `year` | |
| `primary_location.source.display_name` | `journal` | often `null` for preprints |
| `abstract_inverted_index` | `abstract` | **reconstruct** (see below) |
| `open_access.is_oa` / `has_fulltext` | OA flag (display only) | never invent a PDF URL |
| `ids.pmid`, `ids.mag` | `external_ids.pmid` | optional |

Reconstructing the abstract — the index is `{word: [positions]}`, so:

```python
positions = {}
for word, spots in (work.get("abstract_inverted_index") or {}).items():
    for spot in spots:
        positions[spot] = word
abstract = " ".join(positions[i] for i in sorted(positions))
```

If `abstract_inverted_index` is missing, there is **no** abstract. Do not write one.

Author family name: `display_name` is a full name. For `"Wei Zhang"` the family is the
**last** token; for `"Zhang Wei"` it is ambiguous — leave `first_author_family` out and
let the importer derive it, or use the paper's own byline order if the API exposes
`authorships[].raw_author_name`. Chinese names (`张三`) are kept whole.

## 2. Crossref — the DOI authority

Base: `https://api.crossref.org/works`

| Goal | URL |
| --- | --- |
| bibliographic query | `https://api.crossref.org/works?query.bibliographic=<keywords>&rows=20&mailto=<email>` |
| title query | `…/works?query.title=<keywords>&rows=20` |
| filter by year | `…/works?query.bibliographic=<keywords>&filter=from-pub-date:2016-01-01&rows=20` |
| type filter | `…/works?query=<keywords>&filter=type:journal-article&rows=20` |
| Chinese DOIs only | `…/works?query=<关键词>&filter=prefix:10.11975,10.3864` (use the prefixes you actually see) |
| resolve one DOI | `https://api.crossref.org/works/<doi>` |

Field mapping (`message.items[]`):

| Crossref | Candidate |
| --- | --- |
| `DOI` | `doi` (lowercase) |
| `title[0]` | `title` — **the only trustworthy title for a DOI** |
| `author[]` | `authors` (`given` + `family`; `name` for organisations) |
| `author[0].family` | `first_author_family` |
| `issued.date-parts[0][0]` | `year` |
| `container-title[0]` | `journal` |
| `abstract` | `abstract` — JATS XML; strip tags, keep the text |
| `URL` | `landing_url` |

Rules that come from `yy/scholar-kit`:

- A DOI is **verified** only when `GET /works/<doi>` returns 200 *and* the title
  matches what you were about to show. Otherwise mark it unverified and drop it.
- Never "repair" a DOI. If Crossref 404s, the DOI is wrong — say so.
- Crossref abstracts are JATS; `<jats:p>` etc. must be stripped before display.

## 3. Semantic Scholar — good relevance, sometimes rate-limited

Base: `https://api.semanticscholar.org/graph/v1/paper/search`

```
https://api.semanticscholar.org/graph/v1/paper/search?query=<keywords>&limit=20&fields=title,authors,year,venue,externalIds,abstract,openAccessPdf,url
```

| Field | Candidate |
| --- | --- |
| `title` | `title` |
| `authors[].name` | `authors` |
| `year` | `year` |
| `venue` | `journal` |
| `externalIds.DOI` / `ArXiv` / `PubMed` | `doi` / `external_ids.arxiv` / `external_ids.pmid` |
| `abstract` | `abstract` |
| `openAccessPdf.url` | OA link (display only; it expires) |

No key: expect `429` under load. Back off, and if it persists report
"Semantic Scholar 暂不可用" rather than substituting made-up rows.

## 4. PubMed — biomedical only, but authoritative

Two-step, because search returns ids:

1. `https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=pubmed&term=<keywords>&retmax=20&retmode=json`
2. `https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=pubmed&id=<comma ids>&retmode=json`

| Field | Candidate |
| --- | --- |
| `title` | `title` |
| `authors[].name` | `authors` (`"Smith J"` → family `Smith`) |
| `pubdate` | `year` (take the 4-digit prefix) |
| `fulljournalname` / `source` | `journal` |
| `articleids[]` where `idtype == "doi"` | `doi` |
| `uid` | `external_ids.pmid` |

PubMed has no abstract in `esummary`; fetch `efetch` only if the user needs it, and
quote it verbatim.

## 5. arXiv — preprints, always OA

Base: `http://export.arxiv.org/api/query`

```
http://export.arxiv.org/api/query?search_query=all:<keywords>&start=0&max_results=20&sortBy=relevance
```

Atom XML. Map `entry.title`, `entry.author[].name`, `entry.published[:4]`,
`arxiv:journal_ref` (journal if present), `entry.summary` (abstract, verbatim) and the
`<id>` (`http://arxiv.org/abs/2401.00001v1` → `external_ids.arxiv = 2401.00001`).

A preprint is not a journal article: keep `venue` as `arXiv preprint` unless
`journal_ref` says otherwise.

---

## Presenting the result

Build the table from **the fields you actually read**, then ask the user to pick:

```
| # | Title | Authors | Year | Venue | ID | Abstract | OA |
```

Rules:

- dedupe across sources by DOI first, then by normalised title + year;
- prefer the source with an abstract when the same work appears twice;
- mark a campus-only or unknown-OA item `campus`, never `OA`;
- order by relevance as returned, not by your own opinion of importance.

## What never goes in the file

- A DOI you did not resolve.
- An abstract you summarised instead of quoting.
- An author list you completed from memory.
- A `landing_url` that is not `http(s)://`.
