"""V7 async resolver adapter and explicitly invoked exporter.

The new service never exports a job implicitly. Legacy doi_service.run_job
remains available for V6 external clients and its 33 regression tests.
"""
from __future__ import annotations
import csv
import os
import re
from pathlib import Path
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import asdict
from typing import Callable
from . import DOFE_v6 as core
from .doi_session import Session
from .doi_service import Settings
from .doi_storage import SafeCleaner, TechLog


def search_pending(items: list[tuple[str,int,str,core.Reference]], cfg:Settings,
                   on_result:Callable, stop:threading.Event):
    """Only queries supplied version-stamped entries. Callback carries ID+revision+job."""
    if not items:
        return {'finished':0,'cancelled':False,'network':0,'cache':0}
    cfg.validate()
    client=core.client_for(cfg.email,cfg.delay,cfg.timeout,Path(cfg.cache_path),
                           cfg.cache_mib,cfg.cache_days,
                           proxy_url=(getattr(cfg,'proxy_url','') or None))
    base_counts=dict(getattr(client,'counts',{}) or {})
    if hasattr(client,'source_flags'):
        client.source_flags={'europepmc':cfg.use_europepmc,
                             'openalex':cfg.use_openalex,
                             'semantic_scholar':getattr(cfg,'use_semantic_scholar',True),
                             'llm':cfg.use_llm}
    if hasattr(client,'cancel'):
        client.cancel=stop
    completed=0; scheduled=0; pending={}
    def resolve_one(item):
        rid, revision, job_id, ref=item
        candidates=[]
        def collect(_number, supplied):
            candidates[:] = list(supplied)
        try:
            res=core.resolve(ref,client,cfg.use_datacite,collect)
        except Exception as exc:
            res=core.Result(ref.number,'查询失败','',None,'',ref.title,'',
                  type(exc).__name__,ref.raw)
        return rid,revision,job_id,res,candidates
    pool=ThreadPoolExecutor(max_workers=cfg.workers)
    def submit():
        nonlocal scheduled
        if stop.is_set() or scheduled>=len(items):return
        item=items[scheduled];scheduled+=1
        pending[pool.submit(resolve_one,item)]=item
    try:
        for _ in range(min(len(items),cfg.workers)):
            submit()
        while pending:
            done,_=wait(pending,timeout=.15,return_when=FIRST_COMPLETED)
            for future in done:
                pending.pop(future)
                event=future.result()
                completed+=1
                on_result(*event, completed, len(items))
                submit()
    finally:
        pool.shutdown(wait=True)
        client.save()
    counts=getattr(client,'counts',{}) or {}
    return dict(finished=completed,cancelled=stop.is_set(),
                network=counts.get('network',0)-base_counts.get('network',0),
                cache=counts.get('cache',0)-base_counts.get('cache',0),total=len(items),
                cache_warning=getattr(getattr(client,'cache',None),'warning',''))


