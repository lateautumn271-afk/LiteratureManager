#!/usr/bin/env python3
"""Reusable, headless job orchestration for DOI Finder v6.

The service never imports Textual. CLI, number-menu and TUI share this engine.
"""
from __future__ import annotations

import csv
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import DOFE_v6 as core

from . import doi_storage
from .doi_storage import DEFAULT_CACHE_DAYS, DEFAULT_CACHE_MIB, atomic_write, SafeCleaner
STYLES = ('auto', 'numbered', 'paragraph', 'line')


@dataclass
class Settings:
    email: str = ''
    reference_style: str = 'auto'
    workers: int = 4
    delay: float = 0.0
    timeout: float = 12.0
    limit: int = 0
    use_datacite: bool = True
    use_europepmc: bool = True
    use_openalex: bool = True
    # v7.10：Semantic Scholar。默认开，但没有 DOFE_S2_KEY 时链里不会出现这一步。
    use_semantic_scholar: bool = True
    use_llm: bool = False
    # v7.3：LLM 裁决。默认开启但无效——未配置 DOFE_LLM_CMD 时整条链路静默跳过。
    use_llm_confirm: bool = True
    # v7.4：默认不再设分数卡（模型是独立审查者）；这两项现在只是成本闸门。
    llm_confirm_min_score: float = 0.0
    llm_confirm_min_candidates: int = 1
    llm_confirm_max_entries: int = 50
    # v7.6：零候选兜底。模型提 DOI，注册机构核验，核验过才进候选。
    use_llm_fallback: bool = True
    llm_fallback_max_entries: int = 30
    llm_fallback_max_dois: int = 3
    # v2.0：默认输出位置跟随便携根（reports/dois），不再写当前工作目录。
    output_dir: str = field(default_factory=lambda: str(doi_storage.portable_root() / 'reports' / 'dois'))
    # 缓存路径同样在实例化时取当前绑定，绑定便携根之后新建的 Settings 自动落在
    # <portable_root>/cache/dofe_metadata.json。
    cache_path: str = field(default_factory=lambda: str(doi_storage.cache_file()))
    cache_mib: int = DEFAULT_CACHE_MIB
    cache_days: int = DEFAULT_CACHE_DAYS
    # v2.0 Q11：与 PortableConfig.proxy_url 共享同一个代理串。留空 = 跟随系统代理
    # / Mihomo TUN；只影响本进程的 opener，绝不改系统设置、不关 TLS 校验。
    proxy_url: str = ''

    def validate(self) -> 'Settings':
        if self.reference_style not in STYLES:
            raise ValueError('分段模式须为 auto / numbered / paragraph / line')
        if not 1 <= int(self.workers) <= 12:
            raise ValueError('并发线程数须为 1 到 12')
        if not 0 <= float(self.delay) <= 120:
            raise ValueError('请求间隔须为 0 到 120 秒')
        if not 1 <= float(self.timeout) <= 120:
            raise ValueError('请求超时须为 1 到 120 秒')
        if not 0 <= int(self.limit) <= 100000:
            raise ValueError('最多处理条目数须为非负整数；0 表示不限')
        if not 1 <= int(self.cache_mib) <= 1024 or not 1 <= int(self.cache_days) <= 3650:
            raise ValueError('缓存容量 1–1024 MiB，有效期 1–3650 天')
        if not isinstance(self.use_datacite, bool):
            raise ValueError('DataCite 开关应为 true 或 false')
        if not isinstance(self.use_semantic_scholar, bool):
            raise ValueError('Semantic Scholar 开关应为 true 或 false')
        if not 0.0 <= float(self.llm_confirm_min_score) <= 1.0:
            raise ValueError('LLM 审查的标题相似度门槛须在 0.0–1.0 之间（0 表示不设卡）')
        if not 1 <= int(self.llm_confirm_min_candidates) <= 8:
            raise ValueError('LLM 审查的候选数门槛须在 1–8 之间')
        if not 0 <= int(self.llm_confirm_max_entries) <= 100000:
            raise ValueError('LLM 裁决条数上限须为非负整数')
        if not 0 <= int(self.llm_fallback_max_entries) <= 100000:
            raise ValueError('LLM 兜底条数上限须为非负整数')
        if not 1 <= int(self.llm_fallback_max_dois) <= 5:
            raise ValueError('LLM 兜底每条最多提议 1–5 个 DOI')
        for name in ('use_europepmc', 'use_openalex', 'use_llm', 'use_llm_confirm',
                     'use_llm_fallback'):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f'{name} 开关应为 true 或 false')
        if not self.output_dir.strip() or not self.cache_path.strip():
            raise ValueError('输出位置和缓存路径不能为空')
        if '\x00' in self.output_dir or '\x00' in self.cache_path:
            raise ValueError('文件路径包含无效字符')
        # 代理串与 PortableConfig 用同一套规则：只认 http(s)、拒明文凭证。
        from ..portable import normalize_proxy_url
        self.proxy_url = normalize_proxy_url(self.proxy_url) or ''
        return self


