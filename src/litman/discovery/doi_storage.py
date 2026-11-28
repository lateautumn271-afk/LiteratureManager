"""Strictly scoped portable storage, bounded public metadata cache, and cleanup.

Never traverses user export/input directories or follows reparse points/symlinks.

v2.0（ADR-0001）：DOFE 的 `.doi_finder_data/` 已被收编进 LiteratureManager 既有的
7 个便携子目录——设置进 `config/dofe_settings.json`、元数据缓存进
`cache/dofe_metadata.json`、技术日志进 `logs/dofe_technical.log`。任何代码路径都
不再创建 `.doi_finder_data/` 隐藏目录；未绑定便携根时退到系统临时目录下的受控
子目录，绝不往源码树里写。
"""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
import time
from datetime import datetime, timezone

# --------------------------------------------------------------------------- #
# 便携存储定位（ADR-0001）
#
# 模块级 Path 常量曾经写死为 `<module>/.doi_finder_data`，那会污染源码树、
# 也与 LiteratureManager 的便携根原则冲突。现在改为「先绑定，再取值」：
#   * 绑定后  -> 复用既有 7 个便携子目录（不新增第八个目录）；
#   * 未绑定  -> 系统临时目录下的受控子目录（仓库源码树永远保持干净）。
# 所有取路径的入口都走下面三个函数，构造函数不再捕获导入时刻的路径。
# --------------------------------------------------------------------------- #
_UNBOUND_ROOT = Path(tempfile.gettempdir()) / 'litman-discovery-unbound'
_ROOT_STATE: dict = {'root': _UNBOUND_ROOT}

# 收编后的固定文件名：与 ADR-0001 写死，不允许调用方各自发明。
CONFIG_NAME = 'dofe_settings.json'
CACHE_NAME = 'dofe_metadata.json'
LOG_NAME = 'dofe_technical.log'


def portable_root() -> Path:
    """当前生效的便携根（未绑定时为临时目录下的受控根）。"""
    return _ROOT_STATE['root']


def config_file() -> Path:
    return portable_root() / 'config' / CONFIG_NAME


def cache_file() -> Path:
    return portable_root() / 'cache' / CACHE_NAME


def log_file() -> Path:
    return portable_root() / 'logs' / LOG_NAME


def bind_portable_paths(paths) -> dict:
    """把 DOFE 存储指向一个既有便携根（accepts PortablePaths 或纯路径）。

    只做三件事：记下根、确保 config/cache/logs 存在、返回映射好的三个路径。
    不迁移、不删除、不创建 `.doi_finder_data/`。
    """
    root = Path(getattr(paths, 'root', paths)).expanduser()
    try:
        root = root.resolve()
    except OSError as exc:  # 盘符消失等
        raise ValueError('便携根无法解析：%s' % root) from exc
    if root.exists() and not root.is_dir():
        raise ValueError('便携根不是目录：%s' % root)
    for sub in ('config', 'cache', 'logs'):
        (root / sub).mkdir(parents=True, exist_ok=True)
    _ROOT_STATE['root'] = root
    return {'root': root, 'config': config_file(), 'cache': cache_file(), 'log': log_file()}


def is_bound() -> bool:
    """是否已绑定到真实便携根（供测试与 UI 区分临时兜底）。"""
    return _ROOT_STATE['root'] != _UNBOUND_ROOT


def _root_for(path, explicit=None) -> Path:
    """一个受管路径的归属根：显式 > 便携根（若路径在其下）> 路径自身目录。"""
    if explicit is not None:
        return Path(explicit)
    bound = _ROOT_STATE['root']
    target = Path(os.path.abspath(str(path)))
    if target == os.path.abspath(str(bound)) or str(target).startswith(
            os.path.abspath(str(bound)) + os.sep):
        return bound
    return target.parent


def __getattr__(name):
    """兼容旧读取方式：``doi_storage.CACHE_FILE`` 始终反映当前绑定。"""
    if name == 'ROOT':
        return portable_root()
    if name == 'CACHE_FILE':
        return cache_file()
    if name == 'CONFIG_FILE':
        return config_file()
    if name == 'LOG_FILE':
        return log_file()
    raise AttributeError('module %r has no attribute %r' % (__name__, name))


