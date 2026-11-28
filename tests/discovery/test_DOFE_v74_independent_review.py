#!/usr/bin/env python3
"""v7.4：脚本姓名比对修复 + LLM 作为独立审查者。

两件事各有一组用例：
1. 姓名词元化 —— 修掉 "Camara-Wilpert S" 与 "Sarah Camara-Wilpert" 被判成两个人的缺陷。
2. 独立审查 —— 所有待核查都问；模型能看到脚本结论并推翻它；推翻"作者不一致"
   需题名/卷页/年份三项硬证据，这条规则在代码里，不靠模型自觉。

运行：python test_DOFE_v74_independent_review.py
"""
import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from litman.discovery import DOFE_v6 as core
from litman.discovery import doi_llm
from litman.discovery import doi_service
from litman.discovery.doi_service import Settings
from litman.discovery.doi_session import Session
from litman.discovery.doi_v7_service import llm_apply_plan, llm_confirm_plan, llm_confirm_pending

STUB = '''import json, os, re, sys
raw = sys.stdin.read()
open(os.environ["DOFE_STUB_PROMPT_FILE"], "w", encoding="utf-8").write(raw)
dois = re.findall(r"doi=(10\\.[^\\s]+)", raw)
mode = os.environ.get("DOFE_STUB_MODE", "first")
if mode == "null":
    print(json.dumps({"doi": None, "reason": "看起来是另一篇"}))
else:
    print(json.dumps({"doi": dois[0] if dois else None, "reason": "stub 选了第一个"}))
'''

# 用户截图里那条，写成文档最常见的两种形式
REF_VANCOUVER = ('Camara-Wilpert S, Mayo-Muñoz D, Russel J, Fagerlund RD, Madsen JS, '
                 'Fineran PC, Sørensen SJ, Pinilla-Redondo R. Bacteriophages suppress '
                 'CRISPR–Cas immunity using RNA-based anti-CRISPRs. Nature 623, 601–607 (2023).')
REF_NLM = ('Camara-Wilpert, S., Mayo-Muñoz, D., Russel, J., Fagerlund, R.D., Madsen, J.S., '
           'Fineran, P.C., Sørensen, S.J. & Pinilla-Redondo, R. Bacteriophages suppress '
           'CRISPR–Cas immunity using RNA-based anti-CRISPRs. Nature 623, 601–607 (2023).')


def candidate(**over):
    base = dict(doi='10.1038/s41586-023-06612-5', title='Bacteriophages suppress CRISPR–Cas '
                'immunity using RNA-based anti-CRISPRs',
                authors=['Sarah Camara-Wilpert', 'David Mayo-Muñoz'], year=2023, years=[2023],
                source='Crossref', kind='journal-article', venue='Nature', publisher='',
                volume='623', issue='', page='601-607', title_score=1.0,
                author_ok=True, year_gap=0, type_ok=True, confirmed=False,
                abstract='Many bacteria use CRISPR-Cas systems to combat mobile genetic elements.')
    base.update(over)
    return base


class SurnameTokenTests(unittest.TestCase):
    def test_both_writing_styles_give_the_same_tokens(self):
        self.assertEqual(core.surname_tokens('Camara-Wilpert, S.'), ('camara', 'wilpert'))
        self.assertEqual(core.surname_tokens('Camara-Wilpert S'), ('camara', 'wilpert'))
        self.assertEqual(core.surname_tokens('Mayo-Muñoz D'), ('mayo', 'munoz'))

    def test_given_name_prefix_still_matches(self):
        self.assertEqual(core.surname_tokens('Sarah Camara-Wilpert'),
                         ('sarah', 'camara', 'wilpert'))
        self.assertTrue(core.author_matches('Camara-Wilpert, S.', ['Sarah Camara-Wilpert']))
        self.assertTrue(core.author_matches('Camara-Wilpert S', ['Sarah Camara-Wilpert']))
        self.assertTrue(core.author_matches('Sarah Camara-Wilpert', ['Camara-Wilpert, S.']))

    def test_vancouver_initials_are_stripped(self):
        self.assertEqual(core.surname_tokens('Steiner NC'), ('steiner',))
        self.assertTrue(core.author_matches('Steiner, N.C.', ['Steiner NC']))
        self.assertTrue(core.author_matches('Wood V', ['Wood, V.']))

    def test_single_word_surnames_do_not_over_match(self):
        # 这是老实现的坑：'Li, X.' 与 'Li Wei' 都取末词会撞。
        self.assertFalse(core.author_matches('Li, X.', ['Li Wei']))
        self.assertTrue(core.author_matches('Li, X.', ['Xiao Li']))

    def test_real_case_now_confirms(self):
        """截图里的误判：Vancouver 写法 + 带名字的候选 → 必须自动确认。"""
        for raw in (REF_NLM, REF_VANCOUVER):
            ref = core.make_reference('1', raw)
            rated = core.assess(ref, candidate())
            self.assertIs(rated['author_ok'], True, raw[:40])
            self.assertEqual(rated['year_gap'], 0)
            self.assertTrue(rated['confirmed'], raw[:40])


