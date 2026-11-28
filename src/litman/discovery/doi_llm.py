"""可插拔的 LLM 适配层（v7.2 生成候选 / v7.3 裁决候选）。

两种能力，权限严格不同：

1. `propose()` —— **生成**候选。输出一律 `verified=False`，`assess()` 会拒绝自动
   确认，只能进候选列表等人工确认。
2. `decide()` —— **裁决**。只在"多个候选的标题相似度都 ≥ 阈值（默认 0.93）、
   确定性规则无法区分"时调用；它只能从**已由注册机构返回的真实候选**里挑一个，
   挑中后才由 `Session.confirm_with_llm()` 落为确认。它永远不会引入新 DOI。

设计约束（不可妥协）：
- 未配置时静默返回空/None，不阻塞任何检索。
- 外部命令通过环境变量提供，本模块不内置任何 API key 或模型名：
      DOFE_LLM_CMD   = "codebuddy -p --model hy3"    # 或任何"读 stdin 写 stdout"的命令
      DOFE_LLM_TIMEOUT = 60                          # 可选，秒
- 命令收到的 stdin 是提示词全文，要求的 stdout 是一个 JSON 对象，
  允许被解释器/CLI 包裹在额外文本里（只截取最外层 { ... }）。
- 提示词模板**不能**用 str.format：模板里含示例 JSON 的花括号。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
import urllib.parse
import urllib.request

from . import DOFE_v6 as core

CMD_ENV = 'DOFE_LLM_CMD'
TIMEOUT_ENV = 'DOFE_LLM_TIMEOUT'
DEFAULT_TIMEOUT = 60
MAX_CANDIDATES = 5
# 最近一次调用失败的原因（空字符串表示成功）。propose() 只返回列表，
# 失败细节放这里，由调用方写进备注——v7.6 之前它被静默吞掉，
# 结果"模型没给出 DOI"和"命令根本没跑起来"长得一模一样。
LAST_ERROR = ''
# 裁决时最多把几个候选交给模型（按评分降序），避免提示词过长、判断变糊。
MAX_DECIDE_CANDIDATES = 5
MAX_ANCHORS = 8
# 摘要只用于辅助判断：整条裁决最多为它花多少秒，避免网络差时把一批拖死。
ABSTRACT_BUDGET = 8.0
ABSTRACT_CHARS = 700

PROMPT = """You are a bibliographic assistant. Given one reference, name the real
publication it points to. Reply with JSON only:
{"candidates":[{"doi":"10.xxxx/yyyy","title":"...","year":2007,"authors":["Family1, A."],"confidence":0.0}]}
Rules: never invent a DOI; if unsure, return {"candidates":[]}.
Reference:
{reference}
"""

DECIDE_PROMPT = """You are an independent reviewer of ONE bibliography entry.
Candidate records below come from real registration agencies (Crossref, Europe PMC,
OpenAlex). Decide which candidate (if any) is the SAME WORK as the reference.

A script has already scored these candidates. Its verdict is ADVISORY ONLY and may be
wrong: it compares surnames token by token, so it cannot tell that "Camara-Wilpert, S."
and "Sarah Camara-Wilpert" are the same person, nor that a subtitle was dropped.
Judge from the evidence yourself, and overrule the script when the evidence says so.

Reply with JSON only:
{"doi": "10.xxxx/yyyy", "reason": "short justification", "confidence": 0.0}

Rules, in order of importance:
1. Judge identity of the work, not the topic. The same topic is not enough.
2. A review of the work, a conference/extended-abstract version, a preprint, a dataset
   descriptor, or a sibling paper by the same group is NOT the same work.
3. Compare title, authors, year, journal, volume and pages yourself, and say which
   fields matched or conflicted in "reason". Name formats legitimately differ:
   initials vs given names, "Surname, A." vs "Given Surname", hyphens vs spaces.
4. Choose only a doi listed under Candidates. Never invent or guess a doi.
5. If no candidate is clearly the same work, return {"doi": null, "reason": "..."}.
6. "confidence" is 0.0-1.0.

Reference:
{reference}

Script conclusion: {script}

