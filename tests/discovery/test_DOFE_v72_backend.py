#!/usr/bin/env python3
"""v7.2 后端回归：NLM/Nature 解析、查询式扇出、Europe PMC / OpenAlex、LLM 边界。

运行：python test_DOFE_v72_backend.py
"""
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from litman.discovery import DOFE_v6 as core
from litman.discovery import doi_llm
from litman.discovery import doi_storage as storage
from litman.discovery.doi_service import Settings, parse_preview
from litman.discovery.doi_session import Session

ROOT = pathlib.Path(__file__).resolve().parent
SAMPLE = ROOT / 'qa' / 'sample_nlm_nature38.txt'


def sample_refs():
    refs, _, _ = parse_preview(SAMPLE.read_text(encoding='utf-8'), Settings())
    return refs


class NlmParsingTests(unittest.TestCase):
    """Nature/NLM 风格：作者块逗号+缩写、年份在句尾括号。"""

    def test_all_38_references_get_title_author_year(self):
        refs = sample_refs()
        self.assertEqual(len(refs), 38)
        self.assertEqual([r.number for r in refs if not r.title], [])
        self.assertEqual([r.number for r in refs if not r.author], [])
        self.assertEqual([r.number for r in refs if not r.year], [])

    def test_title_boundary_does_not_swallow_the_journal(self):
        refs = sample_refs()
        self.assertEqual(refs[0].title, 'Identification and analysis of functional elements '
                                        'in 1% of the human genome by the ENCODE pilot project')
        self.assertEqual(refs[0].journal, 'Nature')
        self.assertEqual((refs[0].volume, refs[0].pages, refs[0].year), ('447', '799–816', 2007))

    def test_title_may_end_with_an_uppercase_word(self):
        refs = sample_refs()
        self.assertTrue(refs[14].title.endswith('TER1 telomerase RNA'))
        self.assertEqual(refs[14].journal, 'Nat. Struct. Mol. Biol')
        self.assertTrue(refs[21].title.endswith('methylation by RNAi'))
        self.assertEqual(refs[21].journal, 'Science')

    def test_page_number_is_never_used_as_the_year(self):
        ref = sample_refs()[35]          # Science 297, 1831 (2002)
        self.assertEqual(ref.year, 2002)
        self.assertEqual((ref.volume, ref.pages), ('297', '1831'))

    def test_kind_is_journal_article(self):
        refs = sample_refs()
        self.assertTrue(all(core.infer_reference_kind(r.raw) == 'journal-article' for r in refs))

    def test_existing_styles_are_untouched(self):
        apa = core.make_reference('1', 'Muller, J. (2009) Forms of knowledge and curriculum '
                                       'coherence, Journal of Education and Work, 22(1), 1–20.')
        self.assertEqual(apa.year, 2009)
        self.assertIn('Forms of knowledge', apa.title)
        self.assertTrue(apa.author.startswith('Muller'))
        book = core.make_reference('2', 'Frankfurt, H. (2005) On Bullshit (Princeton, '
                                       'Princeton University Press).')
        self.assertEqual(book.year, 2005)
        self.assertEqual(core.infer_reference_kind(book.raw), 'book')

    def test_reference_fields_survive_session_edit(self):
        session = Session()
        session.replace(sample_refs()[:1])
        entry = session.entries[0]
        self.assertEqual(entry.ref.journal, 'Nature')
        session.edit(entry.reference_id, title='A changed title')
        self.assertEqual(session.entries[0].ref.journal, 'Nature')
        self.assertEqual(session.entries[0].status, 'STALE')


class _FakeClient:
    """只实现旧接口的客户端：用于验证能力探测不会打断它们。"""

    def __init__(self, hits=None):
        self.calls = []
        self.hits = hits or []

    def crossref_search(self, ref, fallback=False):
        self.calls.append(('crossref', fallback))
        return self.hits if fallback else []