class FirstAuthorExtractionTests(unittest.TestCase):
    """v7.4.1：多作者 Vancouver 串曾把第二位作者的姓并进词元。

    "Koonin EV, Dolja VV" 被当成一个名字 → ('koonin','ev','dolja')，
    与候选 "Eugene V. Koonin" 比对必然不等，28 个候选的作者结论被翻成 False。
    """

    def test_vancouver_list_uses_only_the_first_author(self):
        self.assertEqual(core.surname_tokens('Koonin EV, Dolja VV'), ('koonin',))
        self.assertEqual(core.surname_tokens('van der Oost J, Westra ER, Jackson RN'),
                         ('van', 'der', 'oost'))
        self.assertEqual(core.surname_tokens('Camara-Wilpert S, Mayo-Muñoz D'),
                         ('camara', 'wilpert'))

    def test_candidate_with_middle_initial_keeps_the_family_name(self):
        self.assertEqual(core.surname_tokens('Luciano A. Marraffini'),
                         ('luciano', 'marraffini'))
        self.assertEqual(core.surname_tokens('Eugene V. Koonin'), ('eugene', 'koonin'))
        self.assertTrue(core.author_matches('Koonin EV, Dolja VV', ['Eugene V. Koonin']))

    def test_family_first_and_family_last_agree(self):
        for candidate in ('Sarah Camara-Wilpert', 'Camara-Wilpert S',
                          'Camara-Wilpert, S.', 'Camara-Wilpert, Sarah'):
            self.assertTrue(core.author_matches('Camara-Wilpert S, Mayo-Muñoz D', [candidate]),
                            candidate)

    def test_compound_surnames_are_not_reduced_to_the_last_word(self):
        self.assertTrue(core.author_matches('van der Oost J, Westra ER',
                                            ['John van der Oost']))
        self.assertTrue(core.author_matches('Al-Shayeb B', ['Basem Al-Shayeb']))
        self.assertTrue(core.author_matches('Mayo-Muñoz D', ['David Mayo-Muñoz']))

    def test_single_word_surnames_still_guarded(self):
        self.assertFalse(core.author_matches('Li, X.', ['Li Wei']))
        self.assertTrue(core.author_matches('Li, X.', ['Xiao Li']))