def load_settings(path: Path = None) -> Settings:
    path = Path(path) if path is not None else doi_storage.config_file()
    if not path.is_file():
        return Settings()
    try:
        raw = json.loads(path.read_text(encoding='utf-8-sig'))
        if not isinstance(raw, dict):
            raise ValueError('配置根节点须为对象')
        allowed = {f.name for f in fields(Settings)}
        result = Settings(**{k: v for k, v in raw.items() if k in allowed})
        return result.validate()
    except (ValueError, TypeError, OSError) as exc:
        raise ValueError(f'配置文件读取失败：{exc}；可将其改名后重新启动恢复默认值') from exc


def save_settings(settings: Settings, path: Path = None) -> None:
    settings.validate()
    path = Path(path) if path is not None else doi_storage.config_file()
    payload = asdict(settings)
    _reject_secret_material(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)


# 凭证只从环境变量读、只在调用时用；配置文件里出现任何一条都视为错误。
SECRET_ENV_NAMES = ('DOFE_S2_KEY', 'DOFE_LLM_API_KEY')


def _reject_secret_material(payload: dict) -> None:
    """配置落盘前的双重防线：敏感键名 + 环境变量明文值。"""
    from ..portable import find_sensitive
    hits = find_sensitive(payload)
    if hits:
        raise ValueError('配置里出现敏感字段，拒绝写入：%s' % ', '.join(hits))
    text = json.dumps(payload, ensure_ascii=False)
    for name in SECRET_ENV_NAMES:
        value = os.environ.get(name) or ''
        if len(value) >= 8 and value in text:
            raise ValueError('配置内容包含环境变量 %s 的明文值，拒绝写入' % name)


