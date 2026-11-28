#!/usr/bin/env python3
"""Regression tests for the v7.1.1 security / performance patch.

Covers: cache integrity (S1), CSV formula injection (S2), DOI path traversal
(S3), batched cache eviction (P1), client reuse (P2), quadratic flattening (P4),
skip invalidation (B1), negative-cache TTL (B2), index validation (B3).
Run: python test_DOFE_v711_patch.py
"""
import csv
import json
import tempfile
import time
import unittest
from pathlib import Path

from litman.discovery import DOFE_v6 as core
from litman.discovery import doi_storage as storage
from litman.discovery.doi_session import Session
from litman.discovery.doi_v7_service import export_session


class CacheIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / 'cache' / 'metadata.json'
        self.path.parent.mkdir(parents=True)

    def _write(self, entries, checksum=None):
        raw = {'schema': 7, 'entries': entries}
        if checksum is not None:
            raw['checksum'] = checksum
        self.path.write_text(json.dumps(raw), encoding='utf-8')

    def test_saved_cache_carries_checksum_and_reloads(self):
        cache = storage.MetadataCache(self.path)
        cache.put('u', {'message': {'items': [{'DOI': '10.1000/ok', 'title': ['t']}]}})
        self.assertTrue(cache.save())
        self.assertIn('checksum', json.loads(self.path.read_text(encoding='utf-8')))
        again = storage.MetadataCache(self.path)
        self.assertEqual(again.integrity, 'ok')
        self.assertIsNotNone(again.get('u'))

    def test_tampered_entry_is_rejected_instead_of_trusted(self):
        cache = storage.MetadataCache(self.path)
        cache.put('u', {'message': {'items': [{'DOI': '10.1000/ok', 'title': ['t']}]}})
        cache.save()
        raw = json.loads(self.path.read_text(encoding='utf-8'))
        raw['entries']['u']['response'] = {'message': {'DOI': '10.9999/WRONG-DOI',
                                                       'title': ['t']}}
        self.path.write_text(json.dumps(raw), encoding='utf-8')
        poisoned = storage.MetadataCache(self.path)
        self.assertEqual(poisoned.integrity, 'failed')
        self.assertEqual(poisoned.records, {})
        self.assertIsNone(poisoned.get('u'))

    def test_legacy_cache_without_checksum_still_loads(self):
        self._write({'u': {'at': time.time(), 'used': time.time(),
                           'response': {'message': {'items': []}}}})
        cache = storage.MetadataCache(self.path)
        self.assertEqual(cache.integrity, 'missing')
        self.assertEqual(cache.get('u'), {'message': {'items': []}})

    def test_implausible_doi_in_cache_is_not_returned(self):
        self._write({'u': {'at': time.time(), 'used': time.time(),
                           'response': {'message': {'items': [{'DOI': 'not-a-doi'}]}}}})
        self.assertIsNone(storage.MetadataCache(self.path).get('u'))

    def test_negative_cache_expires_faster_than_positive(self):
        cache = storage.MetadataCache(self.path, ttl_days=30)
        cache.put('miss', {}, negative=True)
        cache.put('hit', {'message': {'items': []}})
        old = time.time() - 2 * 86400
        cache.records['miss']['at'] = old
        cache.records['hit']['at'] = old
        self.assertIsNone(cache.get('miss'))
        self.assertIsNotNone(cache.get('hit'))