class ConsortiumAuthorTests(unittest.TestCase):
    """ENCODE/FANTOM 这类"注册库只登记机构名"的论文。"""

    def setUp(self):
        self.ref = sample_refs()[0]      # Birney, E. et al. ... Nature 447, 799–816
        self.cand = dict(doi='10.1038/nature05874', title=self.ref.title,
                         authors=['The ENCODE Project Consortium'], year=2007, years=[2007],
                         source='Crossref', kind='journal-article', venue='Nature',
                         publisher='', volume='447', issue='', page='799-816')

    def test_corporate_authorship_is_unknown_not_contradictory(self):
        rated = core.assess(self.ref, self.cand)
        self.assertIs(rated['corporate_authors'], True)
        self.assertIsNone(rated['author_ok'], '机构署名时作者证据应为"未知"')
        self.assertTrue(rated['publication_ok'])
        self.assertTrue(rated['confirmed'])

    def test_volume_and_page_must_match_to_replace_author_evidence(self):
        self.assertFalse(core.assess(self.ref, dict(self.cand, volume='448'))['confirmed'])
        self.assertFalse(core.assess(self.ref, dict(self.cand, page='800-816'))['confirmed'])

    def test_individual_authors_still_need_a_real_match(self):
        rated = core.assess(self.ref, dict(self.cand, authors=['Someone Else']))
        self.assertIs(rated['author_ok'], False)
        self.assertFalse(rated['confirmed'])

    def test_volume_page_helper(self):
        self.assertTrue(core.volume_page_match(self.ref, self.cand))
        self.assertFalse(core.volume_page_match(self.ref, dict(self.cand, volume='')))
        self.assertFalse(core.volume_page_match(self.ref, dict(self.cand, page='e1099')))


class DuplicateRegistrationTests(unittest.TestCase):
    def test_same_work_registered_twice_is_not_ambiguity(self):
        ref = sample_refs()[27]          # Steiner et al., Mol. Cell. Biol. 13, 4578–4587
        base = dict(title=ref.title, authors=['Steiner NC'], year=1993, years=[1993],
                    source='Crossref', kind='journal-article',
                    venue='Molecular and Cellular Biology',
                    publisher='', volume='13', issue='8', page='4578-4587')
        short = dict(base, doi='10.1128/mcb.13.8.4578')
        long_ = dict(base, doi='10.1128/mcb.13.8.4578-4587.1993')

        class Client(_FakeClient):
            def crossref_search(self, ref, fallback=False):
                return [long_, short]
        result = core.resolve(ref, Client(), False)
        self.assertEqual(result.status, '已确认')
        self.assertEqual(result.doi, '10.1128/mcb.13.8.4578',
                         '同一著作应优先较短的规范 DOI')

    def test_different_pages_mean_different_works(self):
        ref = sample_refs()[22]          # Allshire et al., Cell 76, 157–169
        base = dict(title=ref.title, authors=['Allshire RC'], year=1994, years=[1994],
                    source='Crossref', kind='journal-article', venue='Cell',
                    publisher='', volume='76', issue='', page='157-169')
        a = dict(base, doi='10.1016/0092-8674(94)90180-5')
        b = dict(base, doi='10.1016/0092-8674(94)90180-6', page='170-180')

        class Client(_FakeClient):
            def crossref_search(self, ref, fallback=False):
                return [a, b]
        result = core.resolve(ref, Client(), False)
        self.assertEqual(result.status, '已确认')
        self.assertEqual(result.doi, a['doi'], '卷页命中的那条应胜出')