class ApplyDuringRunningTests(unittest.TestCase):
    """v7.4.1：UI 在 session.finish() 之前应用裁决，此时 job_state 仍是 RUNNING。

    旧实现里 confirm_with_llm 要求 IDLE，导致每一次确认都抛 RuntimeError，
    审计表 decided_by 全空——LLM 链路等于没接上。
    """

    def running_session(self):
        session = Session()
        session.append([core.make_reference(
            '1', 'Marraffini LA. CRISPR-Cas immunity in prokaryotes. Nature. 2015;526(7571):55-61.')])
        rid, revision, job, ref = session.start()[0]
        cands = [dict(doi='10.1038/nature15386', title=ref.title, year=2015, title_score=1.0,
                      author_ok=True, year_gap=0, type_ok=True)]
        session.apply(rid, revision, job,
                      core.Result(ref.number, '待核查', cands[0]['doi'], 90, 'Crossref',
                                  ref.title, cands[0]['title'], 'x', ref.raw), cands)
        self.assertEqual(session.job_state, 'RUNNING')
        return session, rid

    def test_plan_applies_while_job_is_still_running(self):
        session, rid = self.running_session()
        plan = dict(decisions=[dict(reference_id=rid, doi='10.1038/nature15386',
                                    note='LLM 裁决：题名与卷页一致')],
                    rejected=[], errors=[], checked=1, eligible=1, blocked=0,
                    cancelled=False, elapsed=0.1)
        report = llm_apply_plan(session, plan)
        self.assertEqual(report['errors'], [])
        self.assertEqual(report['confirmed'], 1)
        entry = session.entries[0]
        self.assertEqual((entry.status, entry.decided_by), ('MANUAL_CONFIRMED', 'llm'))

    def test_auto_confirmed_is_never_overwritten(self):
        session = Session()
        session.append([core.make_reference(
            '1', 'Marraffini LA. CRISPR-Cas immunity in prokaryotes. Nature. 2015;526(7571):55-61.')])
        rid, revision, job, ref = session.start()[0]
        session.apply(rid, revision, job,
                      core.Result('1', '已确认', '10.1038/nature15386', 100, 'Crossref',
                                  ref.title, ref.title, 'ok', ref.raw), [])
        session.finish()
        self.assertEqual(session.entries[0].status, 'AUTO_CONFIRMED')
        with self.assertRaises(ValueError):
            session.confirm_with_llm(rid, '10.1038/nature15386')
        self.assertEqual(session.entries[0].status, 'AUTO_CONFIRMED')


class IndependentReviewGateTests(unittest.TestCase):
    def setUp(self):
        self.ref = core.make_reference('1', REF_VANCOUVER)

    def test_author_mismatch_with_three_hard_evidences_is_allowed(self):
        cand = candidate(author_ok=False, confirmed=False)
        self.assertTrue(doi_llm.override_allowed(self.ref, cand))

    def test_missing_pages_blocks_the_override(self):
        cand = candidate(author_ok=False, confirmed=False, page='')
        self.assertFalse(doi_llm.override_allowed(self.ref, cand))

    def test_year_gap_blocks_the_override(self):
        self.assertFalse(doi_llm.override_allowed(self.ref, candidate(author_ok=False, year_gap=1)))

    def test_loose_title_blocks_the_override(self):
        self.assertFalse(doi_llm.override_allowed(
            self.ref, candidate(author_ok=False, title_score=0.92)))

    def test_author_match_needs_no_override(self):
        self.assertTrue(doi_llm.override_allowed(self.ref, candidate()))


class PromptTests(unittest.TestCase):
    def setUp(self):
        self.ref = core.make_reference('1', REF_VANCOUVER)

    def test_prompt_shows_script_verdict_and_says_it_can_be_wrong(self):
        prompt = doi_llm.decide_prompt(self.ref, [candidate(author_ok=False)],
                                      script_note='作者不一致；标题相似度 0.99')
        self.assertIn('ADVISORY ONLY', prompt)
        self.assertIn('作者不一致', prompt)
        self.assertIn('script: title 1.00, author MISMATCH', prompt)
        self.assertIn('Camara-Wilpert', prompt)
        for leftover in ('{reference}', '{candidates}', '{context}', '{script}'):
            self.assertNotIn(leftover, prompt)

    def test_script_line_covers_unknown_author_and_type(self):
        line = doi_llm._script_line(dict(title_score=0.8, author_ok=None, year_gap=None,
                                         type_ok=False))
        self.assertIn('author unknown', line)
        self.assertIn('type mismatch', line)
        self.assertNotIn('year gap', line)


class StubCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = pathlib.Path(self.dir.name)
        stub = self.root / 'stub.py'
        stub.write_text(STUB, encoding='utf-8')
        self.prompt_file = self.root / 'prompt.txt'
        env = {doi_llm.CMD_ENV: f'"{os.sys.executable}" "{stub}"',
               'DOFE_STUB_MODE': 'first',
               'DOFE_STUB_PROMPT_FILE': str(self.prompt_file)}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        abstract = patch.object(doi_llm, 'abstract_for', return_value='')
        abstract.start()
        self.addCleanup(abstract.stop)

    def settings(self, **over):
        return Settings(output_dir=str(self.root), cache_path=str(self.root / 'c.json'), **over)

    def session_with(self, candidates, comment='作者不一致；标题相似度 1.00'):
        ref = core.make_reference('1', REF_VANCOUVER)
        session = Session()
        session.append([ref])
        rid, revision, job, _ = session.start()[0]
        session.apply(rid, revision, job,
                      core.Result(ref.number, '待核查', candidates[0]['doi'], 86.0, 'Crossref',
                                  ref.title, candidates[0]['title'], comment, ref.raw),
                      candidates)
        session.finish()
        return session


class ReviewVerdictTests(StubCase):
    def test_confirms_when_hard_evidence_is_there(self):
        session = self.session_with([candidate(author_ok=False)])
        report = llm_confirm_pending(session, self.settings())
        entry = session.entries[0]
        self.assertEqual(report['confirmed'], 1)
        self.assertEqual(entry.status, 'MANUAL_CONFIRMED')
        self.assertEqual(entry.decided_by, 'llm')
        self.assertIn('推翻脚本', entry.decision_note)

    def test_blocks_when_evidence_is_missing(self):
        session = self.session_with([candidate(author_ok=False, page='')])
        plan = llm_confirm_plan(session, self.settings())
        self.assertEqual(plan['blocked'], 1)
        self.assertEqual(plan['decisions'], [])
        report = llm_confirm_pending(session, self.settings())
        self.assertEqual(report['confirmed'], 0)
        self.assertEqual(session.entries[0].status, 'REVIEW')
        self.assertIn('裁决被拒', session.entries[0].decision_note)

    def test_rejection_keeps_review_and_records_reason(self):
        os.environ['DOFE_STUB_MODE'] = 'null'
        session = self.session_with([candidate()])
        report = llm_confirm_pending(session, self.settings())
        self.assertEqual((report['confirmed'], report['rejected']), (0, 1))
        self.assertEqual(session.entries[0].status, 'REVIEW')
        self.assertIn('LLM 未采纳', session.entries[0].decision_note)

    def test_prompt_carries_the_script_conclusion(self):
        session = self.session_with([candidate(author_ok=False)])
        llm_confirm_pending(session, self.settings())
        prompt = self.prompt_file.read_text(encoding='utf-8')
        self.assertIn('作者不一致', prompt)
        self.assertIn('ADVISORY ONLY', prompt)