def safe_out_prefix(cfg: Settings, stamp: str | None = None) -> Path:
    out = Path(cfg.output_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    # high resolution to avoid two jobs overwriting outputs
    return out / ('result_' + (stamp or datetime.now().strftime('%Y%m%d_%H%M%S_%f')))


def parse_preview(text: str, cfg: Settings) -> tuple[list[core.Reference],list[str],str]:
    entries, warnings, strategy = core.split_reference_entries(text, cfg.reference_style)
    refs = [core.make_reference(num, raw) for num, raw in entries]
    if cfg.limit and len(refs) > cfg.limit:
        warnings.append(f'启用了最多处理 {cfg.limit} 条限制：已识别 {len(refs)} 条，'
                        f'其余 {len(refs)-cfg.limit} 条未进入会话。')
        refs = refs[:cfg.limit]
    return refs, warnings, strategy


def export_parsed(prefix: Path, refs: list[core.Reference], warnings: list[str], mode: str) -> dict:
    target = prefix.parent / (prefix.name + '_parsed.csv')
    with target.open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.DictWriter(stream, fieldnames=['number','author','year','title','kind','embedded_dois','original'])
        writer.writeheader()
        for r in refs:
            writer.writerow(core.csv_row(dict(number=r.number, author=r.author, year=r.year or '', title=r.title,
                                 kind=core.infer_reference_kind(r.raw), embedded_dois='; '.join(r.embedded_dois),
                                 original=r.raw)))
    return dict(file=str(target), count=len(refs), warnings=warnings, strategy=mode)


def llm_confirm_results(refs: list[core.Reference], ordered: list[core.Result],
                        candidates: dict, cfg: Settings) -> int:
    """CLI / 数字菜单路径的 LLM 裁决（与 TUI 共用同一套门槛）。

    就地改写 `ordered` 里"待核查"且候选达标的条目；返回确认条数。
    """
    from . import doi_llm
    if not getattr(cfg, 'use_llm_confirm', False) or not doi_llm.enabled():
        return 0
    min_score = float(getattr(cfg, 'llm_confirm_min_score', 0.93))
    min_candidates = max(1, int(getattr(cfg, 'llm_confirm_min_candidates', 1)))
    cap = max(0, int(getattr(cfg, 'llm_confirm_max_entries', 50)))
    by_number = {ref.number: ref for ref in refs}
    anchors = [r.title for r in ordered if r.status == '已确认' and r.title][:8]
    confirmed = 0
    for index, result in enumerate(ordered):
        if cap and confirmed >= cap:
            break
        if result.status != '待核查':
            continue
        ref = by_number.get(result.number)
        if ref is None:
            continue
        usable = [c for c in (candidates.get(result.number) or [])
                  if c.get('doi') and (c.get('title_score') or 0) >= min_score]
        if len(usable) < min_candidates:
            continue
        try:
            doi, reason, verdict = doi_llm.review(ref, usable, anchors, result.comment or '')
        except Exception:
            continue
        if verdict != 'confirmed' or not doi:
            if verdict == 'blocked':
                ordered[index] = replace(
                    result, comment=(result.comment + '；LLM 裁决被拒：' + reason)[:300])
            continue
        ordered[index] = replace(
            result, status='已确认', doi=doi, source='LLM 裁决',
            comment='LLM 裁决（候选 ' + str(len(usable)) + ' 个）：' + (reason or '元数据一致'))
        confirmed += 1
    return confirmed


def llm_fallback_results(refs: list[core.Reference], ordered: list[core.Result],
                         candidates: dict, cfg: Settings, client) -> tuple[int, int]:
    """CLI / 数字菜单路径的零候选兜底：模型提 DOI → 注册机构核验 → 重算 assess。

    返回 (自动确认条数, 补入候选的条数)。核验通过的候选一律写进 `candidates`，
    即使没自动确认也不会丢——人工仍可在结果里点确认。
    """
    from . import doi_llm
    if not getattr(cfg, 'use_llm_fallback', False) or not doi_llm.enabled():
        return 0, 0
    limit = max(1, min(5, int(getattr(cfg, 'llm_fallback_max_dois', 3))))
    cap = max(0, int(getattr(cfg, 'llm_fallback_max_entries', 30)))
    by_number = {ref.number: ref for ref in refs}
    confirmed = added = handled = 0
    for index, result in enumerate(ordered):
        if cap and handled >= cap:
            break
        if result.status == '已确认' or candidates.get(result.number):
            continue
        ref = by_number.get(result.number)
        if ref is None:
            continue
        handled += 1
        # 标题坏掉的条目：先让模型重新切分识别，再用干净的字段检索。
        if getattr(cfg, 'use_llm_reparse', True):
            try:
                from .doi_v7_service import title_looks_broken, _rebuilt_ref
            except Exception:
                title_looks_broken = _rebuilt_ref = None
            if title_looks_broken is not None and title_looks_broken(ref):
                try:
                    fields = doi_llm.reparse(ref)
                except Exception:
                    fields = None
                if fields:
                    found = []
                    try:
                        fresh = core.resolve(_rebuilt_ref(ref, fields), client, True,
                                             lambda n, c: found.extend(c))
                    except Exception:
                        fresh = None
                    if fresh is not None and found:
                        candidates[result.number] = found
                        added += 1
                        ordered[index] = replace(
                            fresh, comment=(f'LLM 重识别：题名「{fields["title"][:40]}」；'
                                            f'{fresh.comment or ""}')[:300])
                        ref = _rebuilt_ref(ref, fields)
                        if fresh.status == '已确认':
                            confirmed += 1
                            continue
                        continue
        try:
            proposals = doi_llm.propose(ref, limit)
        except Exception:
            continue
        if not proposals:
            detail = getattr(doi_llm, 'LAST_ERROR', '')
            reason = (f'调用失败（{detail}）' if detail else '模型没有给出可用的 DOI')
            ordered[index] = replace(
                result, comment=(result.comment + '；LLM 兜底：' + reason)[:300])
            continue
        verified = []
        for proposal in proposals[:limit]:
            doi = core.tidy_doi(str(proposal.get('doi') or ''))
            if not core.is_doi(doi):
                continue
            try:
                records = client.lookup_doi(doi)
            except Exception:
                continue
            if not records:
                continue
            record = dict(records[0])
            record['source'] = 'LLM 兜底·' + str(record.get('source') or '注册库')
            record['verified'] = True
            record['proposed_by'] = 'llm'
            verified.append(record)
        if not verified:
            ordered[index] = replace(
                result, comment=(result.comment
                                 + '；LLM 兜底：模型提议的 DOI 均未在注册机构找到记录')[:300])
            continue
        rated = [core.assess(ref, cand) for cand in verified]
        candidates[result.number] = rated
        added += 1
        best = max(rated, key=lambda x: (x['confirmed'], x['score']))
        if best['confirmed']:
            ordered[index] = replace(
                result, status='已确认', doi=best['doi'], score=best['score'],
                source=best.get('source') or 'LLM 兜底', title=ref.title,
                matched_title=best.get('title') or '',
                comment=(f'LLM 兜底：模型提议，经注册机构核验；题名 {best.get("title_score")}，'
                         f'年份差 {best.get("year_gap")}')[:300])
            confirmed += 1
        else:
            ordered[index] = replace(
                result, status='待核查', doi='',
                comment=(result.comment + f'；LLM 兜底：已补入 {len(rated)} 个已核验候选，'
                         f'未达确认标准（{best.get("title_score")}）')[:300])
    return confirmed, added


def run_job(text: str, cfg: Settings, mode: str = 'search',
            on_progress: Callable[[int,int,core.Result],None] | None = None,
            cancel: threading.Event | None = None,
            out_prefix: Path | None = None) -> dict:
    """Run parsing / extraction / online DOI verification, returning artifact paths.

    on_progress is called from a background thread, and should dispatch to UI.
    Cancellation is cooperative: current network calls finish, no new work is submitted.
    """
    cfg.validate()
    if mode not in ('search','parse','extract'):
        raise ValueError('未知作业类型')
    cancel = cancel or threading.Event()
    prefix = out_prefix or safe_out_prefix(cfg)
    prefix.parent.mkdir(parents=True, exist_ok=True)
    if mode == 'extract':
        dois = core.extract_dois(text)
        output = prefix.parent / (prefix.name + '_dois.txt')
        output.write_text('\n'.join(dois) + ('\n' if dois else ''), encoding='utf-8-sig')
        return dict(mode=mode, counts={'原文 DOI':len(dois)}, files=[str(output)], results=[],
                    cancelled=False, warnings=['仅提取原文现有 DOI，未经真实性验证。'])
    refs, warnings, strategy = parse_preview(text,cfg)
    if mode == 'parse':
        report=export_parsed(prefix, refs, warnings, strategy)
        return dict(mode=mode, counts={'识别':len(refs)}, files=[report['file']],
                    results=[], cancelled=False, warnings=warnings, strategy=strategy,
                    refs=refs)
    if not refs:
        raise ValueError('没有识别到参考文献；请检查输入文本或分段模式')
    client = core.client_for(cfg.email, cfg.delay, cfg.timeout, Path(cfg.cache_path).expanduser(),
                             cfg.cache_mib, cfg.cache_days,
                             proxy_url=(getattr(cfg, 'proxy_url', '') or None))
    base_counts = dict(getattr(client, 'counts', {}) or {})
    if hasattr(client, 'source_flags'):
        client.source_flags = {'europepmc': cfg.use_europepmc,
                               'openalex': cfg.use_openalex, 'llm': cfg.use_llm}
    if hasattr(client, 'cancel'):
        client.cancel = cancel
    results: dict[int,core.Result] = {}
    candidates: dict[str,list[dict]] = {}
    candidates_lock = threading.Lock()
    def collect(num, items):
        with candidates_lock:
            candidates[num]=items
    pending = {}
    next_index = 0
    finished = 0
    cancelled = False
    pool = ThreadPoolExecutor(max_workers=cfg.workers)
    def submit_next():
        nonlocal next_index
        if next_index >= len(refs) or cancel.is_set():
            return False
        i = next_index
        next_index += 1
        pending[pool.submit(core.resolve, refs[i], client, cfg.use_datacite, collect)] = i
        return True
    try:
        for _ in range(min(cfg.workers, len(refs))):
            submit_next()
        while pending:
            done, _ = wait(pending, timeout=0.3, return_when=FIRST_COMPLETED)
            for future in done:
                idx = pending.pop(future)
                try:
                    res = future.result()
                except Exception as ex:
                    r=refs[idx]
                    res=core.Result(r.number,'查询失败','',None,'',r.title,'',
                                    f'{type(ex).__name__}: {ex}',r.raw)
                results[idx]=res
                finished+=1
                if on_progress:
                    on_progress(finished,len(refs),res)
                submit_next()
            if cancel.is_set():
                cancelled=True
                # stop queueing new tasks; already active tasks will finish for a clean shutdown
    finally:
        pool.shutdown(wait=True)
        client.save()
    ordered=[results[i] for i in sorted(results)]
    llm_confirmed = llm_confirm_results(refs, ordered, candidates, cfg)
    llm_fallback_confirmed, llm_fallback_added = llm_fallback_results(
        refs, ordered, candidates, cfg, client)
    confirmed=[]
    seen=set()
    for r in ordered:
        if r.status == '已确认' and r.doi and r.doi.casefold() not in seen:
            confirmed.append(r.doi)
            seen.add(r.doi.casefold())
    # Export all partial results even when cancelled.
    core.export(str(prefix), ordered, confirmed, quiet=True)
    core.export_review(str(prefix), ordered, candidates, quiet=True)
    paths=[str(prefix) + s for s in ('_dois.txt','_audit.csv','_candidates.csv','_review_queue.csv')]
    registered=[]
    seen_registered=set()
    for r in ordered:
        if r.status == '仅验证登记' and r.doi and r.doi.casefold() not in seen_registered:
            registered.append(r.doi)
            seen_registered.add(r.doi.casefold())
    if registered:
        registered_path=Path(str(prefix)+'_registered_only.txt')
        registered_path.write_text('\n'.join(registered)+'\n', encoding='utf-8-sig')
        paths.append(str(registered_path))
    stats={status:sum(r.status==status for r in ordered) for status in
           ('已确认','待核查','未找到','查询失败','仅验证登记')}
    stats.update({'识别':len(refs),'已处理':len(ordered),'不同 DOI 数':len(confirmed),
                  '其中 LLM 裁决':llm_confirmed,
                  '其中 LLM 兜底':llm_fallback_confirmed,
                  'LLM 兜底补入候选':llm_fallback_added,
                  '网络请求':client.counts['network']-base_counts.get('network',0),
                  '缓存命中':client.counts['cache']-base_counts.get('cache',0)})
    return dict(mode=mode, counts=stats, files=paths, results=ordered,
                cancelled=cancelled, warnings=warnings, strategy=strategy)
