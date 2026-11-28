"""DOI Finder v7 ephemeral, versioned, order-preserving source of truth.

Never writes to disk. Every asynchronous result must carry the original job ID
and reference revision; stale results cannot restore invalidated DOIs.
"""
from __future__ import annotations
from dataclasses import dataclass, field
import re
from uuid import uuid4
from . import DOFE_v6 as core

CONFIRMED = {'AUTO_CONFIRMED', 'MANUAL_CONFIRMED'}
_UNSET = object()

@dataclass
class Entry:
    reference_id: str
    ref: core.Reference
    revision: int = 0
    status: str = 'UNSEARCHED'
    result: core.Result | None = None
    candidates: list[dict] = field(default_factory=list)
    manual_doi: str = ''
    excluded: set[str] = field(default_factory=set)
    failure: str = ''
    job_id: str = ''
    skip: bool = False
    # v7.3：谁做的确认决策。'auto' 规则命中 / 'human' 人工点击 / 'llm' 模型裁决。
    # 状态值不变（仍是 MANUAL_CONFIRMED），所以复制、导出、统计全部照旧可用。
    decided_by: str = ''
    decision_note: str = ''

    @property
    def doi(self):
        if self.status == 'MANUAL_CONFIRMED':
            return self.manual_doi
        if self.status == 'AUTO_CONFIRMED' and self.result:
            return self.result.doi
        return ''

