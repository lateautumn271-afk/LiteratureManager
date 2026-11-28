#!/usr/bin/env python3
"""v7.3 LLM 裁决（多候选中选出同一条引文所指的著作）的回归测试。

关键点：这些测试会**真的启动一个子进程**跑 `decide()`，而不是只测解析函数。
上一版就是因为只测了 `parse_candidates`，`propose()` 里的 `KeyError` 漏到了用户手里。

运行：python test_DOFE_v73_llm_confirm.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from litman.discovery import DOFE_v6 as core
from litman.discovery import doi_llm
from litman.discovery import doi_service
from litman.discovery import doi_session
from litman.discovery.doi_service import Settings
from litman.discovery.doi_session import Session
from litman.discovery.doi_v7_service import export_session, llm_confirm_pending

STUB = '''import json, os, re, sys
raw = sys.stdin.read()
mode = os.environ.get("DOFE_STUB_MODE", "first")
if mode == "crash":
    sys.exit(1)
dois = re.findall(r"doi=(10\\.[^\\s]+)", raw)
if mode == "invent":
    payload = {"doi": "10.9999/invented", "reason": "stub invented"}
elif mode == "null":
    payload = {"doi": None, "reason": "只有同主题，不是同一著作"}
elif mode == "garbage":
    payload = {"nonsense": True}
else:
    payload = {"doi": dois[0] if dois else None, "reason": "stub picked first"}
print(json.dumps(payload, ensure_ascii=False))
'''


def write_stub(directory: pathlib.Path) -> str:
    stub = directory / 'llm_stub.py'
    stub.write_text(STUB, encoding='utf-8')
    return f'"{sys.executable}" "{stub}"'


class StubCase(unittest.TestCase):
    """给每个用例一个独立的 stub 命令与临时目录。"""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = pathlib.Path(self.dir.name)
        self.command = write_stub(self.root)
        patcher = patch.dict(os.environ, {doi_llm.CMD_ENV: self.command,
                                          'DOFE_STUB_MODE': 'first'})
        patcher.start()
        self.addCleanup(patcher.stop)
        # 单元测试绝不联网：摘要缺省为空，需要时由单个用例自行 patch 覆盖。
        abstract = patch.object(doi_llm, 'abstract_for', return_value='')
        abstract.start()
        self.addCleanup(abstract.stop)

    def set_mode(self, mode):
        os.environ['DOFE_STUB_MODE'] = mode

    def ref(self):
        return core.make_reference(
            '1', 'Nakaseko, Y., Kinoshita, N. & Yanagida, M. A novel sequence common to the '
                 'centromere regions of Schizosaccharomyces pombe chromosomes. Nucleic Acids '
                 'Res. 15, 4705–4715 (1987).')

    def candidates(self, sims=(1.0, 0.97)):
        first = dict(doi='10.1093/nar/15.12.4705', title=self.ref().title,
                     authors=['Nakaseko Y'], year=1987, years=[1987], source='Crossref',
                     kind='journal-article', venue='Nucleic Acids Research', publisher='',
                     volume='15', issue='12', page='4705-4715', title_score=sims[0],
                     abstract='A repeated sequence from fission yeast centromeres.')
        second = dict(doi='10.1093/nar/15.12.9999',
                      title='A related but different sequence in fission yeast centromeres',
                      authors=['Nakaseko Y'], year=1987, years=[1987], source='Crossref',
                      kind='journal-article', venue='Nucleic Acids Research', publisher='',
                      volume='15', issue='12', page='4716-4720', title_score=sims[1],
                      abstract='A sister paper about the same locus.')
        return [first, second]

    def review_session(self, candidates=None):
        session = Session()
        ref = self.ref()
        session.append([ref])
        rid, revision, job, _ = session.start()[0]
        cands = candidates if candidates is not None else self.candidates()
        session.apply(rid, revision, job,
                      core.Result(ref.number, '待核查', cands[0]['doi'], 96.0, 'Crossref',
                                  ref.title, cands[0]['title'], '多个候选接近', ref.raw),
                      cands)
        session.finish()
        return session


class PromptTests(unittest.TestCase):
    def test_placeholders_are_filled_and_candidates_listed(self):
        ref = StubCase.ref(self=None) if False else core.make_reference(
            '1', 'Wood, V. et al. The genome sequence of Schizosaccharomyces pombe. '
                 'Nature 415, 871–880 (2002).')
        cands = [dict(doi='10.1038/nature724', title='The genome sequence of S. pombe',
                      authors=['Wood V'], year=2002, venue='Nature', volume='415',
                      page='871-880', abstract='The genome of fission yeast.')]
        prompt = doi_llm.decide_prompt(ref, cands, ['Allshire RC et al. Position effect'])
        for placeholder in ('{reference}', '{candidates}', '{context}'):
            self.assertNotIn(placeholder, prompt)
        self.assertIn('doi=10.1038/nature724', prompt)
        self.assertIn('abstract=The genome of fission yeast.', prompt)
        self.assertIn('Allshire RC et al. Position effect', prompt)
        self.assertIn('NOT the same work', prompt)

    def test_no_anchors_means_no_context_block(self):
        ref = core.make_reference('1', 'Wood, V. et al. Title here. Nature 415, 871–880 (2002).')
        prompt = doi_llm.decide_prompt(ref, [dict(doi='10.1/x', title='t')], [])
        self.assertNotIn('Other works cited', prompt)


class DecisionParsingTests(unittest.TestCase):
    def test_out_of_list_doi_is_rejected(self):
        doi, reason = doi_llm.parse_decision({'doi': '10.1038/not-listed', 'reason': 'x'},
                                             ['10.1038/nature724'])
        self.assertIsNone(doi)
        self.assertIn('不在候选列表内', reason)

    def test_valid_doi_is_normalised(self):
        doi, _ = doi_llm.parse_decision({'doi': '10.1038/NATURE724', 'reason': 'vol+pages'},
                                        ['10.1038/nature724'])
        self.assertEqual(doi, '10.1038/nature724')

    def test_null_and_garbage(self):
        self.assertIsNone(doi_llm.parse_decision({'doi': None}, ['10.1/x'])[0])
        self.assertIsNone(doi_llm.parse_decision({'nonsense': True}, ['10.1/x'])[0])
        self.assertIsNone(doi_llm.parse_decision(None, ['10.1/x'])[0])


class DecideThroughSubprocessTests(StubCase):
    """真正启动子进程的路径 —— 上一版缺的就是这一类测试。"""

    def test_picks_candidate_via_stub(self):
        doi, reason = doi_llm.decide(self.ref(), self.candidates())
        self.assertEqual(doi, '10.1093/nar/15.12.4705')
        self.assertIn('stub', reason)

    def test_invented_doi_is_dropped(self):
        self.set_mode('invent')
        doi, reason = doi_llm.decide(self.ref(), self.candidates())
        self.assertIsNone(doi)
        self.assertIn('不在候选列表内', reason)

    def test_null_decision(self):
        self.set_mode('null')
        doi, reason = doi_llm.decide(self.ref(), self.candidates())
        self.assertIsNone(doi)
        self.assertIn('同主题', reason)

    def test_garbage_output_does_not_raise(self):
        self.set_mode('garbage')
        self.assertEqual(doi_llm.decide(self.ref(), self.candidates())[0], None)

    def test_failing_command_does_not_raise(self):
        self.set_mode('crash')
        self.assertEqual(doi_llm.decide(self.ref(), self.candidates())[0], None)

    def test_missing_abstract_falls_back_to_metadata_only(self):
        cands = self.candidates()
        for cand in cands:
            cand.pop('abstract', None)
        with patch.object(doi_llm, 'abstract_for', return_value=''):
            doi, _ = doi_llm.decide(self.ref(), cands)
        self.assertEqual(doi, '10.1093/nar/15.12.4705')


class ArgvTests(unittest.TestCase):
    def test_quoted_windows_path_keeps_backslashes(self):
        argv = doi_llm._argv(r'"C:\Program Files\nodejs\node.exe" -p --model hy3')
        self.assertEqual(argv, [r'C:\Program Files\nodejs\node.exe', '-p', '--model', 'hy3'])

    def test_plain_command(self):
        self.assertEqual(doi_llm._argv('codebuddy -p --model hy3'),
                         ['codebuddy', '-p', '--model', 'hy3'])


class EligibilityTests(StubCase):
    def test_requires_two_candidates_above_gate(self):
        one_strong = self.candidates(sims=(1.0, 0.80))
        session = self.review_session(one_strong)
        self.assertEqual(session.llm_eligible(0.93, 2), [])
        self.assertEqual(len(session.llm_eligible(0.93, 1)), 1)

    def test_excluded_candidate_does_not_count(self):
        session = self.review_session()
        entry = session.entries[0]
        session.exclude(entry.reference_id, '10.1093/nar/15.12.9999')
        self.assertEqual(session.llm_eligible(0.93, 2), [])

    def test_confirmed_entries_are_never_eligible(self):
        session = self.review_session()
        entry = session.entries[0]
        session.confirm(entry.reference_id, '10.1093/nar/15.12.4705')
        self.assertEqual(session.llm_eligible(0.93, 2), [])

    def test_skipped_entries_are_not_eligible(self):
        session = self.review_session()
        session.edit(session.entries[0].reference_id, skip=True)
        self.assertEqual(session.llm_eligible(0.93, 2), [])


class ConfirmWithLlmTests(StubCase):
    def test_reuses_manual_confirmed_so_copy_and_export_still_work(self):
        session = self.review_session()
        entry = session.entries[0]
        session.confirm_with_llm(entry.reference_id, '10.1093/nar/15.12.4705', 'LLM 裁决：卷页一致')
        self.assertEqual(entry.status, 'MANUAL_CONFIRMED')
        self.assertEqual(entry.decided_by, 'llm')
        self.assertIn('卷页一致', entry.decision_note)
        self.assertEqual(session.dois(), ['10.1093/nar/15.12.4705'])
        self.assertTrue(session.unsaved_confirmed)

    def test_human_confirm_marks_human(self):
        session = self.review_session()
        entry = session.entries[0]
        session.confirm(entry.reference_id, '10.1093/nar/15.12.4705')
        self.assertEqual(entry.decided_by, 'human')
        self.assertEqual(entry.decision_note, '')

    def test_cannot_confirm_a_doi_outside_candidates(self):
        session = self.review_session()
        with self.assertRaises(ValueError):
            session.confirm_with_llm(session.entries[0].reference_id, '10.9999/not-listed')

    def test_cannot_confirm_an_excluded_candidate(self):
        session = self.review_session()
        entry = session.entries[0]
        session.exclude(entry.reference_id, '10.1093/nar/15.12.9999')
        with self.assertRaises(ValueError):
            session.confirm_with_llm(entry.reference_id, '10.1093/nar/15.12.9999')

    def test_edit_and_undo_clear_the_llm_marker(self):
        session = self.review_session()
        entry = session.entries[0]
        session.confirm_with_llm(entry.reference_id, '10.1093/nar/15.12.4705', 'reason')
        session.undo(entry.reference_id)
        self.assertEqual((entry.status, entry.decided_by, entry.decision_note),
                         ('REVIEW', '', ''))
        session.confirm_with_llm(entry.reference_id, '10.1093/nar/15.12.4705', 'reason')
        session.edit(entry.reference_id, title='A completely different title')
        self.assertEqual((entry.decided_by, entry.decision_note), ('', ''))


class PendingPassTests(StubCase):
    def cfg(self, **kwargs):
        base = dict(output_dir=str(self.root), cache_path=str(self.root / 'cache.json'))
        base.update(kwargs)
        return Settings(**base)

    def test_confirms_and_reports(self):
        session = self.review_session()
        report = llm_confirm_pending(session, self.cfg())
        self.assertEqual((report['checked'], report['confirmed'], report['rejected']), (1, 1, 0))
        self.assertEqual(session.entries[0].status, 'MANUAL_CONFIRMED')
        self.assertEqual(session.dois(), ['10.1093/nar/15.12.4705'])

    def test_null_keeps_review_and_records_reason(self):
        self.set_mode('null')
        session = self.review_session()
        report = llm_confirm_pending(session, self.cfg())
        self.assertEqual((report['confirmed'], report['rejected']), (0, 1))
        self.assertEqual(session.entries[0].status, 'REVIEW')
        self.assertIn('LLM 未采纳', session.entries[0].decision_note)
        self.assertEqual(session.dois(), [])

    def test_disabled_by_setting_is_a_noop(self):
        session = self.review_session()
        report = llm_confirm_pending(session, self.cfg(use_llm_confirm=False))
        self.assertEqual(report['confirmed'], 0)
        self.assertIn('已关闭', report['errors'][0])
        self.assertEqual(session.entries[0].status, 'REVIEW')

    def test_missing_command_is_a_noop(self):
        session = self.review_session()
        os.environ.pop(doi_llm.CMD_ENV, None)
        report = llm_confirm_pending(session, self.cfg())
        self.assertEqual(report['confirmed'], 0)
        self.assertIn('DOFE_LLM_CMD', report['errors'][0])
        self.assertEqual(session.entries[0].status, 'REVIEW')

    def test_max_entries_caps_the_batch(self):
        session = Session()
        refs = [core.make_reference(str(i), f'Author {i} (2001). Title number {i} of a study. '
                                            f'Journal of Tests {i}, 1–9 (2001).')
                for i in range(3)]
        session.append(refs)
        items = session.start()
        for rid, revision, job, ref in items:
            cands = [dict(doi=f'10.1000/{ref.number}a', title=ref.title, year=2001,
                          title_score=1.0),
                     dict(doi=f'10.1000/{ref.number}b', title=ref.title, year=2001,
                          title_score=0.96)]
            session.apply(rid, revision, job,
                          core.Result(ref.number, '待核查', cands[0]['doi'], 90, 'Crossref',
                                      ref.title, ref.title, 'x', ref.raw), cands)
        session.finish()
        self.assertEqual(len(session.llm_eligible(0.93, 2)), 3)
        report = llm_confirm_pending(session, self.cfg(llm_confirm_max_entries=2))
        self.assertEqual(report['confirmed'], 2)

    def test_single_candidate_entry_is_now_reviewed(self):
        # v7.4 起：脚本的否定结论正是模型要复核的对象，单候选也要问。
        session = self.review_session(self.candidates(sims=(1.0, 0.62)))
        report = llm_confirm_pending(session, self.cfg())
        self.assertEqual(report['eligible'], 1)
        self.assertEqual(report['checked'], 1)


class HeadlessPathTests(StubCase):
    def test_run_job_helper_flips_pending_results(self):
        ref = self.ref()
        other = dict(doi='10.1093/nar/15.12.9999', title='A related but different sequence',
                     authors=['Nakaseko Y'], year=1987, years=[1987], source='Crossref',
                     kind='journal-article', venue='Nucleic Acids Research', publisher='',
                     volume='15', issue='12', page='4716-4720', title_score=0.97)
        cands = self.candidates() + [other]
        results = [core.Result(ref.number, '待核查', cands[0]['doi'], 96.0, 'Crossref',
                               ref.title, cands[0]['title'], '多个候选接近', ref.raw)]
        cfg = Settings(output_dir=str(self.root), cache_path=str(self.root / 'c.json'))
        count = doi_service.llm_confirm_results([ref], results, {ref.number: cands}, cfg)
        self.assertEqual(count, 1)
        self.assertEqual(results[0].status, '已确认')
        self.assertEqual(results[0].source, 'LLM 裁决')
        self.assertEqual(results[0].doi, '10.1093/nar/15.12.4705')

    def test_run_job_helper_is_inert_without_llm(self):
        ref = self.ref()
        results = [core.Result(ref.number, '待核查', '', None, '', ref.title, '', 'x', ref.raw)]
        cfg = Settings(output_dir=str(self.root), cache_path=str(self.root / 'c.json'),
                       use_llm_confirm=False)
        self.assertEqual(doi_service.llm_confirm_results([ref], results,
                                                         {ref.number: self.candidates()}, cfg), 0)
        self.assertEqual(results[0].status, '待核查')


class ExportAuditTests(StubCase):
    def test_audit_csv_records_who_decided(self):
        session = self.review_session()
        session.confirm_with_llm(session.entries[0].reference_id,
                                 '10.1093/nar/15.12.4705', 'LLM 裁决：卷页一致')
        paths = export_session(session, self.root / 'out')
        audit = next(pathlib.Path(p) for p in paths if p.endswith('_audit.csv'))
        header, row = audit.read_text(encoding='utf-8-sig').splitlines()[:2]
        self.assertIn('decided_by', header)
        self.assertIn('decision_note', header)
        self.assertIn('llm', row)
        self.assertIn('LLM 裁决', row)


class SettingsTests(unittest.TestCase):
    def test_defaults_are_safe(self):
        cfg = Settings()
        self.assertTrue(cfg.use_llm_confirm)
        # v7.4：默认不设分数卡，模型是独立审查者。
        self.assertEqual(cfg.llm_confirm_min_score, 0.0)
        self.assertEqual(cfg.llm_confirm_min_candidates, 1)
        self.assertGreater(cfg.llm_confirm_max_entries, 0)

    def test_validation_rejects_nonsense(self):
        for kwargs in ({'llm_confirm_min_score': 1.5}, {'llm_confirm_min_candidates': 0},
                       {'llm_confirm_max_entries': -5}):
            with self.assertRaises(ValueError):
                Settings(**kwargs).validate()
        Settings(llm_confirm_min_score=0.85, llm_confirm_min_candidates=2).validate()


if __name__ == '__main__':
    unittest.main()