Candidates:
{candidates}
{context}"""


def _script_line(cand: dict) -> str:
    """把一个候选的脚本判定压成一行，供模型参考（明确标注为脚本意见）。"""
    bits = []
    score = cand.get('title_score')
    if score is not None:
        bits.append(f'title {score:.2f}')
    author = cand.get('author_ok')
    bits.append('author unknown' if author is None
                else ('author match' if author else 'author MISMATCH'))
    gap = cand.get('year_gap')
    if gap is not None:
        bits.append(f'year gap {gap}')
    if cand.get('type_ok') is False:
        bits.append('type mismatch')
    return ', '.join(bits)


def decide_prompt(ref: core.Reference, candidates: list[dict],
                  anchors: list[str] | None = None,
                  script_note: str = '') -> str:
    """构造裁决提示词（纯函数，便于测试与审计留痕）。"""
    reference = (f'  Title: {ref.title}\n'
                 f'  Authors: {ref.author}\n'
                 f'  Year: {ref.year or ""}\n'
                 f'  Journal: {ref.journal or ""}\n'
                 f'  Volume/Pages: {ref.volume or ""}/{ref.pages or ""}\n'
                 f'  Raw: {ref.raw[:400]}')
    lines = []
    for i, cand in enumerate(candidates, 1):
        authors = '; '.join((cand.get('authors') or [])[:6])
        line = (f'  [{i}] doi={cand.get("doi", "")}\n'
                f'      title={cand.get("title", "")}\n'
                f'      authors={authors}\n'
                f'      year={cand.get("year") or ""}  journal={cand.get("venue", "")}'
                f'  vol={cand.get("volume", "")}  pages={cand.get("page", "")}\n'
                f'      script: {_script_line(cand)}')
        abstract = (cand.get('abstract') or '').strip()
        if abstract:
            line += f'\n      abstract={abstract[:ABSTRACT_CHARS]}'
        lines.append(line)
    context = ''
    clean_anchors = [a.strip()[:90] for a in (anchors or []) if a and a.strip()][:MAX_ANCHORS]
    if clean_anchors:
        context = ('\nOther works cited by the same bibliography (context only, '
                   'never choose from these):\n' +
                   '\n'.join('  - ' + a for a in clean_anchors) + '\n')
    script = (script_note or '待核查（脚本未自动确认）').strip()[:300]
    return (DECIDE_PROMPT.replace('{reference}', reference)
            .replace('{script}', script)
            .replace('{candidates}', '\n'.join(lines))
            .replace('{context}', context))


def override_allowed(ref: core.Reference, cand: dict) -> bool:
    """模型要推翻"作者不一致"时，必须拿出三项硬证据。

    题名近乎逐字一致 + 卷号/起始页一致 + 年份差为 0。缺一项就不允许，
    条目继续留在待核查等人工——这条规则在代码里，不依赖模型自觉。
    """
    if cand.get('author_ok') is not False:
        return True
    if (cand.get('title_score') or 0) < 0.98:
        return False
    if cand.get('year_gap') != 0:
        return False
    return core.volume_page_match(ref, cand)


def decide(ref: core.Reference, candidates: list[dict],
           anchors: list[str] | None = None,
           script_note: str = '') -> tuple[str | None, str]:
    """从已有候选里裁决出"同一条引文所指的著作"。返回 (doi, 理由)。"""
    if not enabled() or not ref.title:
        return None, ''
    eligible = [c for c in candidates if c.get('doi')]
    if not eligible:
        return None, ''
    eligible.sort(key=lambda c: -(c.get('title_score') or 0))
    eligible = eligible[:MAX_DECIDE_CANDIDATES]
    enriched = []
    started = time.monotonic()
    for cand in eligible:
        item = dict(cand)
        if not item.get('abstract') and time.monotonic() - started < ABSTRACT_BUDGET:
            item['abstract'] = abstract_for(item['doi'], min(_timeout(), 8.0))
        enriched.append(item)
    prompt = decide_prompt(ref, enriched, anchors, script_note)
    out, error = _run(prompt)
    payload = _extract_json(out) if out else None
    if payload is None:
        snippet = _clip(out) or _clip(error)
        return None, ('模型输出无法解析' + (f'（{error}）' if error else '')
                      + (f'：{snippet}' if snippet else '：命令没有任何输出'))
    return parse_decision(payload, [c['doi'] for c in enriched])


def review(ref: core.Reference, candidates: list[dict],
           anchors: list[str] | None = None,
           script_note: str = '') -> tuple[str | None, str, str]:
    """独立审查一条待核查记录。返回 (doi, 理由, 结论)。

    结论取值：'confirmed' 采纳 / 'rejected' 模型认为不是同一著作 /
    'blocked' 模型选了作者不一致的候选但缺硬证据，被代码拒绝。
    """
    doi, reason = decide(ref, candidates, anchors, script_note)
    if not doi:
        return None, reason, 'rejected'
    chosen = next((c for c in candidates
                   if core.tidy_doi(c.get('doi', '')).casefold() == doi.casefold()), None)
    if chosen is None:
        return None, '候选已失效：' + reason, 'blocked'
    if not override_allowed(ref, chosen):
        return None, ('模型选择了作者不一致的候选，但题名/卷页/年份三项未同时一致，'
                      '已拒绝：' + (reason or '')), 'blocked'
    return doi, reason, 'confirmed'


def command() -> str:
    return (os.environ.get(CMD_ENV) or '').strip()


def enabled() -> bool:
    return bool(command())


def _timeout() -> float:
    try:
        return max(5.0, min(300.0, float(os.environ.get(TIMEOUT_ENV) or DEFAULT_TIMEOUT)))
    except (TypeError, ValueError):
        return float(DEFAULT_TIMEOUT)


def _extract_json(text: str):
    """从可能带前后缀的输出里取出最外层 JSON 对象。"""
    if not text:
        return None
    start = text.find('{')
    while start != -1:
        depth, in_string, escape = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_string:
                if escape:
                    escape = False
                elif ch == '\\':
                    escape = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:i + 1])
                    except json.JSONDecodeError:
                        break
        start = text.find('{', start + 1)
    return None


def parse_candidates(payload) -> list[dict]:
    """把 LLM 的 JSON 转成标准候选字典；任何不合规的项直接丢弃。"""
    if not isinstance(payload, dict):
        return []
    items = payload.get('candidates')
    if not isinstance(items, list):
        items = [payload] if payload.get('doi') else []
    out, seen = [], set()
    for item in items[:MAX_CANDIDATES * 2]:
        if not isinstance(item, dict):
            continue
        doi = core.tidy_doi(str(item.get('doi') or ''))
        # A hallucinated or malformed DOI must never reach the candidate list.
        if not core.is_doi(doi) or doi.casefold() in seen:
            continue
        year = item.get('year')
        try:
            year = int(year) if year not in (None, '') else None
        except (TypeError, ValueError):
            year = None
        authors = item.get('authors')
        if isinstance(authors, str):
            authors = [authors]
        if not isinstance(authors, list):
            authors = []
        seen.add(doi.casefold())
        out.append(dict(doi=doi, title=str(item.get('title') or '')[:320],
                        year=year, years=[year] if year else [],
                        authors=[str(a)[:120] for a in authors][:32],
                        source='LLM', kind='', venue='', publisher='',
                        volume='', issue='', page='',
                        verified=False))
        if len(out) >= MAX_CANDIDATES:
            break
    return out


def _argv(cmd: str) -> list[str]:
    """跨平台拆分命令行，并剥掉 Windows 上被保留的引号。

    Windows 的 posix=False 会保留引号，而含空格的路径（Program Files）必须带引号；
    不剥掉就会把带引号的整串当成可执行文件名，命令直接失败。
    """
    parts = shlex.split(cmd, posix=(os.name != 'nt'))
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ('"', "'") else p
            for p in parts]


def _clip(text: str, limit: int = 160) -> str:
    """把命令输出压成一行短摘要，用于写进备注让人看懂发生了什么。"""
    flat = re.sub(r'[\x00-\x1f]+', ' ', str(text or ''))
    flat = re.sub(r'\s+', ' ', flat).strip()
    return flat[:limit] + ('…' if len(flat) > limit else '')


def _run(prompt: str) -> tuple[str, str]:
    """把提示词交给外部命令，返回 (stdout, 错误说明)。

    错误说明为空表示命令正常退出。区分"命令不存在 / 超时 / 非零退出 / 未配置"，
    否则所有失败都会塌缩成一句"输出无法解析"——v7.4.1 就是这样把
    "codebuddy 根本不在 PATH 上"藏了一整轮。
    """
    cmd = command()
    if not cmd:
        return '', '未配置 DOFE_LLM_CMD'
    argv = _argv(cmd)
    if not argv:
        return '', 'DOFE_LLM_CMD 为空或无法解析'
    # 支持 {prompt} 占位符：把提示词作为参数传递。
    # Windows 上参数走 CreateProcess 的 Unicode 接口，中文提示词不会被代码页截断；
    # stdin 走的是字节管道，控制台代码页不是 UTF-8 时会变乱码。
    as_argument = any('{prompt}' in part for part in argv)
    if as_argument:
        argv = [part.replace('{prompt}', prompt) for part in argv]
    exe = argv[0]
    if not os.path.isabs(exe):
        # Windows 的 CreateProcess 只按 .exe 搜索 PATH，不会试 .cmd/.bat，
        # 所以 `codebuddy`（实为 codebuddy.CMD）会直接 WinError 2。
        # 必须先解析成真实路径再交给 subprocess。
        resolved = (shutil.which(exe) or shutil.which(exe + '.cmd')
                    or shutil.which(exe + '.exe') or shutil.which(exe + '.bat'))
        if resolved is None:
            return '', f'命令未找到：{exe}（请写完整路径，或把所在目录加入 PATH）'
        argv[0] = resolved
    try:
        proc = subprocess.run(argv, input=(None if as_argument else prompt),
                              capture_output=True, text=True, timeout=_timeout(),
                              encoding='utf-8', errors='replace', shell=False)
    except subprocess.TimeoutExpired:
        return '', f'命令超时（{_timeout():.0f} 秒）'
    except OSError as exc:
        return '', f'无法启动命令：{type(exc).__name__}'
    except (subprocess.SubprocessError, ValueError) as exc:
        return '', f'命令执行失败：{type(exc).__name__}'
    if proc.returncode != 0:
        detail = _clip(proc.stderr) or _clip(proc.stdout)
        return proc.stdout or '', f'退出码 {proc.returncode}' + (f'：{detail}' if detail else '')
    return proc.stdout or '', ''


FALLBACK_PROMPT = """You are a bibliographic assistant. Below is ONE reference entry
copied from a PDF. Line wrapping, hyphenation and page furniture may have broken it,
so the field labels below may be partly wrong. Use the raw text as evidence.