DEFAULT_CACHE_MIB = 50
DEFAULT_CACHE_DAYS = 30
DEFAULT_LOG_MIB = 5
DEFAULT_LOG_DAYS = 14

# A 404 is a temporary fact: re-check it after a day instead of after ttl_days.
NEGATIVE_TTL = 86400
# Fixed overhead of the schema/checksum envelope plus per-key JSON quoting.
ENVELOPE_BYTES = 96
# One record can never be larger than this; sanitize_response already caps the
# payload well below it, so anything bigger is corrupt or crafted.
MAX_ENTRY_BYTES = 64 * 1024
CACHED_DOI_RE = re.compile(r'^10\.\d{4,9}/\S{1,512}$')

# The complete Crossref/DataCite JSON response MUST NOT be persisted.
CROSSREF_FIELDS = {'DOI','title','author','published','published-print','published-online','issued',
                   'type','container-title','publisher','volume','issue','page'}
DATACITE_FIELDS = {'doi','titles','publicationYear','creators','types','publisher'}

def sanitize_response(data: dict) -> dict:
    """Nested allowlists ensure affiliations, abstracts, IDs and arbitrary API fields
    are not persisted, including unexpected fields inside permitted containers.
    """
    if not isinstance(data, dict):
        return {}
    if 'message' in data:
        msg = data.get('message') or {}
        if not isinstance(msg, dict):
            return {}
        def crossref(work):
            if not isinstance(work, dict):return {}
            out = {k:work[k] for k in ('DOI','type','publisher','volume','issue','page')
                   if k in work and isinstance(work[k],(str,int,float))}
            for k in ('title','container-title'):
                if isinstance(work.get(k),list):
                    out[k]=[v[:1024] for v in work[k][:2] if isinstance(v,str)]
            for k in ('published','published-print','published-online','issued'):
                value=work.get(k)
                if isinstance(value,dict) and isinstance(value.get('date-parts'),list):
                    out[k]={'date-parts':value['date-parts'][:1]}
            if isinstance(work.get('author'),list):
                out['author']=[{k:person[k][:256] for k in ('name','given','family')
                                if isinstance(person.get(k),str)} for person in work['author'][:32]
                               if isinstance(person,dict)]
            return out
        if isinstance(msg.get('items'),list):
            return {'message': {'items':[crossref(x) for x in msg['items'][:12]]}}
        return {'message':crossref(msg),'message-type':data.get('message-type','work')}
    if 'resultList' in data:
        # Europe PMC (resultType=lite): only the bibliographic fields we query with.
        listing = data.get('resultList')
        items = listing.get('result') if isinstance(listing, dict) else None
        if not isinstance(items, list):
            return {}
        def epmc(x):
            if not isinstance(x, dict):
                return {}
            out = {}
            for k in ('doi','title','authorString','pubYear','journalTitle',
                      'journalVolume','pageInfo','source'):
                value = x.get(k)
                if isinstance(value, int):
                    out[k] = value
                elif isinstance(value, str):
                    out[k] = value[:1024]
            return out
        return {'resultList': {'result': [epmc(x) for x in items[:12]]}}
    if 'results' in data:
        # OpenAlex /works: keep DOI, title, year, type and one author name list.
        items = data.get('results')
        if not isinstance(items, list):
            return {}
        def openalex(x):
            if not isinstance(x, dict):
                return {}
            out = {}
            if isinstance(x.get('doi'), str):
                out['doi'] = x['doi'][:1024]
            if isinstance(x.get('title'), str):
                out['title'] = x['title'][:1024]
            if isinstance(x.get('publication_year'), int):
                out['publication_year'] = x['publication_year']
            if isinstance(x.get('type'), str):
                out['type'] = x['type'][:64]
            names = []
            for a in (x.get('authorships') or [])[:32]:
                if not isinstance(a, dict):
                    continue
                author = a.get('author')
                name = author.get('display_name') if isinstance(author, dict) else None
                if isinstance(name, str):
                    names.append({'author': {'display_name': name[:256]}})
            if names:
                out['authorships'] = names
            location = x.get('primary_location')
            source = location.get('source') if isinstance(location, dict) else None
            venue = source.get('display_name') if isinstance(source, dict) else None
            if isinstance(venue, str):
                out['primary_location'] = {'source': {'display_name': venue[:256]}}
            return out
        return {'results': [openalex(x) for x in items[:12]]}
    if 'data' in data:
        val=data['data']
        def small(d):
            if not isinstance(d,dict):return {}
            attr=d.get('attributes') or {}
            if not isinstance(attr,dict):attr={}
            a={}
            for k in ('doi','publisher'):
                if isinstance(attr.get(k),str):a[k]=attr[k][:1024]
            if isinstance(attr.get('publicationYear'),int):
                a['publicationYear']=attr['publicationYear']
            if isinstance(attr.get('titles'),list):
                a['titles']=[{'title':x['title'][:1024]} for x in attr['titles'][:2]
                             if isinstance(x,dict) and isinstance(x.get('title'),str)]
            if isinstance(attr.get('creators'),list):
                a['creators']=[{k:c[k][:256] for k in ('name','givenName','familyName')
                               if isinstance(c.get(k),str)} for c in attr['creators'][:32]
                               if isinstance(c,dict)]
            if isinstance(attr.get('types'),dict):
                a['types']={k:attr['types'][k] for k in ('resourceTypeGeneral',)
                            if isinstance(attr['types'].get(k),str)}
            return {'id':d.get('id',''),'attributes':a}
        if isinstance(val,list):return {'data':[small(d) for d in val[:12]]}
        if isinstance(val,dict):return {'data':small(val)}
    return {}

