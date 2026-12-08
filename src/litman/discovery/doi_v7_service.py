"""V7 async resolver adapter and explicitly invoked exporter.

The new service never exports a job implicitly. Legacy doi_service.run_job
remains available for V6 external clients and its 33 regression tests.
"""
from __future__ import annotations
import csv
import os
from pathlib import Path
import tempfile
import threading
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
                             'semantic_scholar':getattr(cfg,'use_semantic_scholar',True)}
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