Name the real publication this entry points to. Reply with JSON only:
{"candidates":[{"doi":"10.xxxx/yyyy","confidence":0.0,"why":"short reason"}]}

Rules, in order:
1. At most {limit} candidates, best first.
2. Only DOIs you are confident actually exist. NEVER invent or guess one.
3. If the entry prints a DOI that looks well-formed, use it.
4. If you do not know the publication, return {"candidates":[]}.
5. Do not repeat the entry back; only output the JSON object.

Reference:
{reference}
"""


def reference_block(ref: core.Reference) -> str:
    """喂给模型的参考文本。标题可能为空——正是需要兜底的情形。"""
    lines = []
    if ref.title:
        lines.append(f'  Title: {ref.title}')
    if ref.author:
        lines.append(f'  Authors: {ref.author}')
    if ref.year:
        lines.append(f'  Year: {ref.year}')
    if ref.journal:
        lines.append(f'  Journal: {ref.journal}')
    if ref.volume or ref.pages:
        lines.append(f'  Volume/Pages: {ref.volume or ""}/{ref.pages or ""}')
    lines.append(f'  Raw: {(ref.raw or "")[:800]}')
    return '\n'.join(lines)


REPARSE_PROMPT = """You are repairing a broken bibliographic record.
Below is ONE reference entry copied from a PDF. Line wrapping, hyphenation and page
furniture (running heads, "Page 3 of 10", copyright lines) may have shredded it, and
an automatic parser has already failed on it. Extract the fields yourself.