def llm_confirm_plan(session: Session, cfg: Settings, on_progress=None,
                     stop=None) -> dict:
    """只读地算出 LLM 裁决结果，**不修改 Session**。

    可在工作线程调用：`on_progress` 里如果要做 UI 更新，请自行 `call_from_thread`。
    落地请用 `llm_confirm_pending()`（在 UI 线程执行）。
    """
    from . import doi_llm
    plan = dict(decisions=[], rejected=[], errors=[], cancelled=False,
                eligible=0, checked=0, blocked=0, elapsed=0.0)
    started = time.monotonic()
    if not getattr(cfg, 'use_llm_confirm', False):
        plan['errors'].append('设置中已关闭 LLM 确认')
        return plan
    if not doi_llm.enabled():
        plan['errors'].append('未配置 DOFE_LLM_CMD，跳过')
        return plan
    min_score = float(getattr(cfg, 'llm_confirm_min_score', 0.93))
    min_candidates = max(1, int(getattr(cfg, 'llm_confirm_min_candidates', 1)))
    cap = max(0, int(getattr(cfg, 'llm_confirm_max_entries', 50)))
    eligible = session.llm_eligible(min_score, min_candidates)
    plan['eligible'] = len(eligible)
    if cap:
        eligible = eligible[:cap]
    anchors = [e.ref.title for e in session.entries
               if e.status in ('AUTO_CONFIRMED', 'MANUAL_CONFIRMED') and e.ref.title][:8]
    for index, entry in enumerate(eligible, 1):
        if stop is not None and stop.is_set():
            plan['cancelled'] = True
            break
        if on_progress is not None:
            try:
                on_progress(index, len(eligible))
            except Exception:
                pass
        plan['checked'] += 1
        script_note = entry.result.comment if entry.result else ''
        try:
            doi, reason, verdict = doi_llm.review(entry.ref, entry.candidates, anchors,
                                                  script_note)
        except Exception as exc:          # 适配器故障不能中断整批
            plan['errors'].append(f'{type(exc).__name__}: {exc}'[:120])
            continue
        if verdict == 'confirmed' and doi:
            chosen = next((c for c in entry.candidates
                           if core.tidy_doi(c.get('doi', '')).casefold() == doi.casefold()), {})
            prefix = ('LLM 裁决（推翻脚本：作者不一致，题名/卷页/年份三项一致）：'
                      if chosen.get('author_ok') is False else 'LLM 裁决：')
            plan['decisions'].append(dict(reference_id=entry.reference_id, doi=doi,
                                          note=prefix + (reason or '元数据一致')))
        elif verdict == 'blocked':
            plan['blocked'] += 1
            plan['rejected'].append(dict(reference_id=entry.reference_id,
                                         note='LLM 裁决被拒：' + (reason or '缺硬证据')))
        else:
            plan['rejected'].append(dict(reference_id=entry.reference_id,
                                         note='LLM 未采纳：' + (reason or '无理由')))
    plan['elapsed'] = round(time.monotonic() - started, 1)
    return plan


def llm_apply_plan(session: Session, plan: dict) -> dict:
    """把 `llm_confirm_plan()` 的结果落到 Session。**在 UI 线程调用**。

    返回的 `rejected` 含 `blocked`（两者都属于"未采纳"）；`blocked` 只是子集，
    单独给出是为了提示"模型选了但缺硬证据"这一类。
    """
    confirmed = 0
    errors = list(plan.get('errors') or [])
    for item in plan.get('decisions') or []:
        try:
            session.confirm_with_llm(item['reference_id'], item['doi'], item['note'])
            confirmed += 1
        except (ValueError, RuntimeError) as exc:
            errors.append(f'{type(exc).__name__}: {exc}'[:120])
    for item in plan.get('rejected') or []:
        try:
            session.note_llm_review(item['reference_id'], item['note'])
        except Exception:
            pass
    return dict(checked=plan.get('checked', 0), confirmed=confirmed,
                rejected=len(plan.get('rejected') or []),
                blocked=plan.get('blocked', 0), errors=errors,
                cancelled=plan.get('cancelled', False),
                eligible=plan.get('eligible', 0), elapsed=plan.get('elapsed', 0.0))


def llm_confirm_pending(session: Session, cfg: Settings, on_progress=None,
                        stop=None) -> dict:
    """跑一轮 LLM 裁决并落地（= plan + apply）。**在 UI 线程调用**。

    边界（不可协商）：
    - 只**裁决**，不生成候选：候选必须已由 Crossref/Europe PMC/OpenAlex 返回；
    - 只处理 `Session.llm_eligible()` 选中的条目，阈值与门槛由配置决定；
    - LLM 不可用、超时、输出不合规时保持原状（仍是待核查），绝不猜测。
    - 人工/自动已确认的条目不会被推翻（`llm_eligible` 只看 REVIEW）。
    """
    return llm_apply_plan(session, llm_confirm_plan(session, cfg, on_progress, stop))


_AUTHORISH_TITLE_RE = re.compile(r"^[A-Z][\w’'\-]+,\s*(?:[A-Z]\.?\s*)+(?:et\s+al\.?)?$", re.I)


def title_looks_broken(ref) -> bool:
    """标题是否明显不可用——这类条目的候选是用错误标题查出来的，相似度必然接近 0。"""
    title = re.sub(r'\s+', ' ', (ref.title or '')).strip()
    if not title:
        return True
    if len(title) < 12:
        return True
    if re.search(r'\bet\s+al\b', title, re.I):
        return True
    return bool(_AUTHORISH_TITLE_RE.match(title))


