"""DOI Finder v7 headless acceptance tests. Does NOT replace Windows E2E."""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from litman.discovery import DOFE_v6 as core
from litman.discovery.doi_session import Session
from litman.discovery.doi_service import Settings, parse_preview
from litman.discovery.doi_v7_service import search_pending, export_session
from litman.discovery.doi_storage import MetadataCache, SafeCleaner, CleanupItem, sanitize_response, guarded, TechLog

class V7SessionTests(unittest.TestCase):
    def setUp(self):
        self.s=Session()
        self.refs=[core.make_reference(str(i),f'Author, A. (2000) Study of testing and science number {i}, Journal of Science, 2, 30.')
                   for i in range(1,4)]
        self.s.append(self.refs)

    def resolve(self, rid, doi, status='已确认', candidates=None):
        e=self.s.get(rid)
        item=(rid,e.revision,self.s.job_id,e.ref)
        result=core.Result(e.ref.number,status,doi,98,'Crossref',e.ref.title,
                           e.ref.title,'OK',e.ref.raw)
        self.assertTrue(self.s.apply(item[0],item[1],item[2],result,candidates or []))

    def test_order_dedup_and_review_exclusion(self):
        a,b,c=self.s.entries
        self.s.start()
        self.resolve(c.reference_id,'10.1000/ABC')
        self.resolve(a.reference_id,'10.1000/abc')
        self.resolve(b.reference_id,'10.1000/B')
        self.s.finish()
        self.assertEqual(self.s.dois(),['10.1000/abc','10.1000/b'])
        self.assertEqual(self.s.dois({c.reference_id}),['10.1000/abc'])
        self.assertEqual(self.s.doi_text(),'10.1000/abc\n10.1000/b')

    def test_edit_immediately_invalidates_and_requeries_only_changed(self):
        ids=[e.reference_id for e in self.s.entries]
        self.s.start()
        for rid in ids:self.resolve(rid,'10.1234/'+rid)
        self.s.finish()
        self.s.copy_succeeded(all_confirmed=True)
        self.assertFalse(self.s.unsaved_confirmed)
        old_rev=self.s.entries[1].revision
        self.s.edit(ids[1],title='a new title')
        self.assertEqual(self.s.entries[1].revision,old_rev+1)
        self.assertEqual(len(self.s.dois()),2)
        self.assertTrue(self.s.unsaved_confirmed)
        new=core.make_reference('4','Another, A. (2001) Yet another article for software testing, Journal of Tests, 8, 10.')
        self.s.append([new])
        jobs=self.s.start()
        self.assertEqual({x[0] for x in jobs},{ids[1],self.s.entries[-1].reference_id})
        self.s.finish()
        self.assertEqual([e.status for e in self.s.entries],
                         ['AUTO_CONFIRMED','CANCELLED_PENDING','AUTO_CONFIRMED','CANCELLED_PENDING'])

    def test_manual_decision_and_undo_and_exclude(self):
        rid=self.s.entries[0].reference_id
        c=[{'doi':'10.1000/review','source':'Crossref','title':'Review'}]
        self.s.start()
        self.resolve(rid,'','待核查',c)
        self.s.finish()
        self.assertEqual(self.s.dois(),[])
        self.s.confirm(rid,'10.1000/review')
        self.assertEqual(self.s.dois(),['10.1000/review'])
        self.s.undo(rid)
        self.assertEqual(self.s.dois(),[])
        self.s.exclude(rid,'10.1000/review')
        with self.assertRaises(ValueError):self.s.confirm(rid,'10.1000/review')
        with self.assertRaises(ValueError):self.s.confirm(rid,'10.1000/not_from_source')

    def test_result_revision_stale_callback_guard(self):
        e=self.s.entries[0]
        job=self.s.start()[0]
        with self.assertRaises(RuntimeError):self.s.edit(e.reference_id,title='new')
        self.s.stopping()
        self.s.finish()
        self.s.edit(e.reference_id,title='new')
        result=core.Result('1','已确认','10.1000/WRONG',99,'Crossref','x','x','x','x')
        self.assertFalse(self.s.apply(job[0],job[1],job[2],result))
        self.assertNotIn('10.1000/WRONG',self.s.dois())

    def test_split_merge_retain_other_reference_id(self):
        ids=[e.reference_id for e in self.s.entries]
        self.s.split(ids[0],['First, A. (2001) First study of software tests.','Second, B. (2002) Second study of software tests.'])
        self.assertEqual(len(self.s.entries),4)
        self.assertEqual(self.s.entries[0].reference_id,ids[0])
        self.assertEqual([e.reference_id for e in self.s.entries][2:],ids[1:])
        new=self.s.entries[1].reference_id
        self.s.merge([ids[0],new])
        self.assertEqual([e.reference_id for e in self.s.entries],ids)

    def test_failed_only_retries_and_no_silent_export(self):
        self.s.start()
        ids=[e.reference_id for e in self.s.entries]
        self.resolve(ids[0],'10.1000/a')
        self.resolve(ids[1],'','查询失败')
        self.resolve(ids[2],'','未找到')
        self.s.finish()
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(os.listdir(tmp),[])
            jobs=self.s.start(retry_failed=True)
            self.assertEqual([item[0] for item in jobs],[ids[1]])
            self.s.finish()
            self.assertEqual(os.listdir(tmp),[])

    def test_explicit_export_preserves_confirmed_only(self):
        self.s.start()
        ids=[e.reference_id for e in self.s.entries]
        self.resolve(ids[0],'10.1000/a')
        self.resolve(ids[1],'10.1000/candidate','待核查',[{'doi':'10.1000/candidate','title':'x'}])
        self.resolve(ids[2],'10.1000/a')
        self.s.finish()
        with tempfile.TemporaryDirectory() as tmp:
            files=export_session(self.s,Path(tmp)/'out')
            self.assertEqual(len(files),3)
            self.assertEqual(Path(files[0]).read_text(encoding='utf-8'),'10.1000/a\n')
            self.assertTrue(Path(files[1]).exists())
            self.assertFalse(self.s.unsaved_confirmed)