def _cache_payload(records: dict) -> bytes:
    return json.dumps(records, ensure_ascii=False, separators=(',', ':'),
                      sort_keys=True).encode('utf-8')

def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()[:32]

def _entry_size(record) -> int:
    try:
        return len(json.dumps(record, ensure_ascii=False,
                              separators=(',', ':')).encode('utf-8')) + 16
    except (TypeError, ValueError):
        return MAX_ENTRY_BYTES

def _cached_dois(clean: dict):
    """Yield every DOI carried by a sanitized response."""
    values = []
    msg = clean.get('message')
    if isinstance(msg, dict):
        items = msg.get('items')
        values.extend(items if isinstance(items, list) else [msg])
    data = clean.get('data')
    if isinstance(data, dict):
        values.append(data)
    elif isinstance(data, list):
        values.extend(data)
    for item in values:
        if not isinstance(item, dict):
            continue
        attributes = item.get('attributes')
        for holder in (item, attributes if isinstance(attributes, dict) else {}):
            for key in ('DOI', 'doi'):
                if key in holder:
                    yield holder[key]

def _dois_plausible(clean: dict) -> bool:
    for doi in _cached_dois(clean):
        if doi in (None, ''):
            continue
        if not isinstance(doi, str) or not CACHED_DOI_RE.match(doi.strip()):
            return False
    return True

def _trusted_response(raw):
    """The cache file is untrusted input: re-apply the write-side allowlist and
    reject records carrying a syntactically impossible DOI."""
    if not isinstance(raw, dict):
        return None
    if not raw:
        return {}  # cached "not found" is a value, not a payload
    clean = sanitize_response(raw)
    if not clean or not _dois_plausible(clean):
        return None
    return clean


def _is_link(path: Path) -> bool:
    try:
        st=path.lstat()
        if stat.S_ISLNK(st.st_mode):return True
        # Windows NTFS junctions and other reparse points.
        return bool(getattr(st, 'st_file_attributes', 0) & 0x400)
    except FileNotFoundError:
        return False

def guarded(path: Path, root: Path = None) -> None:
    """Reject path escaping root, links anywhere inside the managed tree.

    ``root`` defaults to the currently bound portable root (fail closed): a path
    outside it is refused rather than silently treated as its own root.
    """
    root = portable_root() if root is None else Path(root)
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    if path != root and root not in path.parents:
        raise ValueError('存储路径超出程序管理目录')
    current = path
    while current != root.parent:
        if _is_link(current):
            raise ValueError('拒绝访问符号链接或目录联接')
        if current == root: break
        current = current.parent

def atomic_write(path: Path, content: bytes, root: Path = None):
    root = portable_root() if root is None else Path(root)
    guarded(path,root)
    path.parent.mkdir(parents=True,exist_ok=True)
    guarded(path,root)
    tmp = path.with_name('.' + path.name + '.writing')
    guarded(tmp,root)
    try:
        with tmp.open('wb') as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if tmp.exists() and not _is_link(tmp):
            tmp.unlink()