def llm_fallback_targets(session: Session) -> list:
    """需要兜底的条目：没有候选，或者标题明显坏掉，且尚未确认。

    两类都要：
    - 没候选：旧链路连查询都发不出去（解析不出标题），模型是唯一补救；
    - 有候选但标题坏掉：候选是用错误标题查出来的，相似度接近 0，等于白查。
    """
    def usable(entry) -> bool:
        # "只有 DOI、没有任何书目信息"的条目（仅验证登记）没有可推理的内容。
        raw = (entry.ref.raw or '').rstrip('.,; ')
        return bool(raw) and not core.DOI_ONLY_RE.fullmatch(raw)

    return [e for e in session.entries
            if not e.skip and usable(e)
            and (not e.candidates or title_looks_broken(e.ref))
            and e.status in ('NOT_FOUND', 'FAILED', 'REVIEW')]


def _rebuilt_ref(ref, fields: dict):
    """用模型给的书目字段造一条新 Reference（raw 与 DOI 保留）。"""
    def pick(key, current, limit=300):
        value = re.sub(r'\s+', ' ', str(fields.get(key) or '')).strip()
        return value[:limit] if value else current
    year = fields.get('year')
    try:
        year = int(year) if year not in (None, '') else ref.year
    except (TypeError, ValueError):
        year = ref.year
    return core.Reference(ref.number, ref.raw, fields['title'][:320],
                          pick('authors', ref.author), year, list(ref.embedded_dois),
                          pick('journal', ref.journal, 120),
                          pick('volume', ref.volume, 20), pick('pages', ref.pages, 30))


