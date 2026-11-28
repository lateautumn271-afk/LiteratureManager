import csv
import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from litman.discovery import DOFE_v6 as core
from litman.discovery import doi_service as svc


class V6AuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)

    def candidate(self, **kwargs):
        result=dict(doi='10.1000/example.1',title='On Bullshit',authors=['Harry Frankfurt'],
                    year=2005,years=[2005],kind='book',source='Crossref',
                    venue='',publisher='Princeton University Press',volume='',issue='',page='')
        result.update(kwargs)
        return result

    def test_short_book_title_requires_publisher(self):
        r=core.make_reference('1','Frankfurt, H. (2005) On Bullshit (Princeton, Princeton University Press).')
        self.assertTrue(core.assess(r,self.candidate())['confirmed'])
        self.assertFalse(core.assess(r,self.candidate(publisher='Random House'))['confirmed'])
        self.assertFalse(core.assess(r,self.candidate(kind='journal-article'))['confirmed'])

    def test_short_journal_title_requires_venue(self):
        r=core.make_reference('1','McDowell, J. (2007) What myth?, Inquiry, 50(4), 338–351.')
        c=self.candidate(title='What myth?',authors=['John McDowell'],year=2007,years=[2007],
                         kind='journal-article',venue='Inquiry',publisher='',doi='10.1080/00201740701489211')
        self.assertTrue(core.assess(r,c)['confirmed'])
        self.assertFalse(core.assess(r,{**c,'venue':'Journal of Other Subjects'})['confirmed'])

    def test_save_load_config(self):
        p=self.root/'nested'/'settings.json'
        cfg=svc.Settings(workers=3,output_dir=str(self.root/'outputs'))
        svc.save_settings(cfg,p)
        self.assertEqual(svc.load_settings(p).workers,3)
        p.write_text('{broken',encoding='utf8')
        with self.assertRaises(ValueError): svc.load_settings(p)

    def test_invalid_config(self):
        with self.assertRaises(ValueError): svc.Settings(workers=0).validate()
        with self.assertRaises(ValueError): svc.Settings(reference_style='guess').validate()
        with self.assertRaises(ValueError): svc.Settings(limit=-1).validate()

    def test_parse_export(self):
        cfg=svc.Settings(output_dir=str(self.root))
        text='''References\nBecher, T. (1994) The significance of disciplinary differences, Studies in Higher Education, 19(2), 151–161.\nMcDowell, J. (2007) What myth?, Inquiry, 50(4), 338–351.'''
        report=svc.run_job(text,cfg,'parse')
        self.assertEqual(report['counts']['识别'],2)
        with open(report['files'][0],encoding='utf-8-sig') as stream:
            rows=list(csv.DictReader(stream))
        self.assertEqual(rows[0]['title'],'The significance of disciplinary differences')

    def test_extract_outputs_unique_dois(self):
        cfg=svc.Settings(output_dir=str(self.root))
        report=svc.run_job('10.1000/ABC\n10.1000/abc\n10.1000/xyZ',cfg,'extract')
        self.assertEqual(report['counts']['原文 DOI'],2)
        self.assertEqual(len(Path(report['files'][0]).read_text(encoding='utf-8-sig').splitlines()),2)

    def test_online_workflow_with_fake_client(self):
        cfg=svc.Settings(output_dir=str(self.root), workers=2,cache_path=str(self.root/'cache.json'))
        text='''Becher, T. (1994) The significance of disciplinary differences, Studies in Higher Education, 19(2), 151–161.\nFrankfurt, H. (2005) On Bullshit (Princeton, Princeton University Press).'''
        class FakeClient:
            def __init__(self,*args):
                self.counts={'network':2,'cache':0}
            def save(self):
                pass
        def fake_resolve(ref,client,use_datacite,candidate_callback):
            doi='10.1000/fake'+ref.number
            cand={'doi':doi,'title':ref.title,'score':100.0,'title_score':1.0,
                  'confirmed':True,'kind':'journal-article','source':'Crossref','author_ok':True,
                  'year_gap':0,'type_ok':True,'year':ref.year}
            candidate_callback(ref.number,[cand])
            return core.Result(ref.number,'已确认',doi,100,'Crossref',ref.title,ref.title,'模拟测试',ref.raw)
        progresses=[]
        with patch.object(svc.core,'ApiClient',FakeClient), patch.object(svc.core,'resolve',fake_resolve):
            report=svc.run_job(text,cfg,'search',on_progress=lambda n,t,r: progresses.append((n,t)))
        self.assertEqual(report['counts']['已确认'],2)
        self.assertEqual(len(progresses),2)
        self.assertEqual(len(report['files']),4)
        self.assertTrue(all(Path(path).exists() for path in report['files']))
        with open(report['files'][2],encoding='utf-8-sig') as stream:
            self.assertEqual(len(list(csv.DictReader(stream))),2)

    def test_candidate_report_no_auto_confirm_false(self):
        r=core.Result('4','待核查','10.1111/test',83,'Crossref','A title','A Title','年份不匹配','Original')
        core.export_review(str(self.root/'review'),[r],{'4':[{'doi':'10.1111/test','title':'A Title','year':2000,'confirmed':False}]},quiet=True)
        with open(self.root/'review_review_queue.csv',encoding='utf-8-sig') as stream:
            queue=list(csv.DictReader(stream))
        self.assertEqual(queue[0]['status'],'待核查')
        self.assertEqual(queue[0]['top_candidate_url'],'https://doi.org/10.1111/test')


if __name__=='__main__':unittest.main(verbosity=2)