class V7StorageTests(unittest.TestCase):
    def setUp(self):
        self.dir=tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root=Path(self.dir.name)

    def test_whitelist_does_not_persist_private_reference_or_full_response(self):
        path=self.root/'cache'/'metadata.json'
        cache=MetadataCache(path)
        confidential='PRIVATE REFERENCE ORIGINAL USER INPUT'
        cache.put('crossref:query',{'message':{'items':[{
            'DOI':'10.1000/example','title':['Test metadata'],'author':[{'given':'A','family':'B'}],
            'abstract':confidential,'private_reference':confidential,'title-other':confidential}]}})
        self.assertTrue(cache.save())
        saved=path.read_text(encoding='utf-8')
        self.assertNotIn(confidential,saved)
        self.assertNotIn('abstract',saved)
        self.assertEqual(cache.get('crossref:query')['message']['items'][0]['DOI'],'10.1000/example')

    def test_ttl_then_lru_then_actual_byte_bound(self):
        path=self.root/'cache'/'metadata.json'
        c=MetadataCache(path,1,30)
        c.records={'expired':{'at':time.time()-31*86400,'used':time.time(),'response':{}},
                   'old':{'at':time.time(),'used':1,'response':{}},
                   'new':{'at':time.time(),'used':time.time(),'response':{}}}
        c.trim()
        self.assertNotIn('expired',c.records)
        c.max_bytes=len(c._encoded())-1
        c.trim()
        self.assertNotIn('old',c.records)
        self.assertIn('new',c.records)
        self.assertLessEqual(len(c._encoded()),c.max_bytes)

    def test_safe_clean_never_touches_exports_or_unknown_files(self):
        (self.root/'logs').mkdir();(self.root/'cache').mkdir()
        (self.root/'logs'/'technical.log').write_text('old')
        (self.root/'cache'/'metadata.json').write_text('old')
        outside=self.root/'my_results.txt';outside.write_text('DO NOT TOUCH')
        custom=self.root/'logs'/'my_notes.txt';custom.write_text('PROTECTED')
        cleaner=SafeCleaner(self.root)
        items=cleaner.preview(advanced=True)
        self.assertEqual({i.category for i in items},{'cache','logs'})
        res=cleaner.cleanup(items)
        self.assertEqual(res['deleted'],2)
        self.assertEqual(outside.read_text(),'DO NOT TOUCH')
        self.assertEqual(custom.read_text(),'PROTECTED')
        attempt=cleaner.cleanup([CleanupItem('cache',outside,outside.stat().st_size)])
        self.assertEqual(attempt['failed'],1)
        self.assertTrue(outside.exists())

    def test_symlink_traversal_denied(self):
        outside=self.root/'outside';outside.mkdir()
        victim=outside/'precious.txt';victim.write_text('safe')
        child=self.root/'logs'
        try:child.symlink_to(outside,target_is_directory=True)
        except (OSError,NotImplementedError):self.skipTest('symlink not permitted')
        cleaner=SafeCleaner(self.root)
        self.assertEqual(cleaner.preview(advanced=True),[])
        self.assertEqual(victim.read_text(),'safe')
        with self.assertRaises(ValueError):guarded(child/'technical.log',self.root)

