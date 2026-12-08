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
        for name in ('use_europepmc', 'use_openalex'):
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
SECRET_ENV_NAMES = ('DOFE_S2_KEY',)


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
                               'openalex': cfg.use_openalex}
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
                  '网络请求':client.counts['network']-base_counts.get('network',0),
                  '缓存命中':client.counts['cache']-base_counts.get('cache',0)})
    return dict(mode=mode, counts=stats, files=paths, results=ordered,
                cancelled=cancelled, warnings=warnings, strategy=strategy)
