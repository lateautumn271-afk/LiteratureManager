"""v7.6：零候选兜底 —— 模型提 DOI，注册机构核验，核验过才算候选。

覆盖两件事：
1. 作者块拆分（`Surname II, Surname II, …, et al.` 这种 Vancouver 串解不出来，
   于是作者为空、标题被清空，整条永远发不出查询）；
2. 兜底链路（模型提议 → Crossref/DataCite 直查 → 用真实元数据重算 assess）。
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
from litman.discovery import doi_service
from litman.discovery.doi_service import Settings
from litman.discovery.doi_session import Session
from litman.discovery.doi_v7_service import (llm_fallback_apply, llm_fallback_plan,
                            llm_fallback_targets)

STUB = '''import json, os, sys
raw = sys.stdin.read()
open(os.environ["DOFE_STUB_PROMPT_FILE"], "w", encoding="utf-8").write(raw)
mode = os.environ.get("DOFE_STUB_MODE", "one")
if mode == "none":
    print(json.dumps({"candidates": []}))
elif mode == "junk":
    print(json.dumps({"candidates": [{"doi": "not-a-doi"}, {"doi": "10.9999/ghost"}]}))
elif mode == "wrong":
    print(json.dumps({"candidates": [{"doi": "10.1038/wrongtitle"}]}))
else:
    print(json.dumps({"candidates": [{"doi": os.environ.get(
        "DOFE_STUB_DOI", "10.1038/nrmicro3279")}]}))
'''

# 用户语料里解不出来的那 11 条，是这个形状
REF_VAN_DER_OOST = ('van der Oost J, Westra ER, Jackson RN, Wiedenheft B. Unravelling the '
                    'structural and mechanistic basis of CRISPR-Cas systems. '
                    'Nat Rev Microbiol. 2014;12(7):479-92.')
REF_PEREZ_RICO = ('Arevalo S, Perez Rico D, Abarca D, Dijkhuizen LW, Sarasa-Buisan C. '
                  'Genome Engineering by RNA-Guided Transposition for Anabaena sp. PCC 7120. '
                  'ACS Synth Biol. 2024;13(3):901-12.')

TITLE = 'Unravelling the structural and mechanistic basis of CRISPR-Cas systems'


def registry_entry(**over):
    """注册机构返回的真实记录（模型自己说的元数据一律不用，只信这个）。"""
    base = dict(doi='10.1038/nrmicro3279', title=TITLE,
                authors=['John van der Oost', 'Edze R. Westra'], year=2014, years=[2014],
                source='Crossref', kind='journal-article', venue='Nature Reviews Microbiology',
                publisher='Springer Science and Business Media LLC',
                volume='12', issue='7', page='479-492')
    base.update(over)
    return base


class FakeApi:
    """只实现兜底用到的 lookup_doi。"""

    def __init__(self, registry=None, raise_on=None):
        self.registry = {k.casefold(): v for k, v in (registry or {}).items()}
        self.lookups = []
        self.raise_on = raise_on

    def lookup_doi(self, doi):
        self.lookups.append(doi)
        if self.raise_on and doi.casefold() == self.raise_on.casefold():
            raise RuntimeError('network down')
        record = self.registry.get(doi.casefold())
        return [dict(record)] if record else []


class StubCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = pathlib.Path(self.dir.name)
        stub = self.root / 'stub.py'
        stub.write_text(STUB, encoding='utf-8')
        self.prompt_file = self.root / 'prompt.txt'
        env = {doi_llm.CMD_ENV: f'"{sys.executable}" "{stub}"',
               'DOFE_STUB_MODE': 'one',
               'DOFE_STUB_PROMPT_FILE': str(self.prompt_file)}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def set_mode(self, mode):
        os.environ['DOFE_STUB_MODE'] = mode

    def settings(self, **over):
        return Settings(output_dir=str(self.root), cache_path=str(self.root / 'c.json'), **over)

    def session_without_candidates(self, raw=REF_VAN_DER_OOST, comment='三个来源都没有召回'):
        ref = core.make_reference('1', raw)
        session = Session()
        session.append([ref])
        rid, revision, job, _ = session.start()[0]
        session.apply(rid, revision, job,
                      core.Result(ref.number, '未找到', '', None, '', ref.title, '', comment,
                                  ref.raw), [])
        session.finish()
        return session, rid


class AuthorBlockSplitTests(unittest.TestCase):
    """v7.6：Vancouver 多作者串曾被当成"没有作者"，标题随即被清空。"""

    def test_multi_author_list_splits_into_author_and_title(self):
        got = core._split_author_block(
            'van der Oost J, Westra ER, Jackson RN, Wiedenheft B. ' + TITLE + '.')
        self.assertIsNotNone(got)
        self.assertEqual(got[0], 'van der Oost J, Westra ER, Jackson RN, Wiedenheft B')
        self.assertTrue(got[1].startswith('Unravelling'))

    def test_lowercase_particles_and_two_word_surnames(self):
        got = core._split_author_block(
            'Arevalo S, Perez Rico D, Abarca D. Genome Engineering by RNA-Guided '
            'Transposition for Anabaena sp. PCC 7120.')
        self.assertIsNotNone(got)
        self.assertIn('Perez Rico D', got[0])

    def test_et_al_is_tolerated(self):
        got = core._split_author_block(
            'AltaeTran H, Kannan S, Suberski AJ, Mears KS, et al. Uncovering the functional '
            'diversity of rare Cas systems.')
        self.assertIsNotNone(got)
        self.assertIn('et al', got[0])

    def test_title_case_sentence_is_not_mistaken_for_authors(self):
        # 每个逗号段都必须"姓 + 缩写"，所以 Title Case 的标题不会被当成作者块
        self.assertIsNone(core._split_author_block(
            'Diverse, Streamlined, and Compact. This is a title sentence, not authors.'))

    def test_reference_keeps_title_and_author(self):
        ref = core.make_reference('1', REF_VAN_DER_OOST)
        self.assertTrue(ref.title.startswith('Unravelling'))
        self.assertTrue(ref.author.startswith('van der Oost J'))
        self.assertEqual((ref.volume, ref.pages, ref.year), ('12', '479-92', 2014))

    def test_second_particle_surname_also_works(self):
        ref = core.make_reference('1', REF_PEREZ_RICO)
        self.assertTrue(ref.title.startswith('Genome Engineering'))
        self.assertIn('Perez Rico D', ref.author)


class HyphenLossTests(unittest.TestCase):
    """PDF 在行末断词会把 "Altae-Tran" 变成 "AltaeTran"，词元随之缩水。

    真实事故：兜底拿到 10.1126/science.adi1910，题名 0.96、年份差 0，
    却因为 "AltaeTran" ≠ "Han Altae-Tran" 判成作者不一致而不确认。
    """

    def test_hyphen_lost_in_citation_still_matches(self):
        self.assertTrue(core.author_matches('AltaeTran H, Kannan S, et al',
                                            ['Han Altae-Tran']))
        self.assertTrue(core.author_matches('Altae-Tran H', ['Han Altae-Tran']))

    def test_joined_rule_is_exact_not_substring(self):
        # Anderson 与 Sanderson 是两个不同的姓，不能因为尾部相同就放行
        self.assertFalse(core.author_matches('Anderson J', ['Sanderson K']))
        self.assertTrue(core.author_matches('Anderson J', ['Kim Anderson']))

    def test_single_word_surnames_stay_guarded(self):
        self.assertFalse(core.author_matches('Li, X.', ['Li Wei']))
        self.assertTrue(core.author_matches('Li, X.', ['Xiao Li']))

    def test_two_word_surnames_unchanged(self):
        self.assertTrue(core.author_matches('Perez Rico D', ['David Perez Rico']))
        self.assertTrue(core.author_matches('van der Oost J', ['John van der Oost']))


class DoiOnlyEntryTests(StubCase):
    def test_entry_with_only_a_doi_is_not_fallback_target(self):
        session = Session()
        session.append([core.make_reference('1', '10.1128/microbiolspec.mdna3-0010-2014')])
        for rid, revision, job, ref in session.start():
            session.apply(rid, revision, job,
                          core.Result('1', '待核查', '', None, '', '', '', '仅验证登记',
                                      ref.raw), [])
        session.finish()
        self.assertEqual(llm_fallback_targets(session), [])


class FallbackTargetTests(StubCase):
    def test_only_entries_without_candidates_are_targeted(self):
        session, rid = self.session_without_candidates()
        self.assertEqual(len(llm_fallback_targets(session)), 1)

    def test_entries_with_candidates_are_not_targeted(self):
        ref = core.make_reference('1', REF_VAN_DER_OOST)
        session = Session()
        session.append([ref])
        rid, revision, job, _ = session.start()[0]
        cands = [dict(doi='10.1/x', title=ref.title, year=2014, title_score=1.0,
                      author_ok=True, year_gap=0, type_ok=True)]
        session.apply(rid, revision, job,
                      core.Result('1', '待核查', '10.1/x', 90, 'Crossref', ref.title,
                                  ref.title, 'x', ref.raw), cands)
        session.finish()
        self.assertEqual(llm_fallback_targets(session), [])

    def test_confirmed_entries_are_not_targeted(self):
        ref = core.make_reference('1', REF_VAN_DER_OOST)
        session = Session()
        session.append([ref])
        rid, revision, job, _ = session.start()[0]
        session.apply(rid, revision, job,
                      core.Result('1', '已确认', '10.1038/nrmicro3279', 100, 'Crossref',
                                  ref.title, ref.title, 'ok', ref.raw), [])
        session.finish()
        self.assertEqual(llm_fallback_targets(session), [])


class FallbackPlanTests(StubCase):
    def test_registry_verified_proposal_is_auto_confirmed(self):
        session, rid = self.session_without_candidates()
        api = FakeApi({'10.1038/nrmicro3279': registry_entry()})
        report = llm_fallback_apply(session, llm_fallback_plan(session, self.settings(), api))
        self.assertEqual(report['errors'], [])
        self.assertEqual((report['proposed'], report['verified']), (1, 1))
        self.assertEqual((report['added'], report['confirmed']), (1, 1))
        entry = session.entries[0]
        self.assertEqual(entry.status, 'MANUAL_CONFIRMED')
        self.assertEqual(entry.decided_by, 'llm')
        self.assertEqual(entry.doi, '10.1038/nrmicro3279')
        self.assertIn('LLM 兜底', entry.decision_note)
        self.assertIn('实体核验', entry.decision_note)
        self.assertIn('LLM 兜底·Crossref', entry.candidates[0]['source'])
        self.assertIn('10.1038/nrmicro3279', session.dois())

    def test_proposal_below_threshold_is_kept_for_human(self):
        session, rid = self.session_without_candidates()
        api = FakeApi({'10.1038/nrmicro3279': registry_entry(
            title='A completely unrelated paper about bacterial cell walls',
            volume='99', page='1-9')})
        report = llm_fallback_apply(session, llm_fallback_plan(session, self.settings(), api))
        self.assertEqual(report['added'], 1)
        self.assertEqual(report['confirmed'], 0)
        entry = session.entries[0]
        self.assertEqual(entry.status, 'REVIEW')       # 有候选了，可以人工确认
        self.assertEqual(entry.decided_by, '')
        self.assertEqual(len(entry.candidates), 1)
        self.assertIn('未达确认标准', entry.decision_note)

    def test_ghost_doi_never_reaches_candidates(self):
        session, rid = self.session_without_candidates()
        api = FakeApi({})                              # 注册机构查不到
        report = llm_fallback_apply(session, llm_fallback_plan(session, self.settings(), api))
        self.assertEqual((report['added'], report['confirmed']), (0, 0))
        entry = session.entries[0]
        self.assertEqual(entry.candidates, [])
        self.assertEqual(entry.status, 'NOT_FOUND')
        self.assertIn('未在注册机构找到记录', entry.decision_note)

    def test_malformed_doi_never_triggers_a_lookup(self):
        self.set_mode('junk')
        session, rid = self.session_without_candidates()
        api = FakeApi({})
        llm_fallback_apply(session, llm_fallback_plan(session, self.settings(), api))
        # "not-a-doi" 在本地被丢弃；"10.9999/ghost" 会去查，但查不到
        self.assertEqual(api.lookups, ['10.9999/ghost'])
        self.assertEqual(session.entries[0].candidates, [])

    def test_model_returning_nothing_changes_no_status(self):
        self.set_mode('none')
        session, rid = self.session_without_candidates()
        report = llm_fallback_apply(
            session, llm_fallback_plan(session, self.settings(), FakeApi({})))
        self.assertEqual(report['added'], 0)
        self.assertEqual(session.entries[0].status, 'NOT_FOUND')
        self.assertIn('没有给出可用的 DOI', session.entries[0].decision_note)

    def test_lookup_error_does_not_abort_the_batch(self):
        session, rid = self.session_without_candidates()
        api = FakeApi({'10.1038/nrmicro3279': registry_entry()},
                      raise_on='10.1038/nrmicro3279')
        plan = llm_fallback_plan(session, self.settings(), api)
        self.assertTrue(any('RuntimeError' in err for err in plan['errors']))
        self.assertEqual(plan['decisions'], [])

    def test_disabled_switch_makes_no_calls(self):
        session, rid = self.session_without_candidates()
        api = FakeApi({'10.1038/nrmicro3279': registry_entry()})
        report = llm_fallback_apply(
            session, llm_fallback_plan(session, self.settings(use_llm_fallback=False), api))
        self.assertEqual(api.lookups, [])
        self.assertEqual(report['confirmed'], 0)
        self.assertTrue(any('已关闭' in err for err in report['errors']))

    def test_entry_limit_is_respected(self):
        session = Session()
        refs = [core.make_reference(str(i), REF_VAN_DER_OOST) for i in (1, 2, 3)]
        session.append(refs)
        for rid, revision, job, ref in session.start():
            session.apply(rid, revision, job,
                          core.Result(ref.number, '未找到', '', None, '', ref.title, '', 'x',
                                      ref.raw), [])
        session.finish()
        api = FakeApi({'10.1038/nrmicro3279': registry_entry()})
        plan = llm_fallback_plan(session, self.settings(llm_fallback_max_entries=2), api)
        self.assertEqual(plan['eligible'], 3)
        self.assertEqual(plan['checked'], 2)

    def test_prompt_carries_raw_text_for_broken_entries(self):
        session, rid = self.session_without_candidates()
        api = FakeApi({'10.1038/nrmicro3279': registry_entry()})
        llm_fallback_plan(session, self.settings(), api)
        prompt = self.prompt_file.read_text(encoding='utf-8')
        self.assertIn('Raw:', prompt)
        self.assertIn('NEVER invent', prompt)
        self.assertIn('van der Oost J', prompt)


class AddCandidatesTests(StubCase):
    def test_refuses_when_candidates_already_exist(self):
        ref = core.make_reference('1', REF_VAN_DER_OOST)
        session = Session()
        session.append([ref])
        rid, revision, job, _ = session.start()[0]
        cands = [dict(doi='10.1/x', title=ref.title, year=2014, title_score=1.0,
                      author_ok=True, year_gap=0, type_ok=True)]
        session.apply(rid, revision, job,
                      core.Result('1', '待核查', '10.1/x', 90, 'Crossref', ref.title,
                                  ref.title, 'x', ref.raw), cands)
        session.finish()
        with self.assertRaises(ValueError):
            session.add_llm_candidates(rid, [dict(doi='10.2/y')])

    def test_refuses_on_confirmed_entry(self):
        ref = core.make_reference('1', REF_VAN_DER_OOST)
        session = Session()
        session.append([ref])
        rid, revision, job, _ = session.start()[0]
        session.apply(rid, revision, job,
                      core.Result('1', '已确认', '10.1038/nrmicro3279', 100, 'Crossref',
                                  ref.title, ref.title, 'ok', ref.raw), [])
        session.finish()
        with self.assertRaises(ValueError):
            session.add_llm_candidates(rid, [dict(doi='10.2/y')])

    def test_duplicate_and_malformed_are_dropped(self):
        session, rid = self.session_without_candidates()
        entry = session.add_llm_candidates(rid, [
            dict(doi='10.1038/aaa'), dict(doi='10.1038/AAA'), dict(doi='nope'),
            dict(doi='10.1038/bbb')])
        self.assertEqual([c['doi'] for c in entry.candidates],
                         ['10.1038/aaa', '10.1038/bbb'])
        self.assertEqual(entry.status, 'REVIEW')


class CliFallbackTests(StubCase):
    def test_cli_path_confirms_and_exposes_candidates(self):
        ref = core.make_reference('1', REF_VAN_DER_OOST)
        ordered = [core.Result('1', '未找到', '', None, '', ref.title, '', '没有召回', ref.raw)]
        candidates = {'1': []}
        api = FakeApi({'10.1038/nrmicro3279': registry_entry()})
        confirmed, added = doi_service.llm_fallback_results(
            [ref], ordered, candidates, self.settings(), api)
        self.assertEqual((confirmed, added), (1, 1))
        self.assertEqual(ordered[0].status, '已确认')
        self.assertEqual(ordered[0].doi, '10.1038/nrmicro3279')
        self.assertTrue(ordered[0].source.startswith('LLM 兜底'))
        self.assertEqual(len(candidates['1']), 1)

    def test_cli_path_keeps_unconfirmed_candidate(self):
        ref = core.make_reference('1', REF_VAN_DER_OOST)
        ordered = [core.Result('1', '未找到', '', None, '', ref.title, '', '没有召回', ref.raw)]
        candidates = {'1': []}
        api = FakeApi({'10.1038/nrmicro3279': registry_entry(title='Something else entirely')})
        confirmed, added = doi_service.llm_fallback_results(
            [ref], ordered, candidates, self.settings(), api)
        self.assertEqual((confirmed, added), (0, 1))
        self.assertEqual(ordered[0].status, '待核查')
        self.assertEqual(len(candidates['1']), 1)

    def test_cli_path_skips_entries_that_already_have_candidates(self):
        ref = core.make_reference('1', REF_VAN_DER_OOST)
        ordered = [core.Result('1', '待核查', '10.1/x', 90, 'Crossref', ref.title,
                               ref.title, 'x', ref.raw)]
        candidates = {'1': [dict(doi='10.1/x')]}
        api = FakeApi({'10.1038/nrmicro3279': registry_entry()})
        confirmed, added = doi_service.llm_fallback_results(
            [ref], ordered, candidates, self.settings(), api)
        self.assertEqual((confirmed, added), (0, 0))
        self.assertEqual(api.lookups, [])


class FallbackSettingsTests(unittest.TestCase):
    def test_defaults(self):
        cfg = Settings()
        self.assertTrue(cfg.use_llm_fallback)
        self.assertGreater(cfg.llm_fallback_max_entries, 0)
        self.assertEqual(cfg.llm_fallback_max_dois, 3)

    def test_validation(self):
        for kwargs in ({'llm_fallback_max_dois': 0}, {'llm_fallback_max_dois': 9},
                       {'llm_fallback_max_entries': -1}):
            with self.assertRaises(ValueError):
                Settings(**kwargs).validate()
        Settings(llm_fallback_max_dois=5, llm_fallback_max_entries=0).validate()


if __name__ == '__main__':
    unittest.main(verbosity=2)