class V7AdditionalSafetyTests(unittest.TestCase):
    def test_readonly_cache_does_not_redirect_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'cache'/'metadata.json'
            c=MetadataCache(p)
            c.put('key',{'message':{'items':[]}})
            with patch('litman.discovery.doi_storage.atomic_write',side_effect=PermissionError('read only')):
                self.assertFalse(c.save())
                self.assertIn('内存模式',c.warning)
                self.assertIsNotNone(c.get('key'))
            self.assertFalse(p.exists())

    def test_log_sanitization_and_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'logs'/'technical.log'
            p.parent.mkdir(parents=True)
            p.write_text('not json\n'+json.dumps({'utc':'2000-01-01T00:00:00+00:00',
                'event':'finish','count':2,'sensitive':'HIDDEN'})+'\n',encoding='utf-8')
            log=TechLog(path=p,max_mib=1,retention_days=14)
            log.event('finish',count=3)
            current=p.read_text()
            self.assertNotIn('HIDDEN',current)
            self.assertNotIn('2000',current)
            self.assertIn('"count": 3',current)

    def test_export_rollback_restores_existing_files(self):
        from litman.discovery.doi_v7_service import export_session
        from litman.discovery import doi_v7_service as service
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)/'result'
            files=[base.parent/(base.name+s) for s in ('_dois.txt','_audit.csv','_candidates.csv')]
            for f in files:f.write_text('OLD')
            s=Session()
            original_replace=os.replace
            counter={'n':0}
            def sabotage(src,dst):
                # Fail while publishing staged artifacts after backing up old files.
                if '/backup/' not in str(dst).replace('\\','/') and '.dofe_export_' in str(src):
                    counter['n']+=1
                    if counter['n']==2:raise OSError('disk full')
                return original_replace(src,dst)
            with patch.object(service.os,'replace',side_effect=sabotage):
                with self.assertRaises(OSError):export_session(s,base)
            self.assertEqual([f.read_text() for f in files],['OLD','OLD','OLD'])
            self.assertIsNone(s.last_export_revision)

    def test_custom_ttl_is_applied_before_loading(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'cache'/'metadata.json'
            p.parent.mkdir()
            record={'at':time.time()-45*86400,'used':time.time()-45*86400,
                    'response':{'message':{'items':[]}}}
            p.write_text(json.dumps({'schema':7,'entries':{'key':record}}))
            c=MetadataCache(p,max_mib=1,ttl_days=90)
            self.assertIsNotNone(c.get('key'))
            expired=MetadataCache(p,max_mib=1,ttl_days=30)
            self.assertIsNone(expired.get('key'))

class V7JobTests(unittest.TestCase):
    def test_stop_preserves_finished_and_does_not_schedule_remaining(self):
        with tempfile.TemporaryDirectory() as tmp:
            s=Session()
            s.append([core.make_reference(str(i),f'Author (2001) Study of mathematics for students {i}.') for i in range(4)])
            cfg=Settings(cache_path=str(Path(tmp)/'cache'/'metadata.json'),workers=1)
            calls=[]
            begun=threading.Event(); release=threading.Event(); stop=threading.Event()
            class Fake:
                def __init__(self,*args):self.counts={'network':0,'cache':0}
                def save(self):pass
            def mocked(ref,client,enabled,cb):
                calls.append(ref.number)
                begun.set()
                release.wait(2)
                return core.Result(ref.number,'已确认','10.1000/finished',90,'Crossref',
                                   ref.title,ref.title,'',ref.raw)
            jobs=s.start()
            result={}
            def task():
                result.update(search_pending(jobs,cfg,lambda rid,rev,job,r,c,n,t:s.apply(rid,rev,job,r,c),stop))
            with patch('litman.discovery.doi_v7_service.core.ApiClient',Fake),patch('litman.discovery.doi_v7_service.core.resolve',mocked):
                thread=threading.Thread(target=task);thread.start()
                self.assertTrue(begun.wait(2))
                s.stopping();stop.set();release.set()
                thread.join(3)
            s.finish()
            self.assertFalse(thread.is_alive())
            self.assertEqual(calls,['0'])
            self.assertEqual(result['finished'],1)
            self.assertEqual([e.status for e in s.entries],
                             ['AUTO_CONFIRMED','CANCELLED_PENDING','CANCELLED_PENDING','CANCELLED_PENDING'])
            self.assertEqual(s.dois(),['10.1000/finished'])

    def test_incremental_job_receives_versioned_results_and_no_disk_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            s=Session()
            s.append([core.make_reference(str(i),f'Author (2001) Book title of system {i}.') for i in range(3)])
            cfg=Settings(cache_path=str(Path(tmp)/'cache'/'metadata.json'),workers=2)
            calls=[]
            class Fake:
                def __init__(self,*args):
                    self.counts={'network':0,'cache':0}
                def save(self):pass
            def mocked(ref, client, use_datacite, on_candidate):
                calls.append(ref.number)
                on_candidate(ref.number,[{'doi':'10.1000/'+ref.number,'source':'Crossref'}])
                return core.Result(ref.number,'已确认','10.1000/'+ref.number,99,'Crossref',ref.title,'','',ref.raw)
            items=s.start()
            with patch('litman.discovery.doi_v7_service.core.ApiClient',Fake), patch('litman.discovery.doi_v7_service.core.resolve',mocked):
                report=search_pending(items,cfg,lambda rid,rev,job,res,cand,done,total:s.apply(rid,rev,job,res,cand),threading.Event())
            s.finish()
            self.assertEqual(report['finished'],3)
            self.assertEqual(len(calls),3)
            self.assertEqual(len(s.dois()),3)
            self.assertEqual(list(Path(tmp).rglob('*')),[])
            s.append([core.make_reference('3','Author (2001) New book title.')])
            self.assertEqual(len(s.start()),1)
            s.finish()

if __name__=='__main__':unittest.main()