class CommandFailureTests(StubCase):
    """v7.4.1：三类失败必须说得清楚，不能一律塌缩成"输出无法解析"。

    真实事故：codebuddy 不在 PATH 上，用户看到的就是"模型输出无法解析"，
    查了两轮才定位到命令根本起不来。
    """

    def ref(self):
        return core.make_reference('1', REF_VANCOUVER)

    def candidates(self):
        return [candidate()]

    def test_missing_command_is_reported_as_such(self):
        os.environ[doi_llm.CMD_ENV] = 'definitely-not-installed-xyz -p'
        doi, reason = doi_llm.decide(self.ref(), self.candidates())
        self.assertIsNone(doi)
        self.assertIn('命令未找到', reason)
        self.assertIn('definitely-not-installed-xyz', reason)

    def test_nonzero_exit_reports_code_and_stderr(self):
        bad = self.root / 'bad.py'
        bad.write_text('import sys\nprint("boom in stderr", file=sys.stderr)\nsys.exit(3)\n',
                       encoding='utf-8')
        os.environ[doi_llm.CMD_ENV] = f'"{os.sys.executable}" "{bad}"'
        doi, reason = doi_llm.decide(self.ref(), self.candidates())
        self.assertIsNone(doi)
        self.assertIn('退出码 3', reason)
        self.assertIn('boom in stderr', reason)

    def test_prompt_placeholder_passes_prompt_as_argument(self):
        dump = self.root / 'argv.txt'
        stub = self.root / 'argv_stub.py'
        stub.write_text(
            'import sys, json, os, re\n'
            'prompt = "\\n".join(sys.argv[1:])\n'
            'open(os.environ["ARGV_DUMP"], "w", encoding="utf-8").write(prompt)\n'
            'dois = re.findall(r"doi=(10\\.[^\\s]+)", prompt)\n'
            'print(json.dumps({"doi": dois[0] if dois else None, "reason": "arg mode"}))\n',
            encoding='utf-8')
        os.environ['ARGV_DUMP'] = str(dump)
        # 占位符模式下不开 stdin：若实现走 stdin，stub 读不到参数会写空文件
        os.environ[doi_llm.CMD_ENV] = f'"{os.sys.executable}" "{stub}" {{prompt}}'
        doi, reason = doi_llm.decide(self.ref(), self.candidates())
        self.assertEqual(doi, candidate()['doi'])
        arg = dump.read_text(encoding='utf-8')
        self.assertIn('Reference:', arg)
        self.assertIn('Candidates:', arg)

    def test_empty_output_says_command_produced_nothing(self):
        silent = self.root / 'silent.py'
        silent.write_text('import sys\nsys.stdin.read()\n', encoding='utf-8')
        os.environ[doi_llm.CMD_ENV] = f'"{os.sys.executable}" "{silent}"'
        doi, reason = doi_llm.decide(self.ref(), self.candidates())
        self.assertIsNone(doi)
        self.assertIn('没有任何输出', reason)

    def test_wrapped_json_result_is_unwrapped(self):
        wrapped = {'type': 'result', 'result': '{"doi": "10.1093/nar/15.12.4705", "reason": "ok"}'}
        self.assertEqual(doi_llm.parse_decision(wrapped, ['10.1093/nar/15.12.4705'])[0],
                         '10.1093/nar/15.12.4705')

    def test_payload_without_doi_is_unparseable_not_a_rejection(self):
        doi, reason = doi_llm.parse_decision({'foo': 1}, ['10.1/x'])
        self.assertIsNone(doi)
        self.assertIn('没有 doi 字段', reason)


class EligibilityTests(StubCase):
    def test_every_review_entry_is_eligible(self):
        low = candidate(doi='10.1038/low', title_score=0.55, author_ok=False)
        session = self.session_with([low], comment='标题相似度 0.55 低于确认阈值')
        self.assertEqual(len(session.llm_eligible()), 1)

    def test_entries_without_candidates_are_skipped(self):
        session = self.session_with([candidate()])
        session.entries[0].candidates = []
        self.assertEqual(session.llm_eligible(), [])

    def test_confirmed_entries_stay_untouchable(self):
        session = self.session_with([candidate()])
        session.confirm(session.entries[0].reference_id, candidate()['doi'])
        self.assertEqual(session.llm_eligible(), [])


class HeadlessBlockedTests(StubCase):
    def test_cli_path_keeps_blocked_entry_as_pending(self):
        ref = core.make_reference('1', REF_VANCOUVER)
        blocked = candidate(author_ok=False, page='')
        results = [core.Result(ref.number, '待核查', blocked['doi'], 86.0, 'Crossref',
                               ref.title, blocked['title'], '作者不一致', ref.raw)]
        count = doi_service.llm_confirm_results([ref], results,
                                                {ref.number: [blocked]}, self.settings())
        self.assertEqual(count, 0)
        self.assertEqual(results[0].status, '待核查')
        self.assertIn('裁决被拒', results[0].comment)

    def test_cli_path_confirms_with_evidence(self):
        ref = core.make_reference('1', REF_VANCOUVER)
        results = [core.Result(ref.number, '待核查', '10.1038/s41586-023-06612-5', 86.0,
                               'Crossref', ref.title, ref.title, '作者不一致', ref.raw)]
        count = doi_service.llm_confirm_results(
            [ref], results, {ref.number: [candidate(author_ok=False)]}, self.settings())
        self.assertEqual(count, 1)
        self.assertEqual(results[0].status, '已确认')


if __name__ == '__main__':
    unittest.main()