class MetadataCache:
    """Cache keyed by request URI, storing ONLY whitelisted public bibliographic metadata."""
    def __init__(self,path:Path=None,max_mib:int=DEFAULT_CACHE_MIB,ttl_days:int=DEFAULT_CACHE_DAYS):
        self.path=Path(path) if path is not None else cache_file()
        self.root=_root_for(self.path)
        self.max_bytes=int(max_mib)*1048576
        self.ttl=int(ttl_days)*86400
        self.records={}
        self._sizes={}
        self.lock=threading.RLock()
        self.warning=''
        self.integrity='unknown'
        try:
            guarded(self.path,self.root)
            if self.path.is_file():
                self._load()
        except (OSError,ValueError,TypeError) as exc:
            self.warning=f'无法读取元数据缓存：{type(exc).__name__}'
        self.trim()

    def _load(self):
        raw=json.loads(self.path.read_text(encoding='utf-8'))
        entries=raw.get('entries') if isinstance(raw,dict) else None
        if not isinstance(raw,dict) or raw.get('schema') != 7 or not isinstance(entries,dict):
            self.warning='旧版或无效缓存已忽略（不会清理旧文件）'
            return
        expected=raw.get('checksum')
        if isinstance(expected,str) and expected:
            if expected != _digest(_cache_payload(entries)):
                # A spliced or hand-edited cache could otherwise inject a wrong
                # DOI that downstream code reports as "auto-confirmed".
                self.integrity='failed'
                self.warning='缓存完整性校验失败，本次不使用旧缓存（文件未删除）'
                return
            self.integrity='ok'
        else:
            self.integrity='missing'
            self.warning='缓存缺少完整性校验值，已按旧格式读取'
        self.records=entries

    def get(self,key):
        with self.lock:
            d=self.records.get(key)
            if not isinstance(d,dict):return None
            ttl=NEGATIVE_TTL if d.get('neg') else self.ttl
            if time.time()-d.get('at',0)>ttl:
                self.records.pop(key,None)
                self._sizes.pop(key,None)
                return None
            d['used']=time.time()
            raw=d.get('response')
        return _trusted_response(raw)

    def put(self,key,data,negative:bool=False):
        with self.lock:
            clean=sanitize_response(data)
            # 无法识别的响应结构绝不入缓存：否则会被当成"命中但为空"，
            # 在 TTL 内持续抑制该数据源的真实结果。
            if not clean and data:
                self.warning='接口返回了未识别的结构，本次不写入缓存'
                return
            now=time.time()
            record={'at':now,'used':now,'response':clean}
            if negative:record['neg']=True
            size=_entry_size(record)
            if size>MAX_ENTRY_BYTES:return
            self.records[key]=record
            self._sizes[key]=size
            self.trim()

    def _encoded(self):
        payload=_cache_payload(self.records)
        return ('{"schema":7,"checksum":"'+_digest(payload)+'","entries":'+
                payload.decode('utf-8')+'}').encode('utf-8')

    def trim(self):
        with self.lock:
            now=time.time()
            expired=[]
            for key,value in self.records.items():
                if not isinstance(value,dict) or not isinstance(value.get('at'),(float,int)):
                    expired.append(key);continue
                ttl=NEGATIVE_TTL if value.get('neg') else self.ttl
                if not 0 <= now-value['at'] <= ttl:expired.append(key)
            for key in expired:
                self.records.pop(key,None)
                self._sizes.pop(key,None)
            # Sizes are maintained incrementally by put(); a mismatch means the
            # record map was replaced from outside (tests, legacy loads).
            if len(self._sizes)!=len(self.records) or any(k not in self._sizes for k in self.records):
                self._sizes={k:_entry_size(v) for k,v in self.records.items()}
            if not self.records:return
            total=ENVELOPE_BYTES+sum(self._sizes.values())
            if total<=self.max_bytes:return
            # Batched LRU eviction: one pass to 85% of the budget instead of
            # re-serialising the entire cache after every single deletion.
            target=int(self.max_bytes*0.85)
            for key in sorted(self.records,key=lambda k:self.records[k].get('used',self.records[k]['at'])):
                if total<=target or len(self.records)<=1:break
                total-=self._sizes.get(key,0)
                self.records.pop(key,None)
                self._sizes.pop(key,None)
            # The estimate above is deliberately generous, so this exact pass
            # normally does not run at all; when it does it drops 10% at a time.
            while self.records and len(self._encoded())>self.max_bytes:
                victims=sorted(self.records,key=lambda k:self.records[k].get(
                    'used',self.records[k]['at']))[:max(1,len(self.records)//10)]
                for key in victims:
                    self.records.pop(key,None)
                    self._sizes.pop(key,None)

    def save(self):
        with self.lock:
            self.trim()
            try:
                atomic_write(self.path,self._encoded(),self.root)
                return True
            except (OSError, ValueError) as exc:
                self.warning=f'缓存不可写（已使用内存模式）：{type(exc).__name__}'
                return False

class TechLog:
    def __init__(self,path=None,max_mib=DEFAULT_LOG_MIB,retention_days=DEFAULT_LOG_DAYS):
        self.path=Path(path) if path is not None else log_file()
        self.root=_root_for(self.path)
        self.max_bytes=int(max_mib)*1048576
        self.days=int(retention_days)

    def event(self,kind:str,count:int=0,code:int|None=None):
        # Intentionally do not accept freeform text, user path or reference content.
        if kind not in {'start','finish','cancel','http_error','cache_error','export_error','ui_error'}:
            return
        now=datetime.now(timezone.utc)
        payload=json.dumps({'utc':now.isoformat(timespec='seconds'),
                            'event':kind,'count':int(count),'http':int(code) if code else None})
        try:
            guarded(self.path,self.root)
            current=[]
            if self.path.is_file():
                for line in self.path.read_text(encoding='utf-8').splitlines():
                    try:
                        item=json.loads(line)
                        recorded=datetime.fromisoformat(item['utc'])
                        if ((now-recorded).total_seconds() <= self.days*86400 and
                                item.get('event') in {'start','finish','cancel','http_error',
                                                      'cache_error','export_error','ui_error'}):
                            current.append(line)
                    except (ValueError,TypeError,KeyError):
                        continue
            current.append(payload)
            data=('\n'.join(current)+'\n').encode('utf-8')
            while len(data) > self.max_bytes and len(current)>1:
                current.pop(0)
                data=('\n'.join(current)+'\n').encode('utf-8')
            if len(data) <= self.max_bytes:
                atomic_write(self.path,data,self.root)
        except (OSError,ValueError,TypeError):
            pass

@dataclass
class CleanupItem:
    category:str
    path:Path
    size:int

class SafeCleaner:
    """Precise allowlist: no generic recursive deletion and no user export cleanup.

    受管对象只有两个：元数据缓存与技术日志。收编到便携根后文件名是
    `cache/dofe_metadata.json` / `logs/dofe_technical.log`；旧布局的
    `cache/metadata.json` / `logs/technical.log` 仍按同一规则识别，便于老根迁移期
    间清理，但绝不触碰任何其它文件。
    """

    def __init__(self,root=None):
        self.root=Path(root) if root is not None else portable_root()

    def _managed(self):
        """[(category, path)]：受管对象的完整白名单（新旧两种命名并列）。"""
        return [('cache',self.root/'cache'/CACHE_NAME),
                ('cache',self.root/'cache'/'metadata.json'),
                ('logs',self.root/'logs'/LOG_NAME),
                ('logs',self.root/'logs'/'technical.log')]

    def preview(self, cache_days=DEFAULT_CACHE_DAYS,log_days=DEFAULT_LOG_DAYS,advanced=False):
        out=[]
        for category,p in self._managed():
            try:
                guarded(p,self.root)
                if not p.is_file():continue
                age=(time.time()-p.stat().st_mtime)/86400
                if advanced or age >= (cache_days if category == 'cache' else log_days):
                    out.append(CleanupItem(category,p,p.stat().st_size))
            except (OSError,ValueError):
                continue
        return out

    def cleanup(self,items:list[CleanupItem]):
        freed=0; count=0;failed=0
        allowed={p for _c,p in self._managed()}
        for item in items:
            try:
                if item.category not in ('cache','logs') or item.path not in allowed:
                    raise ValueError('非管理对象')
                guarded(item.path,self.root)
                size=item.path.stat().st_size
                item.path.unlink()
                count+=1; freed+=size
            except (OSError, ValueError):
                failed+=1
        return dict(deleted=count,freed_bytes=freed,failed=failed)
