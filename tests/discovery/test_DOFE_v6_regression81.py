"""DOI Finder v5 offline regression fixture for the user's PDF bibliography."""
import pathlib, tempfile, unittest
from litman.discovery import DOFE_v6 as m
here=pathlib.Path(__file__).resolve().parent
text=(here/'qa'/'sample_references_81.txt').read_text('utf-8')
refs=m.parse_references(text)

class Regression81(unittest.TestCase):
    def test_references_boundaries(self):
        self.assertEqual(len(refs),81)
        self.assertTrue(all(x.title and x.author for x in refs))
        self.assertFalse(any('Haven, Yale' in x.author for x in refs))
    def test_names_year_and_title(self):
        table={'Bakhurst, D':('Il’enkov on education',2005),
               'Haslanger, S':('Changing the ideology and culture of philosophy: Not by reason (alone)',2008),
               'Department of Basic Education':('Report of the Task Team for the Review of the Implementation of the National Curriculum Statement: Final report',2009),
               'McDowell, J':('What myth?',2007),
               'Weber, M':('Science as a vocation',1958)}
        for author,(title,yr) in table.items():
            self.assertTrue(any(r.title==title and r.year==yr for r in refs if r.author==author),(author,title))
        self.assertEqual(next(r for r in refs if '(In press)' in r.raw).year,None)
    def test_legacy_extra_journal_removed(self):
        for phrase in ('Forms of knowledge and curriculum coherence',
                       'Three educational scenarios for the future: Lessons from the sociology of knowledge',
                       'Disciplinary knowledge for all, the secondary history curriculum and history teachers’ achievement'):
            self.assertEqual(sum(r.title.lower()==phrase.lower() for r in refs),1, phrase)
    def test_publication_kinds(self):
        article=next(r for r in refs if r.title=='Forms of knowledge and curriculum coherence')
        book=next(r for r in refs if r.title=='The formation of reason')
        chapter=next(r for r in refs if r.title=='Knowledge, knowers and knowing')
        self.assertEqual(m.infer_reference_kind(article.raw),'journal-article')
        self.assertEqual(m.infer_reference_kind(book.raw),'book')
        self.assertEqual(m.infer_reference_kind(chapter.raw),'book-chapter')
    def test_journal_work_would_be_confirmed(self):
        r=next(r for r in refs if r.title=='Forms of knowledge and curriculum coherence')
        candidate={'doi':'10.1080/13639080902957905','title':r.title,'authors':['Johan Muller'],
                   'year':2009,'years':[2009],'source':'Crossref','kind':'journal-article'}
        result=m.assess(r,candidate)
        self.assertTrue(result['confirmed'], result)
    def test_book_review_cannot_masquerade_as_book(self):
        r=next(r for r in refs if r.title=='The formation of reason')
        candidate={'doi':'10.1000/fictional-review','title':r.title,'authors':['David Bakhurst'],
                   'year':2012,'years':[2012],'source':'Crossref','kind':'journal-article'}
        self.assertFalse(m.assess(r,candidate)['confirmed'])
        self.assertFalse(m.assess(r,candidate)['type_ok'])
    def test_wrong_year_cannot_be_confirmed(self):
        r=next(r for r in refs if r.title=='The formation of reason')
        candidate={'doi':'10.1000/fictional-edition','title':r.title,'authors':['David Bakhurst'],
                   'year':2007,'years':[2007],'source':'Crossref','kind':'book'}
        self.assertFalse(m.assess(r,candidate)['confirmed'])
    def test_crossref_query_does_not_include_journal_name(self):
        r=next(r for r in refs if r.title=='Forms of knowledge and curriculum coherence')
        with tempfile.TemporaryDirectory() as tmp:
            client=m.ApiClient('',0,1,pathlib.Path(tmp)/'cache.json')
            seen=[]
            def fakeget(url,params=None,**kwargs):
                seen.append(params)
                return {'message':{'items':[]}}
            client.get=fakeget
            client.crossref_search(r)
            self.assertEqual(len(seen),1)
            self.assertIn('Forms of knowledge',seen[0]['query.bibliographic'])
            self.assertNotIn('Journal of Education and Work',seen[0]['query.bibliographic'])
    def test_title_only_fallback(self):
        r=next(r for r in refs if r.title=='Forms of knowledge and curriculum coherence')
        exact={'doi':'10.1080/13639080902957905','title':r.title,'authors':['Johan Muller'],
               'year':2009,'years':[2009],'source':'Crossref','kind':'journal-article'}
        class FakeClient:
            def __init__(self):self.calls=[]
            def crossref_search(self,ref,fallback=False):
                self.calls.append(fallback)
                return [exact] if fallback else []
            def datacite_search(self,ref):raise AssertionError('DataCite should not be called')
        fake=FakeClient()
        result=m.resolve(r,fake)
        self.assertEqual(result.status,'已确认')
        self.assertEqual(result.doi,exact['doi'])
        self.assertEqual(fake.calls,[False,True])

if __name__=='__main__': unittest.main(verbosity=2)
