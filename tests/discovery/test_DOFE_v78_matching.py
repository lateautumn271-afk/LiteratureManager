"""v7.8：五条"找到了正确候选却没确认"的根因。

逐条：
  #45/#59  全大写姓氏（BASS / CHEN）被 `_initials_only` 当成姓名缩写剥掉
  #47      SICI DOI 含 `<` `>`，旧 DOI_RE 校验直接失败
  #19      复合姓带大写前缀（Di Giorgio / Paulo Lorenzo）让作者块中途断掉，
           作者尾巴混进标题 → 相似度 0.72
  #29      Crossref 把第一"作者"登记为 GTEx Consortium，只比对首位 → 作者不一致；
           又被排序挤出前 8 条
另有一条系统性缺陷：Europe PMC / OpenAlex 排在 5 个 Crossref 变体之后，
单条 120s 预算在并发下被 Crossref 吃光，两个源一次都没跑到（468 个候选里 466 个来自 Crossref）。
"""
from __future__ import annotations

import csv
import pathlib
import sys
import unittest


from litman.discovery import DOFE_v6 as core
from litman.discovery.doi_session import Session


class SiciDoiTests(unittest.TestCase):
    """#47：10.1002/1098-1128(200103)21:2<105::aid-med1002>3.0.co;2-u"""

    SICI = '10.1002/1098-1128(200103)21:2<105::aid-med1002>3.0.co;2-u'

    def test_is_doi_accepts_sici(self):
        self.assertTrue(core.is_doi(self.SICI))
        self.assertTrue(core.is_doi('10.1038/nature24041'))

    def test_is_doi_rejects_text(self):
        for bad in ('', 'not-a-doi', 'doi:10.1038/x', '10.1038/ nature'):
            self.assertFalse(core.is_doi(bad), bad)

    def test_candidate_with_sici_doi_can_be_confirmed(self):
        ref = core.make_reference('47', 'Cristalli, G. et al. Adenosine deaminase: functional '
                                   'implications and different classes of inhibitors. '
                                   'Med. Res. Rev. 21, 105–128 (2001).')
        cand = dict(doi=self.SICI, title=ref.title, authors=['Gloria Cristalli'], year=2001,
                    years=[2001], source='Crossref', kind='journal-article',
                    venue='Medicinal Research Reviews', publisher='Wiley',
                    volume='21', issue='2', page='105-128')
        rated = core.assess(ref, cand)
        self.assertEqual(rated['title_score'], 1.0)
        self.assertTrue(rated['confirmed'])

    def test_extraction_still_uses_the_strict_rule(self):
        # 提取用的 DOI_RE 不能跟着放宽，否则会把正文标点一起吞进来
        text = 'see https://doi.org/10.1038/nature24041, and then more text'
        self.assertEqual(core.extract_dois(text), ['10.1038/nature24041'])


class AllCapsSurnameTests(unittest.TestCase):
    """#45 的 "B BASS"、#59 的 "CHUN-XIA CHEN"：全大写姓氏不能当缩写剥掉。"""

    def test_family_name_in_caps_survives(self):
        self.assertEqual(core.surname_tokens('B BASS'), ('bass',))
        self.assertEqual(core.surname_tokens('CHUN-XIA CHEN'), ('chun', 'xia', 'chen'))
        self.assertEqual(core.surname_tokens('MICHAEL J. PALLADINO'),
                         ('michael', 'palladino'))

    def test_real_initials_still_stripped(self):
        self.assertEqual(core.surname_tokens('Westra ER'), ('westra',))
        self.assertEqual(core.surname_tokens('Smith AE'), ('smith',))
        self.assertEqual(core.surname_tokens('Koonin EV'), ('koonin',))
        self.assertEqual(core.surname_tokens('Bass, B.'), ('bass',))

    def test_three_letter_initials_with_vowel_fail_safe(self):
        """'Smith ABC' 的 ABC 含元音，按姓名处理 → 作者比对不通过、留待人工。

        这是有意的取舍：宁可让极少数三字母缩写（带元音）的引文停在待核查，
        也不能把 'BASS'/'CHEN' 这类全大写姓氏当成缩写剥掉——那是 100% 的漏判。
        """
        self.assertEqual(core.surname_tokens('Smith ABC'), ('smith', 'abc'))
        self.assertFalse(core.author_matches('Smith, A. B. C.', ['Smith ABC']))

    def test_matching_works_both_ways(self):
        self.assertTrue(core.author_matches('Bass, B. & Weintraub, H.', ['B BASS']))
        self.assertTrue(core.author_matches('Chen, C. X. et al.', ['CHUN-XIA CHEN', 'DAN-SUNG C. CHO']))

    def test_short_caps_surname_not_confused_with_initials(self):
        # 'KIM' 含元音，按姓名处理
        self.assertEqual(core.surname_tokens('John KIM'), ('john', 'kim'))
        self.assertTrue(core.author_matches('Kim, J.', ['John KIM']))