class QueryFanOutTests(unittest.TestCase):
    def setUp(self):
        self.ref = sample_refs()[12]        # Wood et al., Nature 415, 871–880 (2002)
        self.client = core.ApiClient('', 0, 5, pathlib.Path(tempfile.mkdtemp()) / 'c.json')

    def _capture(self):
        seen = []

        def fake_get(url, params=None, **kwargs):   # 客户端新增了可选的 timeout/attempts
            seen.append(params)
            return {'message': {'items': []}}
        self.client.get = fake_get
        return seen

    def test_structured_variant_uses_fields_not_a_blob(self):
        seen = self._capture()
        self.client.crossref_search_variant(self.ref, 'title')
        params = seen[0]
        self.assertEqual(params['query.title'], self.ref.title)
        self.assertNotIn('query.bibliographic', params)
        self.assertNotIn('query.author', params)
        self.assertIn('from-pub-date:2001-01-01', params['filter'])
        self.assertIn('until-pub-date:2003-12-31', params['filter'])
        self.assertIn('type:journal-article', params['filter'])
        self.assertEqual(params['rows'], 20)

    def test_author_and_journal_variants(self):
        seen = self._capture()
        self.client.crossref_search_variant(self.ref, 'author')
        self.assertEqual(seen[0]['query.author'], 'wood')
        self.client.crossref_search_variant(self.ref, 'journal')
        self.assertEqual(seen[1]['query.container-title'], 'Nature')

    def test_journal_variant_requires_a_journal(self):
        self.ref.journal = ''
        self.assertEqual(self.client.crossref_search_variant(self.ref, 'journal'), [])

    def test_legacy_client_gets_only_the_old_calls(self):
        fake = _FakeClient()
        sources = list(core._candidate_sources(self.ref, fake))
        labels = [label for label, _ in sources]
        self.assertEqual(labels, ['Crossref', 'Crossref 纯标题串'])
        self.assertEqual([fn() for _, fn in sources], [[], []])

    def test_escalation_stops_at_first_confirmation(self):
        exact = dict(doi='10.1038/nature724', title=self.ref.title,
                     authors=['V Wood'], year=2002, years=[2002],
                     source='Crossref', kind='journal-article')
        fake = _FakeClient(hits=[exact])
        result = core.resolve(self.ref, fake, True)
        self.assertEqual(result.status, '已确认')
        self.assertEqual(fake.calls, [('crossref', False), ('crossref', True)])


class SourceAdapterTests(unittest.TestCase):
    def test_europepmc_mapping(self):
        item = {'doi': '10.1038/nature724', 'title': 'The genome sequence of X.',
                'authorString': 'Wood V, Gwilliam R, Rajandream MA', 'pubYear': '2002',
                'journalTitle': 'Nature', 'journalVolume': '415', 'pageInfo': '871-880'}
        cand = core.europepmc_to_candidate(item)
        self.assertEqual(cand['doi'], '10.1038/nature724')
        self.assertEqual(cand['title'], 'The genome sequence of X')
        self.assertEqual(cand['year'], 2002)
        self.assertEqual(cand['authors'][0], 'Wood V')
        self.assertEqual(cand['source'], 'Europe PMC')
        self.assertEqual(core.first_surname(cand['authors'][0]), 'wood')

    def test_openalex_mapping_strips_doi_url(self):
        item = {'doi': 'https://doi.org/10.1038/nature724', 'title': 'The genome sequence of X',
                'publication_year': 2002, 'type': 'article',
                'authorships': [{'author': {'display_name': 'Vanessa Wood'}}],
                'primary_location': {'source': {'display_name': 'Nature'}}}
        cand = core.openalex_to_candidate(item)
        self.assertEqual(cand['doi'], '10.1038/nature724')
        self.assertEqual(cand['authors'], ['Vanessa Wood'])
        self.assertEqual(cand['venue'], 'Nature')
        self.assertEqual(cand['kind'], 'article')

    def test_unrecognised_shape_is_not_cached_as_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = storage.MetadataCache(pathlib.Path(tmp) / 'cache' / 'metadata.json')
            cache.put('unknown', {'somethingNew': [{'doi': '10.1/x'}]})
            self.assertIsNone(cache.get('unknown'))
            self.assertIn('未识别', cache.warning)
            cache.put('miss', {}, negative=True)          # 404 负缓存仍然写入
            self.assertEqual(cache.get('miss'), {})

    def test_lucene_escape_drops_control_characters(self):
        self.assertEqual(core._lucene_escape('a:b "c" (d)'), 'a b c d')