def llm_fallback_plan(session: Session, cfg: Settings, client,
                      on_progress=None, stop=None) -> dict:
    """只读地算出"零候选兜底"方案，**不修改 Session**；可在工作线程调用。

    每条目标条目：模型提 DOI → 逐个回 Crossref/DataCite **直查** → 用注册机构
    返回的真实元数据重算 assess()。模型自报的题名/作者/年份一律丢弃，
    因为那些是它编的；DOI 是否真实存在由注册机构担保。

    只有实体核验通过的候选才进 plan；一条都没核上就什么也不加，保持原状。
    """
    from . import doi_llm
    plan = dict(additions=[], decisions=[], rejected=[], errors=[],
                cancelled=False, eligible=0, checked=0, proposed=0,
                verified=0, reparsed=0, elapsed=0.0)
    started = time.monotonic()
    if not getattr(cfg, 'use_llm_fallback', False):
        plan['errors'].append('设置中已关闭 LLM 兜底')
        return plan
    if not doi_llm.enabled():
        plan['errors'].append('未配置 DOFE_LLM_CMD，跳过兜底')
        return plan
    limit = max(1, min(5, int(getattr(cfg, 'llm_fallback_max_dois', 3))))
    cap = max(0, int(getattr(cfg, 'llm_fallback_max_entries', 30)))
    targets = llm_fallback_targets(session)
    plan['eligible'] = len(targets)
    if cap:
        targets = targets[:cap]
    for index, entry in enumerate(targets, 1):
        if stop is not None and stop.is_set():
            plan['cancelled'] = True
            break
        if on_progress is not None:
            try:
                on_progress(index, len(targets))
            except Exception:
                pass
        plan['checked'] += 1
        # 第一步：标题坏掉就先让模型把字段重新切分识别一遍，再用干净的字段检索。
        # 直接用烂标题让模型猜 DOI，猜出来的候选相似度必然是 0——那正是 v7.6 的现象。
        if title_looks_broken(entry.ref):
            try:
                fields = doi_llm.reparse(entry.ref)
            except Exception as exc:
                plan['errors'].append(f'{type(exc).__name__}: {exc}'[:120])
                fields = None
            if fields:
                plan['reparsed'] += 1
                found = []
                try:
                    result = core.resolve(_rebuilt_ref(entry.ref, fields), client, True,
                                          lambda n, c: found.extend(c))
                except Exception as exc:
                    plan['errors'].append(f'{type(exc).__name__}: {exc}'[:120])
                    result = None
                if result is not None and found:
                    plan['verified'] += sum(1 for c in found if c.get('doi'))
                    prefix = (f"LLM 重识别：题名「{fields['title'][:40]}」；"
                              f"{result.comment or '检索完成'}")
                    plan['additions'].append(dict(
                        reference_id=entry.reference_id, candidates=found,
                        ref_fields=fields, replace=bool(entry.candidates),
                        note=prefix[:300]))
                    if result.status == '已确认' and result.doi:
                        plan['decisions'].append(dict(
                            reference_id=entry.reference_id, doi=result.doi,
                            note=f'LLM 重识别后检索确认（{result.source or "检索"}）：'
                                 f'{result.comment or "元数据一致"}'[:300]))
                    continue
        try:
            proposals = doi_llm.propose(entry.ref, limit)
        except Exception as exc:          # 适配器故障不能中断整批
            plan['errors'].append(f'{type(exc).__name__}: {exc}'[:120])
            continue
        plan['proposed'] += len(proposals)
        if not proposals:
            detail = getattr(doi_llm, 'LAST_ERROR', '')
            plan['rejected'].append(dict(
                reference_id=entry.reference_id,
                note='LLM 兜底：' + (f'调用失败（{detail}）' if detail
                                    else '模型没有给出可用的 DOI')))
            continue
        verified_now = []
        for proposal in proposals[:limit]:
            doi = core.tidy_doi(str(proposal.get('doi') or ''))
            if not core.is_doi(doi):
                continue
            try:
                records = client.lookup_doi(doi)
            except Exception as exc:
                plan['errors'].append(f'{type(exc).__name__}: {exc}'[:120])
                continue
            if not records:
                plan['errors'].append(f'模型提议的 {doi} 在注册机构查不到记录')
                continue
            plan['verified'] += 1
            record = dict(records[0])
            record['source'] = 'LLM 兜底·' + str(record.get('source') or '注册库')
            record['verified'] = True         # 已由注册机构核验，允许走正常确认规则
            record['proposed_by'] = 'llm'
            verified_now.append(record)
        if not verified_now:
            plan['rejected'].append(dict(
                reference_id=entry.reference_id,
                note='LLM 兜底：模型提议的 DOI 均未在注册机构找到记录'))
            continue
        rated = [core.assess(entry.ref, cand) for cand in verified_now]
        best = max(rated, key=lambda x: (x['confirmed'], x['score']))
        plan['additions'].append(dict(
            reference_id=entry.reference_id, candidates=rated,
            note=f'LLM 兜底：模型提议 {len(proposals)} 个，{len(verified_now)} 个通过实体核验'))
        if best['confirmed']:
            plan['decisions'].append(dict(
                reference_id=entry.reference_id, doi=best['doi'],
                note=(f'LLM 兜底：模型提议，经实体核验（{best.get("source", "")}）；'
                      f'题名 {best.get("title_score")}，年份差 {best.get("year_gap")}')))
        else:
            plan['rejected'].append(dict(
                reference_id=entry.reference_id,
                note=(f'LLM 兜底：已补入 {len(verified_now)} 个已核验候选，'
                      f'但未达确认标准（{best.get("title_score")}），待人工')))
    plan['elapsed'] = round(time.monotonic() - started, 1)
    return plan


def llm_fallback_apply(session: Session, plan: dict) -> dict:
    """把 `llm_fallback_plan()` 落到 Session。**在 UI 线程调用**。"""
    errors = list(plan.get('errors') or [])
    added = confirmed = reparsed = 0
    for item in plan.get('additions') or []:
        rid = item['reference_id']
        try:
            # 先写回重识别出的字段，再放候选——顺序反了会让「解析」列与候选对不上。
            if item.get('ref_fields'):
                if session.apply_llm_reparse(rid, item['ref_fields']):
                    reparsed += 1
            if item.get('replace'):
                session.reset_candidates(rid, item['candidates'], item.get('note', ''))
            else:
                session.add_llm_candidates(rid, item['candidates'], item.get('note', ''))
            added += 1
        except (ValueError, RuntimeError) as exc:
            errors.append(f'{type(exc).__name__}: {exc}'[:120])
    for item in plan.get('decisions') or []:
        try:
            session.confirm_with_llm(item['reference_id'], item['doi'],
                                     item.get('note', ''))
            confirmed += 1
        except (ValueError, RuntimeError) as exc:
            errors.append(f'{type(exc).__name__}: {exc}'[:120])
    for item in plan.get('rejected') or []:
        try:
            session.note_llm_review(item['reference_id'], item['note'])
        except Exception:
            pass
    return dict(checked=plan.get('checked', 0), eligible=plan.get('eligible', 0),
                proposed=plan.get('proposed', 0), verified=plan.get('verified', 0),
                reparsed=plan.get('reparsed', 0), added=added, confirmed=confirmed,
                rejected=len(plan.get('rejected') or []), errors=errors,
                cancelled=plan.get('cancelled', False),
                elapsed=plan.get('elapsed', 0.0))


