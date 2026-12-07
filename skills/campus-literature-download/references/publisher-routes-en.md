# Publisher routes — English-language campus platforms

Per-publisher playbook for Pass 1 / Pass 2. Use it to decide *where the PDF actually lives*
before opening a tab, so a challenge is never discovered halfway through a workflow.

Global invariants: loopback CDP on `127.0.0.1:$env:LITMAN_CHROME_PORT` (default `9333`,
never `9222`), max 6 gated tabs, **6–15 s** jittered pacing, zero login/CAPTCHA/slider/SSO
automation, one consolidated `[LM_ATTENTION]` line at the end of each pass.

Columns: **Route** = the URL shape that yields the PDF; **Cues** = what a healthy session
looks like; **Pitfalls** = the trap that costs a retry.

---

## Tier 1 — `low_friction` (Pass 1 target: everything below)

### `springer`
- **Route**: `link.springer.com/article/<doi>` → "Download PDF" / `/content/pdf/<doi>.pdf`.
  Books and chapters from the same host: `/chapter/<doi>` → chapter PDF button.
- **Cues**: campus IP silently authenticates; the PDF link is visible without a login banner.
- **Pitfalls**: chapter PDFs can be watermarked ("for personal use"); a "Preview" PDF of 1–2
  pages is not the article — reject anything ≤ 1 page and record `blocked`.
- **Pace**: 8–12 s.

### `nature`
- **Route**: `nature.com/articles/<suffix>` → "Download PDF" → `.../articles/<suffix>.pdf`.
- **Cues**: subscription content still exposes the PDF button when the institution is entitled.
- **Pitfalls**: `s41598`-style open-access pages redirect to a hosted PDF; the redirect target
  name differs from `suggested_filename` — save under `suggested_filename`, not the URL name.
- **Pace**: 6–10 s.

### `cup` (Cambridge University Press)
- **Route**: `cambridge.org/core/...` → "PDF" under the article toolbar, or
  `/core/services/aop-cambridge-core/content/view/<id>`.
- **Cues**: `core` layout, PDF icon in the right rail.
- **Pitfalls**: some records are book *front matter*; if the PDF is 1–2 pages and the item is an
  ARTICLE, record `blocked` rather than archiving front matter.
- **Pace**: 8–12 s.

### `rsc` (Royal Society of Chemistry)
- **Route**: `pubs.rsc.org/en/content/articlepdf/<year>/<code>/<id>` is the direct PDF route.
- **Cues**: article landing page has "Download PDF" plus a "PDF" tab.
- **Pitfalls**: the `articlepdf` URL 403s without an entitled session; a 403 is `blocked`,
  never a signal to retry in a loop.
- **Pace**: 6–10 s.

### `ieee` (IEEE Xplore)
- **Route**: `ieeexplore.ieee.org/document/<id>` → "PDF" button, or
  `/stamp/stamp.jsp?tp=&arnumber=<id>` which frames the real PDF — follow the frame **once**.
- **Cues**: institution name shown in the top bar.
- **Pitfalls**: `stamp.jsp` shows an interstitial "You are downloading…" page; that is normal,
  wait for the frame load, do not re-click. Conference papers often lack a full-text PDF ⇒
  `reason=blocked`.
- **Pace**: 10–15 s (Xplore rate-limits aggressively).

### `aps` (American Physical Society)
- **Route**: `journals.aps.org/<journal>/abstract/<doi>` → "PDF" → `.../pdf/<doi>`.
- **Cues**: abstract page with a PDF link and "© American Physical Society".
- **Pitfalls**: some older Letters only offer "Abstract" full text ⇒ record `blocked`.
- **Pace**: 6–10 s.

### `acm` (ACM Digital Library)
- **Route**: `dl.acm.org/doi/<doi>` → "PDF" → `dl.acm.org/doi/pdf/<doi>`.
- **Cues**: "Get Access" replaced by a working PDF link when entitled.
- **Pitfalls**: Cloudflare-style interstitial on `doi/pdf/` is a challenge: `reason=captcha`,
  defer, do not reload more than once.
- **Pace**: 8–12 s.

### `oup` (Oxford University Press)
- **Route**: `academic.oup.com/<journal>/article/<id>` → "PDF" → `.../article-pdf/<id>/<file>.pdf`.
- **Cues**: article page renders with the PDF button in the left rail.
- **Pitfalls**: OUP sometimes serves a "PDF is being prepared" placeholder; a 0-byte or HTML
  payload is `blocked`.
- **Pace**: 8–12 s.

### `sage`
- **Route**: `journals.sagepub.com/doi/<doi>` → "Download PDF" → `/doi/pdf/<doi>`.
- **Cues**: "Free access" or entitled PDF button.
- **Pitfalls**: `/doi/pdf/` may present an "Access denied" HTML page with HTTP 200; verify the
  bytes are `%PDF-`, otherwise `blocked`.
- **Pace**: 8–12 s.

### `iop` (IOP Publishing)
- **Route**: `iopscience.iop.org/article/<doi>` → "PDF" → `/article/<doi>/pdf`.
- **Cues**: "Download PDF" in the toolbar; institutional branding.
- **Pitfalls**: IOP uses an interactive challenge on unusual traffic patterns — one challenge is
  enough to defer the whole group for this pass.
- **Pace**: 10–15 s.

### `jstor`
- **Route**: `jstor.org/stable/<id>` → "Download PDF" (accept the terms prompt **only if the
  human already accepted it in that session**; otherwise `reason=terms`).