class SanitizerTests(unittest.TestCase):
    def test_europepmc_and_openalex_are_cached_with_whitelisted_fields_only(self):
        epmc = {'resultList': {'result': [{'doi': '10.1/x', 'title': 'T', 'abstractText': 'SECRET',
                                           'authorString': 'A B', 'pubYear': '2002'}]}}
        clean = storage.sanitize_response(epmc)
        self.assertEqual(clean, storage.sanitize_response(clean))     # 幂等
        self.assertNotIn('SECRET', json.dumps(clean))
        self.assertEqual(clean['resultList']['result'][0]['doi'], '10.1/x')

        oa = {'results': [{'doi': 'https://doi.org/10.1/y', 'title': 'T', 'publication_year': 2002,
                           'type': 'article', 'abstract_inverted_index': {'SECRET': [0]},
                           'authorships': [{'author': {'display_name': 'A B', 'orcid': 'SECRET'}}],
                           'primary_location': {'source': {'display_name': 'Nature'}}}]}
        clean = storage.sanitize_response(oa)
        self.assertEqual(clean, storage.sanitize_response(clean))
        self.assertNotIn('SECRET', json.dumps(clean))
        self.assertEqual(clean['results'][0]['authorships'][0]['author']['display_name'], 'A B')


class LlmBoundaryTests(unittest.TestCase):
    def test_bad_or_missing_doi_is_dropped(self):
        payload = {'candidates': [
            {'doi': 'not-a-doi', 'title': 'x'},
            {'doi': '', 'title': 'y'},
            {'doi': '10.1038/nature724', 'title': 'Real', 'year': 2002, 'authors': ['Wood, V.']},
            {'doi': '10.1038/nature724', 'title': 'duplicate'},
        ]}
        cands = doi_llm.parse_candidates(payload)
        self.assertEqual([c['doi'] for c in cands], ['10.1038/nature724'])
        self.assertIs(cands[0]['verified'], False)
        self.assertEqual(cands[0]['source'], 'LLM')

    def test_json_is_found_inside_noisy_output(self):
        noisy = 'thinking...\n{"candidates":[{"doi":"10.1/x","title":"t"}]}\ndone'
        self.assertEqual(doi_llm._extract_json(noisy)['candidates'][0]['doi'], '10.1/x')
        self.assertIsNone(doi_llm._extract_json('no json here'))

    def test_disabled_without_env_command(self):
        with patch.dict('os.environ', {}, clear=False):
            import os
            os.environ.pop(doi_llm.CMD_ENV, None)
            self.assertFalse(doi_llm.enabled())

    def test_llm_candidate_can_never_be_auto_confirmed(self):
        ref = sample_refs()[12]
        cand = dict(doi='10.9999/invented', title=ref.title, authors=['Wood, V.'],
                    year=ref.year, years=[ref.year], source='LLM', kind='journal-article',
                    venue='Nature', publisher='', volume='', issue='', page='', verified=False)
        rated = core.assess(ref, cand)
        self.assertTrue(rated['title_score'] >= 0.93)
        self.assertIs(rated['author_ok'], True)
        self.assertEqual(rated['year_gap'], 0)
        self.assertFalse(rated['confirmed'], 'LLM 候选不得自动确认')

        same = dict(cand, verified=True)
        self.assertTrue(core.assess(ref, same)['confirmed'], '同一份元数据经实体校验后可确认')

    def test_resolve_reports_llm_candidate_as_review_only(self):
        ref = sample_refs()[12]
        invented = dict(doi='10.9999/invented', title=ref.title, authors=['Wood, V.'],
                        year=ref.year, years=[ref.year], source='LLM', kind='journal-article',
                        venue='Nature', publisher='', volume='', issue='', page='', verified=False)

        class LlmClient(_FakeClient):
            def llm_search(self, ref):
                return [invented]
        client = LlmClient()
        client.source_flags = {'europepmc': False, 'openalex': False, 'llm': True}
        result = core.resolve(ref, client, False)
        self.assertNotEqual(result.status, '已确认')
        self.assertEqual(result.status, '待核查')
        self.assertIn('LLM', result.comment)


if __name__ == '__main__':
    unittest.main()