class CompoundSurnameTests(unittest.TestCase):
    """#19：Di Giorgio / Paulo Lorenzo / Nina Papavasiliou。"""

    RAW = ('Pecori, R., Di Giorgio, S., Paulo Lorenzo, J. & Nina Papavasiliou, F. Functions and '
           'consequences of AID/APOBEC-mediated DNA and RNA deamination. Nat. Rev. Genet. 23, '
           '505–518 (2022).')

    def test_author_block_consumes_capitalised_particles(self):
        ref = core.make_reference('19', self.RAW)
        self.assertEqual(ref.author,
                         'Pecori, R., Di Giorgio, S., Paulo Lorenzo, J. & Nina Papavasiliou, F.')
        self.assertEqual(ref.title,
                         'Functions and consequences of AID/APOBEC-mediated DNA and RNA deamination')

    def test_similarity_reaches_one(self):
        ref = core.make_reference('19', self.RAW)
        cand = dict(doi='10.1038/s41576-022-00459-8',
                    title='Functions and consequences of AID/APOBEC-mediated DNA and RNA deamination',
                    authors=['Riccardo Pecori', 'Salvatore Di Giorgio'], year=2022, years=[2022],
                    source='Crossref', kind='journal-article', venue='Nature Reviews Genetics',
                    publisher='Springer', volume='23', issue='8', page='505-518')
        self.assertEqual(core.assess(ref, cand)['title_score'], 1.0)


class ConsortiumFirstAuthorTests(unittest.TestCase):
    """#29：Crossref 里第一作者是 GTEx Consortium，人类作者排在后面。"""

    REF = ('Tan, M. H. et al. Dynamic landscape and regulation of RNA editing in mammals. '
           'Nature 550, 249–254 (2017).')
    AUTHORS = ['GTEx Consortium', 'Meng How Tan', 'Qin Li', 'Raghuvaran Shanmugam']

    def test_personal_author_found_behind_the_consortium(self):
        self.assertTrue(core.author_matches('Tan, M. H. et al.', self.AUTHORS))

    def test_missing_personal_author_still_false(self):
        self.assertFalse(core.author_matches('Koonin, E. V.', self.AUTHORS))

    def test_candidate_gets_confirmed(self):
        ref = core.make_reference('29', self.REF)
        cand = dict(doi='10.1038/nature24041',
                    title='Dynamic landscape and regulation of RNA editing in mammals',
                    authors=self.AUTHORS, year=2017, years=[2017], source='Crossref',
                    kind='journal-article', venue='Nature', publisher='Springer',
                    volume='550', issue='7675', page='249-254')
        rated = core.assess(ref, cand)
        self.assertTrue(rated['confirmed'])
        self.assertEqual(rated['author_ok'], True)