- **Cues**: stable-ID page with a download button after terms acceptance.
- **Pitfalls**: JSTOR requires an explicit terms click. Never click it yourself: record
  `reason=terms`, defer the group, and let the operator accept it in Chrome.
- **Pace**: 10–15 s.

---

## Tier 2 — `human_likely` (Pass 2 target)

### `wiley`
- **Route**: `onlinelibrary.wiley.com/doi/<doi>` → "PDF" → `/doi/pdf/<doi>` or
  `/doi/pdfdirect/<doi>?download=true`.
- **Cues**: entitled session shows "PDF" without a Cloudflare loop.
- **Pitfalls**: Cloudflare challenge is the default failure mode ⇒ `reason=captcha`; one attempt
  per item per pass, no reload storms.
- **Pace**: 10–15 s.

### `elsevier` (ScienceDirect)
- **Route**: `sciencedirect.com/science/article/pii/<pii>` → "Download PDF" →
  `/science/article/pii/<pii>/pdfft?isDTMRedir=true&download=true`.
- **Cues**: entitled session shows the PDF download icon in the toolbar.
- **Pitfalls**: `pdfft` sometimes returns a "redirecting" HTML shell; follow it once. Bot
  detection appears as a blank page or a "verify you are human" frame ⇒ `reason=captcha`.
- **Pace**: 10–15 s (ScienceDirect is the most rate-sensitive Tier-2 host).

### `pnas`
- **Route**: `pnas.org/doi/<doi>` → "PDF" → `/doi/pdf/<doi>`; older content is free after 6 months.
- **Cues**: free-access badge on older issues.
- **Pitfalls**: very old scans are large; a slow transfer is not a failure — do not abort under
  60 s.
- **Pace**: 8–12 s.

### `taylor_francis`
- **Route**: `tandfonline.com/doi/full/<doi>` → "PDF" → `/doi/pdf/<doi>?download=true`.
- **Cues**: "PDF" in the citation toolbar when entitled.
- **Pitfalls**: T&F shows an "Access check" spinner for several seconds; that is not a challenge
  — wait for it once, then judge.
- **Pace**: 10–15 s.

### `acs` (American Chemical Society)
- **Route**: `pubs.acs.org/doi/<doi>` → "PDF" → `/doi/pdf/<doi>`.
- **Cues**: entitled article page renders the PDF link under the title.
- **Pitfalls**: ACS uses a heavy bot filter; a challenge here usually means the whole ACS group
  waits for Pass 2.
- **Pace**: 10–15 s.

### `science` (AAAS)
- **Route**: `science.org/doi/<doi>` → "PDF (245 KB)" style link → `/doi/pdf/<doi>`.
- **Cues**: entitled session shows the download dropdown.
- **Pitfalls**: `science.org` behind Cloudflare often returns a JS interstitial; recording
  `reason=captcha` and deferring is the correct outcome, not a workaround.
- **Pace**: 10–15 s.

### `aip` (AIP Publishing)
- **Route**: `pubs.aip.org/aip/<journal>/article/<id>` → "PDF" → `/article-pdf/<id>/<file>.pdf`.
- **Cues**: article page with a PDF button in the right rail.
- **Pitfalls**: AIP migrated hosts (scitation → pubs.aip.org); an old landing URL may 404 ⇒
  `reason=blocked`, do not hunt for mirrors.
- **Pace**: 10–15 s.

### `aps_physiology` (APS / physiology journals)
- Same mechanics as `aps`, different host path; treat as its own group so a challenge on the
  physiology host does not stall `journals.aps.org`.
- **Pitfalls**: shared rate limiter with `aps`; run the two groups sequentially, never in parallel.
- **Pace**: 10–15 s.

### `annual_reviews`
- **Route**: `annualreviews.org/doi/<doi>` → "PDF" → `/doi/pdf/<doi>`.
- **Cues**: entitled session shows "Download PDF".
- **Pitfalls**: older volumes are often not entitled at all ⇒ `reason=blocked` is the honest
  answer; do not chase OA mirrors.
- **Pace**: 8–12 s.

### `nejm`
- **Route**: `nejm.org/doi/full/<doi>` → "PDF" → `/doi/pdf/<doi>`.
- **Cues**: "PDF" tab on the article page.
- **Pitfalls**: NEJM gates almost everything; expect `reason=login` more often than a PDF.
- **Pace**: 10–15 s.

### `unknown` / `pqdt` (dissertations and unclassified records)
- **Route**: use the manifest's `landing_url` verbatim. `pqdt` (ProQuest) items are usually
  `login`-only ⇒ defer immediately with `reason=login`; do not attempt a ProQuest workflow.
- **Cues**: none reliable — this group exists precisely because the route is unknown.
- **Pitfalls**: never guess a DOI-based PDF URL for an `unknown` item; a wrong PDF under the
  right filename is worse than a missing one (the dual validation gate will reject it, the
  operator loses the slot).
- **Pace**: 8–12 s, and stop the whole group after the second consecutive deferral.

---

## Reporting template

```
[LM_ATTENTION] publisher=wiley,elsevier count=7 reason=captcha | 7 篇被 Cloudflare/ScienceDirect 人机验证拦下，已在 Chrome 中保留标签页待人工处理
```

Rules: publishers comma-joined, no spaces; `count` = items still missing for those publishers;
`reason` is the dominant reason; the sentence after `|` is for a human, one line, no stack
traces, no URLs with tokens.