def llm_fallback_pending(session: Session, cfg: Settings, client,
                         on_progress=None, stop=None) -> dict:
    """跑一轮兜底并落地（= plan + apply）。**在 UI 线程调用**。

    边界：只处理"零候选且未确认"的条目；模型提的 DOI 必须经注册机构核验；
    核验不过就不落地，绝不把猜测写进候选。
    """
    return llm_fallback_apply(
        session, llm_fallback_plan(session, cfg, client, on_progress, stop))


def export_session(session: Session, base:Path, audit=True, candidates=True):
    """Explicit export. Stage files first and publish with atomic file replacement.

    Files are wholly written before rename; no automatic cleanup will touch them.
    """
    base=Path(base).expanduser()
    if not base.name:
        raise ValueError('请输入输出文件前缀')
    base.parent.mkdir(parents=True,exist_ok=True)
    names=[base.name+'_dois.txt']
    if audit:names.append(base.name+'_audit.csv')
    if candidates:names.append(base.name+'_candidates.csv')
    entries=session.entries
    with tempfile.TemporaryDirectory(prefix='.dofe_export_',dir=base.parent) as stage:
        tmp=Path(stage)
        (tmp/names[0]).write_text(session.doi_text()+'\n' if session.dois() else '',encoding='utf-8')
        if audit:
            with (tmp/(base.name+'_audit.csv')).open('w',newline='',encoding='utf-8-sig') as f:
                w=csv.writer(f)
                w.writerow(['reference_id','order','status','doi','title','author','year',
                            'source','note','original','decided_by','decision_note'])
                for i,e in enumerate(entries,1):
                    r=e.result
                    w.writerow(core.csv_safe_row([e.reference_id,i,e.status,e.doi,e.ref.title,e.ref.author,e.ref.year or '',
                        r.source if r else '',e.failure or (r.comment if r else ''),e.ref.raw,
                        e.decided_by,e.decision_note]))
        if candidates:
            with (tmp/(base.name+'_candidates.csv')).open('w',newline='',encoding='utf-8-sig') as f:
                w=csv.writer(f)
                w.writerow(['reference_id','order','candidate_order','doi','url','title','authors','year',
                            'kind','source','venue','publisher','score','author_ok','year_gap',
                            'type_ok','publication_ok','excluded'])
                for i,e in enumerate(entries,1):
                    for j,c in enumerate(e.candidates,1):
                        doi=c.get('doi','')
                        w.writerow(core.csv_safe_row([e.reference_id,i,j,doi,'https://doi.org/'+doi if doi else '',
                            c.get('title',''),'; '.join(c.get('authors',[])),c.get('year',''),
                            c.get('kind',''),c.get('source',''),c.get('venue',''),c.get('publisher',''),
                            c.get('score',''),c.get('author_ok',''),c.get('year_gap',''),
                            c.get('type_ok',''),c.get('publication_ok',''),
                            doi.casefold() in e.excluded]))
        # Multi-file transactional publication with rollback if a rename fails.
        backup=tmp/'backup'
        backup.mkdir()
        originals=[]
        published=[]
        try:
            for name in names:
                target=base.parent/name
                if target.exists():
                    os.replace(target,backup/name)
                    originals.append(name)
            for name in names:
                os.replace(tmp/name,base.parent/name)
                published.append(name)
        except OSError:
            for name in published:
                try:(base.parent/name).unlink()
                except OSError:pass
            for name in originals:
                try:os.replace(backup/name,base.parent/name)
                except OSError:pass
            raise
    session.export_succeeded()
    return [str(base.parent/name) for name in names]