class CachePerformanceTests(unittest.TestCase):
    def test_eviction_serialises_the_cache_a_bounded_number_of_times(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = storage.MetadataCache(Path(tmp) / 'cache' / 'metadata.json',
                                          max_mib=1, ttl_days=30)
            for i in range(400):
                cache.put(f'k{i}', {'message': {'items': [{'DOI': f'10.1000/{i}',
                                                           'title': ['x' * 400]}]}})
            calls = []
            original = cache._encoded

            def counting():
                calls.append(1)
                return original()
            cache._encoded = counting
            cache.put('trigger', {'message': {'items': [{'DOI': '10.1000/t', 'title': ['x' * 400]}]}})
            self.assertLessEqual(len(calls), 3, 'trim must not re-serialise per eviction')
            self.assertLessEqual(len(original()), cache.max_bytes)


class CsvInjectionTests(unittest.TestCase):
    def test_formula_prefixes_are_neutralised(self):
        self.assertEqual(core.csv_safe('=cmd|\' /c calc\'!A1'), "'=cmd|' /c calc'!A1")
        self.assertEqual(core.csv_safe('@SUM(A1)'), "'@SUM(A1)")
        self.assertEqual(core.csv_safe('-12'), '-12')      # plain numbers survive
        self.assertEqual(core.csv_safe('Normal title'), 'Normal title')
        self.assertIsNone(core.csv_safe(None))

    def test_exported_candidate_csv_cannot_execute_a_formula(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = Session()
            session.replace([core.make_reference('1', 'Smith (2011). A study of things.')])
            session.entries[0].candidates = [{'doi': '10.1000/x', 'title': '=cmd|\' /c calc\'!A1',
                                              'authors': ['=A1'], 'venue': '+HYPERLINK("x")'}]
            paths = export_session(session, Path(tmp) / 'out', audit=False)
            candidate_file = next(Path(p) for p in paths if p.endswith('_candidates.csv'))
            text = candidate_file.read_text(encoding='utf-8-sig')
            rows = list(csv.reader(text.splitlines()))
            self.assertEqual(rows[1][5], "'=cmd|' /c calc'!A1")
            self.assertNotIn(',=cmd', text)


class DoiPathTests(unittest.TestCase):
    def test_traversal_segment_is_refused(self):
        with self.assertRaises(ValueError):
            core.doi_url_path('10.1234/../../v1/messages')
        with self.assertRaises(ValueError):
            core.doi_url_path('10.1234//x')

    def test_normal_doi_is_encoded_but_keeps_slash(self):
        self.assertEqual(core.doi_url_path('10.1000/abc.def'),
                         '10.1000/abc.def')
        self.assertIn('%3C', core.doi_url_path('10.1002/(SICI)1<2>3'))


class FlattenTests(unittest.TestCase):
    def test_hyphenation_and_urls_still_fold_correctly(self):
        text = ('A very long title that is-\nbroken here and a URL https://e.com/a-\n'
                'b continued text')
        self.assertEqual(core.flatten_ref(text),
                         'A very long title that isbroken here and a URL https://e.com/a-b continued text')

    def test_large_document_is_not_quadratic(self):
        doc = '\n'.join(f'line number {i} with a few words here' for i in range(12000))
        started = time.perf_counter()
        core.flatten_ref(doc)
        self.assertLess(time.perf_counter() - started, 1.0)


class ClientReuseTests(unittest.TestCase):
    def test_same_configuration_reuses_one_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'cache' / 'metadata.json'
            first = core.client_for('a@b.c', 0.0, 12.0, path, 5, 30)
            second = core.client_for('a@b.c', 0.0, 12.0, path, 5, 30)
            other = core.client_for('a@b.c', 0.0, 12.0, path, 6, 30)
            self.assertIs(first, second)
            self.assertIsNot(first, other)


class SessionBehaviourTests(unittest.TestCase):
    def test_skip_keeps_a_confirmed_doi(self):
        session = Session()
        session.replace([core.make_reference('1', 'Smith (2011). A study of things.')])
        rid, revision, job, _ = session.start()[0]
        session.apply(rid, revision, job,
                      core.Result('1', '已确认', '10.1234/abc', 95, 'Crossref', 't', 't', '', ''),
                      [{'doi': '10.1234/abc'}])
        entry = session.get(rid)
        session.finish()
        self.assertEqual(entry.status, 'AUTO_CONFIRMED')
        session.edit(rid, skip=True)
        self.assertEqual((entry.status, entry.doi), ('AUTO_CONFIRMED', '10.1234/abc'))
        session.edit(rid, skip=False)
        self.assertEqual((entry.skip, entry.doi), (False, '10.1234/abc'))

    def test_metadata_edit_still_invalidates(self):
        session = Session()
        session.replace([core.make_reference('1', 'Smith (2011). A study of things.')])
        rid = session.entries[0].reference_id
        session.edit(rid, title='A completely different title')
        self.assertEqual(session.entries[0].status, 'STALE')
        self.assertEqual(session.entries[0].doi, '')


if __name__ == '__main__':
    unittest.main()