class _ChainClient:
    """记录调用顺序的客户端（实现完整接口）。"""

    def __init__(self, hits=None):
        self.calls = []
        self.hits = hits or {}

    def lookup_doi(self, doi):
        self.calls.append(('lookup', doi))
        return []

    def crossref_search_variant(self, ref, variant='title'):
        self.calls.append(('variant', variant))
        return list(self.hits.get(variant, []))

    def crossref_search(self, ref, fallback=False):
        self.calls.append(('search', fallback))
        return []

    def europepmc_search(self, ref):
        self.calls.append(('epmc',))
        return []

    def openalex_search(self, ref):
        self.calls.append(('openalex',))
        return []

    def datacite_search(self, ref):
        self.calls.append(('datacite',))
        return []


class SourceOrderTests(unittest.TestCase):
    """Europe PMC / OpenAlex 必须紧跟第一次 Crossref 查询。"""

    REF = ('Tan, M. H. et al. Dynamic landscape and regulation of RNA editing in mammals. '
           'Nature 550, 249–254 (2017).')

    def test_epmc_and_openalex_come_second_and_third(self):
        ref = core.make_reference('29', self.REF)
        labels = [label for label, _ in core._candidate_sources(
            ref, _ChainClient(), True, True, True, False)]
        self.assertEqual(labels[:3], ['Crossref 标题', 'Europe PMC', 'OpenAlex'])
        self.assertIn('Crossref 标题+作者', labels)
        self.assertLess(labels.index('OpenAlex'), labels.index('Crossref 标题+作者'))

    def test_legacy_client_keeps_its_two_calls(self):
        class Legacy:
            def crossref_search(self, ref, fallback=False):
                return []

        ref = core.make_reference('29', self.REF)
        labels = [label for label, _ in core._candidate_sources(
            ref, Legacy(), True, True, True, False)]
        self.assertEqual(labels, ['Crossref', 'Crossref 纯标题串'])

    def test_resolve_reaches_the_correct_doi(self):
        """端到端：正确候选由第一个 Crossref 查询带回来就必须能确认。"""
        ref = core.make_reference('29', self.REF)
        correct = dict(doi='10.1038/nature24041', title=ref.title,
                       authors=['GTEx Consortium', 'Meng How Tan'], year=2017, years=[2017],
                       source='Crossref', kind='journal-article', venue='Nature',
                       publisher='Springer', volume='550', issue='7675', page='249-254')
        client = _ChainClient({'title': [correct]})
        seen = []
        result = core.resolve(ref, client, True, lambda n, cs: seen.extend(cs))
        self.assertEqual(result.status, '已确认')
        self.assertEqual(result.doi, '10.1038/nature24041')
        self.assertEqual(seen[0]['doi'], '10.1038/nature24041')


class RankingTests(unittest.TestCase):
    """题名相似度必须排在作者/年份之前，否则正确项会被挤出前 8。"""

    REF = ('Tan, M. H. et al. Dynamic landscape and regulation of RNA editing in mammals. '
           'Nature 550, 249–254 (2017).')

    def test_title_similarity_outranks_author_agreement(self):
        ref = core.make_reference('29', self.REF)
        decoys = [dict(doi=f'10.1038/decoy{i}', title='A landscape of circular RNA expression',
                       authors=['Ming Hao Tan'], year=2017, years=[2017], source='Crossref',
                       kind='journal-article', venue='X', publisher='', volume='1',
                       issue='', page=str(i)) for i in range(8)]
        target = dict(doi='10.1038/nature24041', title=ref.title,
                      authors=['GTEx Consortium', 'Meng How Tan'], year=2017, years=[2017],
                      source='Crossref', kind='journal-article', venue='Nature',
                      publisher='', volume='550', issue='7675', page='249-254')
        client = _ChainClient({'title': decoys + [target]})
        seen = []
        core.resolve(ref, client, True, lambda n, cs: seen.extend(cs))
        self.assertEqual(seen[0]['doi'], '10.1038/nature24041')
        self.assertEqual(len(seen), 8)


if __name__ == '__main__':
    unittest.main(verbosity=2)