class Session:
    def __init__(self):
        self.entries: list[Entry] = []
        self.job_state = 'IDLE'
        self.job_id = ''
        self.result_revision = 0
        self.last_complete_copy_revision: int | None = None
        self.last_export_revision: int | None = None
        self.selected: set[str] = set()

    def assert_editable(self):
        if self.job_state != 'IDLE':
            raise RuntimeError('任务运行或停止期间不能改变输入和解析字段')

    def _changed(self):
        self.result_revision += 1

    def replace(self, refs: list[core.Reference]):
        self.assert_editable()
        self.entries = []
        self.selected.clear()
        self.append(refs)
        self.last_complete_copy_revision = None
        self.last_export_revision = None

    def append(self, refs: list[core.Reference]):
        self.assert_editable()
        for r in refs:
            self.entries.append(Entry(uuid4().hex, r))
        if refs:
            self._changed()

    def edit(self, rid: str, *, title=None, author=None, year=_UNSET, raw=None, skip=None):
        self.assert_editable()
        e = self.get(rid)
        if raw is not None:
            r = core.make_reference(e.ref.number, raw)
            if title is not None or author is not None or year is not _UNSET:
                r.title = title if title is not None else r.title
                r.author = author if author is not None else r.author
                r.year = year if year is not _UNSET else r.year
        else:
            r = core.Reference(e.ref.number, e.ref.raw,
                title if title is not None else e.ref.title,
                author if author is not None else e.ref.author,
                year if year is not _UNSET else e.ref.year,
                list(e.ref.embedded_dois),
                # 期刊/卷/页来自解析，编辑标题不应把它们丢掉。
                e.ref.journal, e.ref.volume, e.ref.pages)
        changed = r != e.ref
        if changed:
            e.ref = r
            e.revision += 1
            e.status = 'STALE'
            e.result = None
            e.candidates.clear()
            e.manual_doi = ''
            e.excluded.clear()
            e.failure = ''
            e.job_id = ''
            e.decided_by = ''
            e.decision_note = ''
            self._changed()
        # Skipping is an exclusion decision, not a metadata change: it must not
        # discard a verified DOI, or toggling it twice loses the result.
        if skip is not None and skip != e.skip:
            e.skip = skip
            self._changed()
        return e

    def split(self, rid: str, raw_parts: list[str]):
        self.assert_editable()
        if len(raw_parts) < 2 or not all(x.strip() for x in raw_parts):
            raise ValueError('拆分至少需要两段非空文献')
        idx = self.index(rid)
        old = self.entries[idx]
        # First piece retains original identity but is invalidated.
        self.edit(rid, raw=raw_parts[0])
        # Boundary change must invalidate even when the first piece happens to match.
        if old.status != 'STALE':
            old.revision += 1; old.status = 'STALE'; old.result = None
            old.candidates.clear(); old.manual_doi = ''; self._changed()
        self.entries[idx+1:idx+1] = [Entry(uuid4().hex, core.make_reference('', x)) for x in raw_parts[1:]]
        self._changed()

    def merge(self, rids: list[str]):
        self.assert_editable()
        if len(rids) < 2:
            raise ValueError('合并至少需要两条')
        indices = [self.index(i) for i in rids]
        if indices != list(range(min(indices), min(indices) + len(indices))):
            raise ValueError('只能按显示顺序合并相邻文献')
        first = self.entries[indices[0]]
        raw = '\n'.join(self.entries[i].ref.raw for i in indices)
        self.edit(first.reference_id, raw=raw)
        if first.status != 'STALE':
            first.revision += 1; first.status='STALE';first.result=None;first.candidates.clear(); first.manual_doi='';self._changed()
        for i in reversed(indices[1:]):
            self.selected.discard(self.entries[i].reference_id)
            del self.entries[i]
        self._changed()

    def get(self, rid: str):
        return next(e for e in self.entries if e.reference_id == rid)

    def index(self, rid: str):
        return next(i for i, e in enumerate(self.entries) if e.reference_id == rid)

    def start(self, retry_failed=False):
        self.assert_editable()
        eligible = {'FAILED'} if retry_failed else {'UNSEARCHED','STALE','CANCELLED_PENDING'}
        pending = [e for e in self.entries if not e.skip and e.status in eligible]
        if not pending:
            return []
        self.job_state = 'RUNNING'
        self.job_id = uuid4().hex
        for e in pending:
            e.status = 'IN_FLIGHT'
            e.job_id = self.job_id
        return [(e.reference_id, e.revision, self.job_id, e.ref) for e in pending]

    def stopping(self):
        if self.job_state == 'RUNNING':
            self.job_state = 'STOPPING'

    def finish(self):
        for e in self.entries:
            if e.job_id == self.job_id and e.status == 'IN_FLIGHT':
                e.status = 'CANCELLED_PENDING'
        self.job_state = 'IDLE'
        self.job_id = ''

    def apply(self, rid, revision, job_id, result: core.Result, candidates=None):
        e = self.get(rid)
        if (self.job_state not in ('RUNNING','STOPPING') or e.job_id != job_id
                or self.job_id != job_id or e.revision != revision or e.status != 'IN_FLIGHT'):
            return False
        e.result = result
        e.candidates = list(candidates or [])
        e.failure = result.comment if result.status == '查询失败' else ''
        e.manual_doi = ''
        e.decided_by = ''
        e.decision_note = ''
        e.excluded.clear()
        e.status = {'已确认':'AUTO_CONFIRMED','待核查':'REVIEW','未找到':'NOT_FOUND',
                    '查询失败':'FAILED','仅验证登记':'REVIEW'}.get(result.status, 'REVIEW')
        self._changed()
        return True

    def confirm(self, rid: str, doi: str):
        self.assert_editable()
        e = self.get(rid)
        norm_doi = core.tidy_doi(doi)
        if norm_doi not in {core.tidy_doi(c.get('doi','')) for c in e.candidates}:
            raise ValueError('只能人工确认当前候选列表中有来源的 DOI')
        if not core.is_doi(norm_doi):
            raise ValueError('DOI 格式无效')
        if norm_doi.casefold() in e.excluded:
            raise ValueError('候选已经排除；请先撤销排除')
        if e.status not in ('REVIEW','MANUAL_CONFIRMED','AUTO_CONFIRMED'):
            raise ValueError('当前条目无可确认的有效候选')
        if e.status != 'MANUAL_CONFIRMED' or e.manual_doi != norm_doi:
            e.manual_doi = norm_doi
            e.status = 'MANUAL_CONFIRMED'
            e.decided_by = 'human'
            e.decision_note = ''
            self._changed()

    def llm_eligible(self, min_score: float = 0.0, min_candidates: int = 1):
        """可交给 LLM 审查的条目：所有待核查条目（至少有一个可用候选）。

        v7.4 起默认不再按分数设卡：模型是独立审查者，脚本的否定结论正是它要复核的对象。
        `min_score` / `min_candidates` 保留为成本闸门——想省钱时再往回调。
        """
        out = []
        for e in self.entries:
            if e.skip or e.status != 'REVIEW':
                # 只处理待核查：人工/自动已确认的条目绝不能被模型推翻。
                continue
            usable = [c for c in e.candidates
                      if c.get('doi') and (c.get('title_score') or 0) >= min_score
                      and core.tidy_doi(c['doi']).casefold() not in e.excluded]
            if len(usable) >= min_candidates:
                out.append(e)
        return out

    def apply_llm_reparse(self, rid: str, fields: dict) -> bool:
        """把模型重新识别出的书目字段写回条目。

        只覆盖模型确实给出的字段；`raw` 原样保留，所以「原文」列仍是 PDF 里
        那一坨，只有「解析」结果变干净——出问题还能对照。
        """
        e = self.get(rid)
        title = re.sub(r'\s+', ' ', str((fields or {}).get('title') or '')).strip()
        if not title:
            return False
        def pick(key, current, limit=300):
            value = re.sub(r'\s+', ' ', str((fields or {}).get(key) or '')).strip()
            return value[:limit] if value else current
        year = (fields or {}).get('year')
        try:
            year = int(year) if year not in (None, '') else e.ref.year
        except (TypeError, ValueError):
            year = e.ref.year
        e.ref = core.Reference(
            e.ref.number, e.ref.raw, title[:320],
            pick('authors', e.ref.author), year, list(e.ref.embedded_dois),
            pick('journal', e.ref.journal, 120),
            pick('volume', e.ref.volume, 20), pick('pages', e.ref.pages, 30))
        self._changed()
        return True

    def reset_candidates(self, rid: str, candidates: list[dict], note: str = ''):
        """用一组新候选**替换**旧候选（重识别后重新检索的结果）。

        旧候选是用错误标题查出来的，留着只会误导人工核对。
        """
        e = self.get(rid)
        if e.status in CONFIRMED:
            raise ValueError('已确认的条目不再替换候选')
        fresh, seen = [], set()
        for cand in candidates or []:
            doi = core.tidy_doi(str(cand.get('doi') or ''))
            if not core.is_doi(doi) or doi.casefold() in seen:
                continue
            seen.add(doi.casefold())
            fresh.append({**cand, 'doi': doi})
        e.candidates = fresh
        e.excluded.clear()
        e.manual_doi = ''
        e.decided_by = ''
        e.failure = ''
        e.status = 'REVIEW'
        if note:
            e.decision_note = re.sub(r'\s+', ' ', str(note or ''))[:300]
        self._changed()
        return e

    def add_llm_candidates(self, rid: str, candidates: list[dict], note: str = ''):
        """把兜底得到的新候选并入条目（只加候选、不确认）。

        只接受"还没有任何候选、也未被确认"的条目：NOT_FOUND / FAILED / 空候选 REVIEW。
        加入后状态统一成 REVIEW——现在确实有候选可核了。
        与 confirm_with_llm 同理，不调用 assert_editable：这是流水线收尾阶段
        自己写的中间结果，不是用户编辑。
        """
        e = self.get(rid)
        if e.status in CONFIRMED:
            raise ValueError('已确认的条目不需要补充候选')
        if e.candidates:
            raise ValueError('条目已有候选，应由裁决链路处理')
        seen = {core.tidy_doi(c.get('doi', '')).casefold() for c in e.candidates}
        fresh = []
        for cand in candidates or []:
            doi = core.tidy_doi(str(cand.get('doi') or ''))
            if not core.is_doi(doi) or doi.casefold() in seen:
                continue
            seen.add(doi.casefold())
            fresh.append({**cand, 'doi': doi})
        if not fresh:
            return e
        e.candidates = fresh
        e.status = 'REVIEW'
        e.failure = ''          # 已经有候选可核，旧的"查询失败"文案不再成立
        if note:
            e.decision_note = re.sub(r'\s+', ' ', str(note or ''))[:300]
        self._changed()
        return e

    def confirm_with_llm(self, rid: str, doi: str, note: str = ''):
        """落盘 LLM 裁决结果。状态复用 MANUAL_CONFIRMED，来源记在 decided_by。

        刻意不调用 assert_editable()：UI 在任务收尾（job_state 仍为 RUNNING）时
        才应用裁决，要求 IDLE 会让每一次确认都失败——v7.4 就是这样把 LLM 链路
        整个废掉的。安全性由"只接受待核查条目 + DOI 必须在候选列表内"保证。
        """
        e = self.get(rid)
        norm_doi = core.tidy_doi(doi)
        available = {core.tidy_doi(c.get('doi', '')).casefold() for c in e.candidates}
        if norm_doi.casefold() not in available:
            raise ValueError('只能确认候选列表中已有的 DOI')
        if not core.is_doi(norm_doi):
            raise ValueError('DOI 格式无效')
        if norm_doi.casefold() in e.excluded:
            raise ValueError('候选已经排除')
        if e.status != 'REVIEW':
            # 人工/规则已确认的条目不接受模型裁决，避免覆盖人的判断。
            raise ValueError('只有待核查条目可以接受模型裁决')
        e.manual_doi = norm_doi
        e.status = 'MANUAL_CONFIRMED'
        e.decided_by = 'llm'
        e.decision_note = re.sub(r'\s+', ' ', str(note or ''))[:300]
        self._changed()
        return e

    def note_llm_review(self, rid: str, note: str):
        """记录"LLM 看过但没采纳"的理由，不改状态、不触碰修订号。

        不调用 assert_editable：这条链路是流水线自己在收尾阶段调用的，
        那时 job_state 还是 RUNNING；若要求 IDLE，所有备注都写不进去。
        """
        e = self.get(rid)
        e.decision_note = re.sub(r'\s+', ' ', str(note or ''))[:300]
        return e

    def undo(self, rid):
        self.assert_editable()
        e = self.get(rid)
        if e.status == 'MANUAL_CONFIRMED':
            e.manual_doi = ''
            e.decided_by = ''
            e.decision_note = ''
            e.status = 'REVIEW'  # manual decision never implicitly becomes automatic
            self._changed()

    def exclude(self, rid, doi):
        self.assert_editable()
        e = self.get(rid)
        norm_doi=core.tidy_doi(doi)
        if norm_doi not in {core.tidy_doi(c.get('doi','')) for c in e.candidates}:
            raise ValueError('不能排除不存在的候选')
        e.excluded.add(norm_doi.casefold())
        if e.doi.casefold() == norm_doi.casefold():
            e.manual_doi = ''
            e.status = 'REVIEW'
        self._changed()

    def selection(self, rids: list[str]):
        self.selected = set(rids)

    def dois(self, rids: set[str] | None = None):
        seen = set()
        out = []
        for e in self.entries:
            if rids is not None and e.reference_id not in rids:
                continue
            doi = core.tidy_doi(e.doi)
            if e.status in CONFIRMED and core.is_doi(doi) and doi.casefold() not in seen:
                out.append(doi)
                seen.add(doi.casefold())
        return out

    def doi_text(self, rids=None):
        return '\n'.join(self.dois(rids))

    def copy_succeeded(self, all_confirmed=False):
        if all_confirmed:
            self.last_complete_copy_revision = self.result_revision

    def export_succeeded(self):
        self.last_export_revision = self.result_revision

    @property
    def unsaved_confirmed(self):
        return (bool(self.dois()) and self.last_complete_copy_revision != self.result_revision
                and self.last_export_revision != self.result_revision)