Reply with JSON only:
{"title":"...","authors":"Surname AB, Surname CD","year":2005,
 "journal":"...","volume":"5","pages":"14"}

Rules, in order:
1. "title" is the ARTICLE title only. Never put authors, journal name, a running
   head, or a page number in it.
2. Copy wording verbatim from the entry. Do not translate, summarise or "improve".
3. If a field is not present, use "" — never guess. A plausible-looking invention
   is worse than an empty field.
4. "year" is the publication year as a four-digit integer, NOT a page number.
5. "authors" keeps the entry's own format, e.g. "Wagner, R. W., Smith, J. E.".
6. "journal" is the journal name only, not the publisher.

Entry:
{reference}
"""


def parse_reparse(payload) -> dict | None:
    """校验模型重新识别出的书目字段；不像话就返回 None。

    v7.6 之前，解析失败只能靠"模型直接猜 DOI"来兜底，而那条路上模型看不见
    正确的题名，候选相似度自然接近 0。这里让模型先把字段还原出来，再走正常检索。
    """
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get('result'), str):
        inner = _extract_json(payload['result'])
        if isinstance(inner, dict):
            payload = inner
    title = re.sub(r'\s+', ' ', str(payload.get('title') or '')).strip(' .,;:')
    if len(title) < 10 or ' ' not in title:
        return None
    if re.fullmatch(r"[A-Z][\w’'\-]+,\s*(?:[A-Z]\.?\s*)+(?:et\s+al\.?)?", title, re.I):
        return None                      # 明显是作者串，不是标题
    if re.search(r'\b(?:page|doi|https?)\b', title, re.I):
        return None                      # 混进了页脚或 DOI
    year = payload.get('year')
    try:
        year = int(str(year)[:4]) if str(year or '').strip() else None
    except (TypeError, ValueError):
        year = None
    if year is not None and not 1800 <= year <= 2100:
        year = None
    authors = re.sub(r'\s+', ' ', str(payload.get('authors') or '')).strip(' .,;')[:300]
    if authors and re.search(r'\bet\s+al\b', authors, re.I) is None:
        authors = authors
    journal = re.sub(r'\s+', ' ', str(payload.get('journal') or '')).strip(' .,;')[:120]
    volume = re.sub(r'\s+', '', str(payload.get('volume') or ''))[:20]
    pages = re.sub(r'\s+', '', str(payload.get('pages') or ''))[:30]
    if journal.lower() in _PUBLISHER_NAMES:
        journal = ''
    return dict(title=title[:320], authors=authors, year=year,
                journal=journal, volume=volume, pages=pages)


_PUBLISHER_NAMES = {'springer', 'elsevier', 'wiley', 'wiley-blackwell', 'blackwell',
                    'routledge', 'palgrave', 'sage', 'academic press', 'crc press',
                    'oxford university press', 'cambridge university press'}


def reparse(ref: core.Reference) -> dict | None:
    """让模型把一条烂掉的引文重新切分识别。失败返回 None（不改任何东西）。"""
    if not enabled() or not (ref.raw or '').strip():
        return None
    global LAST_ERROR
    prompt = REPARSE_PROMPT.replace('{reference}', reference_block(ref))
    out, error = _run(prompt)
    payload = _extract_json(out) if out else None
    LAST_ERROR = ''
    if error:
        LAST_ERROR = error
    elif payload is None:
        LAST_ERROR = '模型输出无法解析' + (f'：{_clip(out)}' if out else '：命令没有任何输出')
    fields = parse_reparse(payload)
    if fields is None and not LAST_ERROR:
        LAST_ERROR = '重识别结果不可用（题名缺失或不像题名）'
    return fields


def propose(ref: core.Reference, limit: int = 3) -> list[dict]:
    """让模型给出 DOI 提案（可能为空）。任何失败都退化为"没有提案"。

    与 v7.2 的差别：**不再要求先解析出标题**。解析失败、三库零召回恰恰是
    最需要兜底的情形；这时让模型直接读原文。提案一律 `verified=False`，
    必须经注册机构实体核验后才能进入候选（见 doi_v7_service.llm_fallback_plan）。
    """
    if not enabled():
        return []
    if not (ref.title or ref.raw):
        return []
    prompt = (FALLBACK_PROMPT.replace('{limit}', str(max(1, int(limit))))
              .replace('{reference}', reference_block(ref)))
    global LAST_ERROR
    out, error = _run(prompt)
    payload = _extract_json(out) if out else None
    LAST_ERROR = ''
    if error:
        LAST_ERROR = error
    elif payload is None:
        LAST_ERROR = '模型输出无法解析' + (f'：{_clip(out)}' if out else '：命令没有任何输出')
    proposals = parse_candidates(payload)
    for item in proposals:
        item['verified'] = False      # 模型自说自话，未核验
        item['proposed_by'] = 'llm'
    return proposals[:max(1, int(limit))]


# --- 裁决：从真实候选里挑一个（v7.3） -------------------------------------
_ABSTRACT_CACHE: dict[str, str] = {}

def _http_json(url: str, timeout: float):
    request = urllib.request.Request(
        url, headers={'User-Agent': 'DOIFinder/7.3 (bibliographic verification)'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def abstract_for(doi: str, timeout: float = 8.0) -> str:
    """取公开摘要，只用于歧义裁决。

    只读内存缓存，不写元数据缓存：摘要属于"某次裁决的输入"，不是可复用的书目字段。
    """
    key = core.tidy_doi(doi).casefold()
    if not key:
        return ''
    if key in _ABSTRACT_CACHE:
        return _ABSTRACT_CACHE[key]
    text = ''
    try:
        url = 'https://www.ebi.ac.uk/europepmc/webservices/rest/search?' + urllib.parse.urlencode(
            {'query': f'DOI:"{core._lucene_escape(doi)}"', 'format': 'json',
             'resultType': 'core', 'pageSize': 1})
        items = (_http_json(url, timeout).get('resultList') or {}).get('result') or []
        if items and isinstance(items[0], dict):
            text = items[0].get('abstractText') or ''
    except Exception:
        text = ''
    if not text:
        try:
            url = 'https://api.openalex.org/works?' + urllib.parse.urlencode(
                {'filter': 'doi:' + core.tidy_doi(doi), 'per-page': 1})
            items = _http_json(url, timeout).get('results') or []
            inverted = (items[0].get('abstract_inverted_index') or {}) if items else {}
            if isinstance(inverted, dict) and inverted:
                positions = {}
                for word, spots in inverted.items():
                    for spot in (spots or []):
                        if isinstance(spot, int):
                            positions[spot] = word
                text = ' '.join(positions[i] for i in sorted(positions))
        except Exception:
            text = ''
    if text:
        text = re.sub(r'<[^>]+>', ' ', text)
        text = re.sub(r'\s+', ' ', text).strip()
    _ABSTRACT_CACHE[key] = text
    return text


def parse_decision(payload, allowed_dois: list[str]) -> tuple[str | None, str]:
    """校验模型裁决：只能返回候选列表里已有的 DOI，否则丢弃。"""
    if not isinstance(payload, dict):
        return None, '模型输出无法解析'
    # codebuddy --output-format json 会把答案再包一层：{"type":"result","result":"<json>"}
    if 'doi' not in payload and isinstance(payload.get('result'), str):
        inner = _extract_json(payload['result'])
        if isinstance(inner, dict):
            payload = inner
    if 'doi' not in payload:
        return None, '模型输出无法解析：返回的 JSON 里没有 doi 字段'
    reason = re.sub(r'\s+', ' ', str(payload.get('reason') or ''))[:300]
    raw = payload.get('doi')
    if raw in (None, '', 'null'):
        return None, reason or '模型认为没有同一著作的候选'
    doi = core.tidy_doi(str(raw))
    allowed = {core.tidy_doi(d).casefold(): core.tidy_doi(d) for d in allowed_dois if d}
    if doi.casefold() not in allowed:
        # 幻觉或越界：绝不采纳，也不把它加进候选列表。
        return None, f'模型给出的 DOI 不在候选列表内，已丢弃（{doi[:60]}）'
    return allowed[doi.casefold()], reason
