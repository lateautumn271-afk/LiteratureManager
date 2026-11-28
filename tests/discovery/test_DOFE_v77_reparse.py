"""v7.7：截图里那三条的根因修复 + 让模型重新切分识别（reparse）。

三条真实事故：
  #46  混排作者块 "Wagner, R. W., … Cooperman B. S. & Nishikura K. A."（有的段没逗号）
       → 作者块在中途断掉，后半截被当成标题
  #32  行内页眉 "… Medicine (2026) 58:382 – 395"（破折号两侧有空格）没被剥离
       → 年份被劫持成 2026，作者与标题全空
  #52  NLM 作者块成立但尾部没解析出来（DOI 剥离后页码丢失）
       → publication_markers 把整句当成作者，标题只剩 "McKee, A"，相似度 0.076
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch


from litman.discovery import DOFE_v6 as core
from litman.discovery import doi_llm
from litman.discovery.doi_service import Settings
from litman.discovery.doi_session import Session
from litman.discovery.doi_v7_service import (llm_fallback_apply, llm_fallback_plan,
                            llm_fallback_targets, title_looks_broken)

REF_46 = ('Wagner, R. W., Smith, J. E., Cooperman B. S. & Nishikura K. A. A double-stranded '
          'RNA unwinding activity introduces structural alterations by means of adenosine to '
          'inosine conversions in mammalian cells and Xenopus eggs. Proc. Nat. Acad. Sci. USA '
          '86, 2647–2651 (1989).')
REF_32 = ('Basilio, C., Wahba, A. J., Lengyel, P., Speyer, J. F. & Ochoa, S. Synthetic '
          'polynucleotides and the amino acid code. V. Proc. Natl. Acad. Sci. USA 48, 613–616 '
          '(1962). D.J. Min et al. 391 Experimental & Molecular Medicine (2026) 58:382 – 395')
REF_52 = ('McKee, A. E. et al. A genome-wide in situ hybridization map of RNA-binding proteins '
          'reveals anatomically restricted expression in the developing mouse brain. BMC Dev '
          'Biol. 5, https://doi.org/10.1186/1471-213X-5-14 (2005).')

TITLE_52 = ('A genome-wide in situ hybridization map of RNA-binding proteins reveals '
            'anatomically restricted expression in the developing mouse brain')

STUB = '''import json, os, sys
raw = sys.stdin.read()
open(os.environ["DOFE_STUB_PROMPT_FILE"], "w", encoding="utf-8").write(raw)
mode = os.environ.get("DOFE_REPARSE_MODE", "good")
if mode == "garbage":
    print(json.dumps({"title": "n/a"}))
elif mode == "author":
    print(json.dumps({"title": "McKee, A"}))
elif mode == "wrapped":
    inner = json.dumps({"title": os.environ["DOFE_STUB_TITLE"], "authors": "McKee, A. E. et al.",
                        "year": 2005, "journal": "BMC Dev Biol", "volume": "5", "pages": "14"})
    print(json.dumps({"type": "result", "result": inner}))
else:
    print(json.dumps({"title": os.environ["DOFE_STUB_TITLE"], "authors": "McKee, A. E. et al.",
                      "year": 2005, "journal": "BMC Dev Biol", "volume": "5", "pages": "14"}))
'''


def broken_ref(raw=REF_52):
    """手工构造"标题坏掉"的条目：v7.7 之后 REF_52 已经能正确解析，
    所以这里不能再依赖 make_reference，必须显式给一个烂标题。"""
    return core.Reference('1', raw, 'McKee, A', '', 2005, [])


class ParserFixTests(unittest.TestCase):
    """三条截图原文，逐条钉住修复后的字段。"""

    def test_46_mixed_author_list(self):
        ref = core.make_reference('1', REF_46)
        self.assertEqual(ref.author, 'Wagner, R. W., Smith, J. E., Cooperman B. S. & Nishikura K. A.')
        self.assertTrue(ref.title.startswith('A double-stranded RNA unwinding activity'))
        self.assertEqual((ref.year, ref.volume, ref.pages), (1989, '86', '2647–2651'))

    def test_32_running_head_with_spaced_page_range(self):
        ref = core.make_reference('1', REF_32)
        self.assertEqual(ref.author, 'Basilio, C., Wahba, A. J., Lengyel, P., Speyer, J. F. & Ochoa, S.')
        self.assertTrue(ref.title.startswith('Synthetic polynucleotides and the amino acid code'))
        # 年份必须来自条目本身，不是页眉里的 (2026)
        self.assertEqual(ref.year, 1962)
        self.assertEqual((ref.journal, ref.volume), ('Proc. Natl. Acad. Sci. USA', '48'))

    def test_52_author_block_without_tail(self):
        ref = core.make_reference('1', REF_52)
        self.assertEqual(ref.author, 'McKee, A. E. et al.')
        self.assertEqual(ref.title, TITLE_52)
        self.assertEqual(ref.year, 2005)

    def test_spaced_page_range_variants_are_all_stripped(self):
        for tail in ('58:382 – 395', '58:382–395', '58:382-395', '58:382 –395'):
            body = ('Author A. A title long enough. Journal of Tests 12, 1–9 (1999). '
                    f'D.J. Min et al. 391 Experimental & Molecular Medicine (2026) {tail}')
            cleaned = core._drop_inline_furniture(body)
            self.assertNotIn('2026', cleaned, tail)
            self.assertNotIn('Experimental', cleaned, tail)

    def test_legit_tail_is_not_mistaken_for_a_running_head(self):
        # 正常条目结尾是 "刊名 卷, 页 (年)"，不是 "刊名 (年) 卷:页"，不能被剥掉
        body = ('Birney, E. et al. Identification and analysis of functional elements in 1% of '
                'the human genome by the ENCODE pilot project. Nature 447, 799–816 (2007).')
        self.assertEqual(core._drop_inline_furniture(body), body)


class TitleLooksBrokenTests(unittest.TestCase):
    def check(self, title, expected):
        ref = core.Reference('1', 'x', title, '', None, [])
        self.assertEqual(title_looks_broken(ref), expected, title)

    def test_cases(self):
        self.check('', True)                       # 没解析出来
        self.check('McKee, A', True)               # 作者串被当成标题
        self.check('McKee, A. E. et al.', True)
        self.check('Tn7', True)                    # 太短
        self.check(TITLE_52, False)
        self.check('A virocentric perspective on the evolution of life', False)


class ParseReparseTests(unittest.TestCase):
    def test_accepts_a_clean_payload(self):
        fields = doi_llm.parse_reparse(dict(title=TITLE_52, authors='McKee, A. E.',
                                            year=2005, journal='BMC Dev Biol', volume='5', pages='14'))
        self.assertEqual(fields['title'], TITLE_52)
        self.assertEqual(fields['year'], 2005)

    def test_rejects_author_string_as_title(self):
        self.assertIsNone(doi_llm.parse_reparse(dict(title='McKee, A', year=2005)))
        self.assertIsNone(doi_llm.parse_reparse(dict(title='McKee, A. E. et al.', year=2005)))

    def test_rejects_footer_fragments_in_title(self):
        self.assertIsNone(doi_llm.parse_reparse(dict(title='Page 3 of 10 and more text here')))
        self.assertIsNone(doi_llm.parse_reparse(dict(title='see doi 10.1/x for details')))

    def test_bad_year_is_dropped_not_guessed(self):
        fields = doi_llm.parse_reparse(dict(title=TITLE_52, year=27))
        self.assertIsNone(fields['year'])
        fields = doi_llm.parse_reparse(dict(title=TITLE_52, year=2647))
        self.assertIsNone(fields['year'])

    def test_publisher_is_not_a_journal(self):
        self.assertEqual(doi_llm.parse_reparse(dict(title=TITLE_52, journal='Springer'))['journal'], '')

    def test_unwraps_json_inside_result(self):
        inner = json.dumps(dict(title=TITLE_52, year=2005))
        self.assertEqual(doi_llm.parse_reparse({'type': 'result', 'result': inner})['title'], TITLE_52)


class ReparseSubprocessTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = pathlib.Path(self.dir.name)
        stub = self.root / 'stub.py'
        stub.write_text(STUB, encoding='utf-8')
        self.prompt_file = self.root / 'prompt.txt'
        env = {doi_llm.CMD_ENV: f'"{sys.executable}" "{stub}"',
               'DOFE_STUB_PROMPT_FILE': str(self.prompt_file),
               'DOFE_STUB_TITLE': TITLE_52,
               'DOFE_REPARSE_MODE': 'good'}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reparse_returns_fields_and_prompt_carries_raw(self):
        fields = doi_llm.reparse(core.make_reference('1', REF_52))
        self.assertEqual(fields['title'], TITLE_52)
        prompt = self.prompt_file.read_text(encoding='utf-8')
        self.assertIn('Raw:', prompt)
        self.assertIn('McKee', prompt)
        self.assertIn('NEVER', prompt.upper().replace('never', 'NEVER') + prompt)

    def test_garbage_output_gives_none_and_a_reason(self):
        os.environ['DOFE_REPARSE_MODE'] = 'garbage'
        self.assertIsNone(doi_llm.reparse(core.make_reference('1', REF_52)))
        self.assertTrue(doi_llm.LAST_ERROR)

    def test_author_shaped_title_is_rejected(self):
        os.environ['DOFE_REPARSE_MODE'] = 'author'
        self.assertIsNone(doi_llm.reparse(core.make_reference('1', REF_52)))

    def test_wrapped_result_payload_is_unwrapped(self):
        os.environ['DOFE_REPARSE_MODE'] = 'wrapped'
        self.assertEqual(doi_llm.reparse(core.make_reference('1', REF_52))['title'], TITLE_52)


class SessionReparseTests(unittest.TestCase):
    def session_with_broken_entry(self):
        ref = broken_ref()
        session = Session()
        session.append([ref])
        rid, revision, job, _ = session.start()[0]
        session.apply(rid, revision, job,
                      core.Result('1', '待核查', '', 0, '', 'McKee, A', '', '标题太短', ref.raw),
                      [dict(doi='10.1186/1471-213x-5-14', title='x', year=2005,
                            title_score=0.076, author_ok=True, year_gap=0, type_ok=True)])
        session.finish()
        return session, rid

    def test_reparse_writes_fields_but_keeps_raw(self):
        session, rid = self.session_with_broken_entry()
        raw_before = session.entries[0].ref.raw
        ok = session.apply_llm_reparse(rid, dict(title=TITLE_52, authors='McKee, A. E. et al.',
                                                 year=2005, journal='BMC Dev Biol', volume='5'))
        self.assertTrue(ok)
        ref = session.entries[0].ref
        self.assertEqual(ref.title, TITLE_52)
        self.assertEqual(ref.journal, 'BMC Dev Biol')
        self.assertEqual(ref.raw, raw_before)      # 原文不动，仍可追溯

    def test_reparse_without_title_is_refused(self):
        session, rid = self.session_with_broken_entry()
        self.assertFalse(session.apply_llm_reparse(rid, dict(title='  ')))

    def test_reset_candidates_replaces_the_bad_query_results(self):
        session, rid = self.session_with_broken_entry()
        session.reset_candidates(rid, [dict(doi='10.1186/1471-213x-5-14', title=TITLE_52,
                                            year=2005, title_score=1.0, author_ok=True,
                                            year_gap=0, type_ok=True)])
        entry = session.entries[0]
        self.assertEqual(len(entry.candidates), 1)
        self.assertEqual(entry.status, 'REVIEW')
        self.assertEqual(entry.decided_by, '')

    def test_reset_refuses_on_confirmed_entry(self):
        session, rid = self.session_with_broken_entry()
        session.confirm_with_llm(rid, '10.1186/1471-213x-5-14')
        with self.assertRaises(ValueError):
            session.reset_candidates(rid, [])


class FallbackReparseTests(unittest.TestCase):
    """兜底先重识别、再检索：不再拿烂标题直接猜 DOI。"""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = pathlib.Path(self.dir.name)
        self.settings = Settings(output_dir=str(self.root), cache_path=str(self.root / 'c.json'))
        stub = self.root / 'stub.py'
        stub.write_text(STUB, encoding='utf-8')
        env = {doi_llm.CMD_ENV: f'"{sys.executable}" "{stub}"',
               'DOFE_STUB_PROMPT_FILE': str(self.root / 'p.txt'),
               'DOFE_STUB_TITLE': TITLE_52,
               'DOFE_REPARSE_MODE': 'good'}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def broken_session(self):
        ref = broken_ref()
        session = Session()
        session.append([ref])
        rid, revision, job, _ = session.start()[0]
        session.apply(rid, revision, job,
                      core.Result('1', '待核查', '', 0, '', 'McKee, A', '', '标题太短', ref.raw),
                      [dict(doi='10.1186/1471-213x-5-14', title='x', year=2005,
                            title_score=0.076, author_ok=True, year_gap=0, type_ok=True)])
        session.finish()
        return session, rid

    def test_broken_title_entry_with_candidates_is_targeted(self):
        session, rid = self.broken_session()
        self.assertEqual(len(llm_fallback_targets(session)), 1)

    def test_reparse_then_search_confirms(self):
        session, rid = self.broken_session()
        found = [dict(doi='10.1186/1471-213x-5-14', title=TITLE_52, year=2005, years=[2005],
                      source='Crossref', kind='journal-article', venue='BMC Dev Biol',
                      publisher='', volume='5', issue='1', page='14', title_score=1.0,
                      author_ok=True, year_gap=0, type_ok=True, confirmed=True, score=100)]
        result = core.Result('1', '已确认', '10.1186/1471-213x-5-14', 100, 'Crossref',
                             TITLE_52, TITLE_52, '标题、作者、出版年份匹配', REF_52)

        def fake_resolve(ref, client, use_datacite=True, callback=None):
            self.assertEqual(ref.title, TITLE_52)      # 用的是重识别后的标题
            if callback:
                callback('1', found)
            return result

        with patch.object(core, 'resolve', side_effect=fake_resolve):
            plan = llm_fallback_plan(session, self.settings, client=object())
        self.assertEqual(plan['reparsed'], 1)
        self.assertEqual(len(plan['decisions']), 1)
        self.assertEqual(plan['decisions'][0]['doi'], '10.1186/1471-213x-5-14')

        report = llm_fallback_apply(session, plan)
        entry = session.entries[0]
        self.assertEqual(report['confirmed'], 1)
        self.assertEqual(entry.status, 'MANUAL_CONFIRMED')
        self.assertEqual(entry.decided_by, 'llm')
        self.assertEqual(entry.ref.title, TITLE_52)     # 解析列不再是 "McKee, A"

    def test_reparse_result_below_threshold_replaces_candidates(self):
        session, rid = self.broken_session()
        found = [dict(doi='10.1186/1471-213x-5-14', title='something else entirely',
                      year=1999, years=[1999], source='Crossref', kind='journal-article',
                      venue='', publisher='', volume='1', issue='', page='1', title_score=0.31,
                      author_ok=False, year_gap=6, type_ok=True, confirmed=False, score=20)]
        result = core.Result('1', '待核查', '', 20, 'Crossref', TITLE_52, 'something else',
                             '标题相似度不足', REF_52)
        with patch.object(core, 'resolve',
                          side_effect=lambda ref, client, use_datacite=True, callback=None:
                          (callback('1', found) if callback else None) or result):
            plan = llm_fallback_plan(session, self.settings, client=object())
        self.assertEqual(plan['decisions'], [])
        report = llm_fallback_apply(session, plan)
        entry = session.entries[0]
        self.assertEqual(report['added'], 1)
        self.assertEqual(entry.ref.title, TITLE_52)
        # 旧候选（0.076 那条）被换掉，不是叠加
        self.assertEqual([c['title'] for c in entry.candidates], ['something else entirely'])

    def test_reparse_failure_falls_back_to_doi_proposal(self):
        os.environ['DOFE_REPARSE_MODE'] = 'garbage'
        session, rid = self.broken_session()
        called = {}

        def fake_resolve(ref, client, use_datacite=True, callback=None):
            called['resolve'] = True
            return core.Result('1', '未找到', '', None, '', ref.title, '', '', ref.raw)

        class NoRegistry:
            def lookup_doi(self, doi):
                return []

        with patch.object(core, 'resolve', side_effect=fake_resolve):
            plan = llm_fallback_plan(session, self.settings, client=NoRegistry())
        self.assertNotIn('resolve', called)     # 重识别失败 → 不检索
        self.assertEqual(plan['reparsed'], 0)

    def test_disabled_switch_still_skips_everything(self):
        session, rid = self.broken_session()
        plan = llm_fallback_plan(session, self.settings.__class__(
            output_dir=str(self.root), cache_path=str(self.root / 'c.json'),
            use_llm_fallback=False), client=object())
        self.assertEqual(plan['checked'], 0)
        self.assertTrue(any('已关闭' in e for e in plan['errors']))


if __name__ == '__main__':
    unittest.main(verbosity=2)
