import contextlib, io, json, tempfile, unittest, zipfile
from pathlib import Path
from v3_core import *
from v3_planner import *


def row(p=Profile(), name='base', pp=120.0, tg=17.0, **kw):
    obj=dict(CaseId=name,TestType='performance',Status='REUSED_EXISTING',ContextSize=CONTEXT,CacheK=p.k,CacheV=p.v,Batch=p.batch,UBatch=p.ubatch,Threads=p.threads,ThreadsBatch=p.threads_batch,FitTarget_MiB=p.fit_target,FlashAttention=p.flash,MTP=bool(p.mtp),MtpDraftNMax=p.mtp,PromptTokens=REFERENCE_PROMPT,PromptSHA256=REFERENCE_HASH,CompletionTokens=192,MemorySafe=True,PrefillTokensPerSec=pp,DecodeTokensPerSec=tg,TelemetrySamples=10,MinFreeRAM_GB=5,MinGPUFree_MiB=500,PromptMs=900000,DecodeMs=12000)
    obj.update(kw); return obj

class CoreTest(unittest.TestCase):
    def test_profile_bounds(self):
        for kw in ({'context':65536},{'context':True},{'ubatch':1024},{'threads':13},{'threads':True},{'flash':'off'},{'cpu_moe':20},{'fit_target':100},{'mtp':4}):
            with self.subTest(kw=kw),self.assertRaises(ValueError): Profile(**kw)
    def test_project_temp_dir_stays_inside_repository_tmp(self):
        from unittest.mock import patch
        expected = Path(__file__).resolve().parents[2] / 'tmp' / 'runtime'
        with patch.dict('os.environ', {}, clear=False):
            import os
            os.environ.pop('QWEN_PROJECT_TEMP', None)
            self.assertEqual(project_temp_dir(), expected)
            override = expected / 'test-run'
            os.environ['QWEN_PROJECT_TEMP'] = str(override)
            self.assertEqual(project_temp_dir(), override)
            os.environ['QWEN_PROJECT_TEMP'] = str(Path(__file__).resolve().parents[2] / 'outside-temp')
            with self.assertRaises(ValueError): project_temp_dir()

    def test_ref_prompt(self): self.assertEqual(text_sha(performance_prompt()),REFERENCE_HASH)
    def test_plan_integrity(self):
        p=pilot_plan(); self.assertEqual(len(p['cases']),2); validate_plan(p)
        p['cases'][0]['profile']['context']=65536
        with self.assertRaises(ValueError): validate_plan(p)
    def test_duplicate_case(self):
        c=case(Profile(),'cold','one')
        with self.assertRaises(ValueError): plan('screen',[c,c])
    def test_reserved_names(self):
        for s in ('../bad','CON','NUL.txt','LPT1','COM3','C:\\bad','/a','foo.'):
            self.assertFalse(valid_id(s))
    def test_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'state.json'; atomic_json(p,{'x':1}); atomic_json(p,{'x':2}); self.assertEqual(read_json(p),{'x':2}); self.assertEqual(len(list(p.parent.iterdir())),1)
    def test_planner_no_repeat(self):
        rows=[row(),row(Profile(k='q4_0',v='q4_0'),'q4',122,12),row(Profile(ubatch=256),'u256',140,18)]
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'v2.zip'
            header=dict(Engine='llama.cpp',BackendCommit=COMMIT,ContextSize=CONTEXT,ModelAlias=ALIAS,StrataIncluded=False,LowerContextSweep=False,ConfigFileModified=False,PerformancePromptSHA256=REFERENCE_HASH,FatalStop=False,Results=rows,CompletedCases=len(rows),RunId='test',FinishedAt='test')
            with zipfile.ZipFile(p,'w') as z:
                z.writestr('run/final.json',json.dumps(header)); z.writestr('run/matrix-results.json',json.dumps(rows)); z.writestr('run/matrix-state.json',json.dumps(header))
            imp=import_v2(p); self.assertEqual(len(imp['rows']),3); self.assertEqual(imp['historical_state'],'finished')
            plan_obj=screen_plan(imp,8); known={r['profile_key'] for r in imp['rows']}
            self.assertTrue(all(Profile(**x['profile']).key not in known for x in plan_obj['cases']))
            self.assertTrue(all(x['profile']['context']==CONTEXT for x in plan_obj['cases']))
            self.assertIn('u256',[x['id'] for x in plan_obj['evidence']['anchors']])
    def test_v2_raw_cache_guard(self):
        r=row(); raw={'model':ALIAS,'usage':{'total_tokens':REFERENCE_PROMPT+192,'prompt_tokens':REFERENCE_PROMPT,'completion_tokens':192,'prompt_tokens_details':{'cached_tokens':0}},'timings':{'cache_n':0,'prompt_n':REFERENCE_PROMPT,'predicted_n':192,'prompt_ms':900000,'predicted_ms':12000,'prompt_per_second':120,'predicted_per_second':17},'choices':[{'finish_reason':'length'}]}
        self.assertEqual(response_evidence(raw,r)['status'],'verified_cold_response')
        raw['timings']['cache_n']=10; self.assertEqual(response_evidence(raw,r)['status'],'unverified_raw_response')
    def test_zip_path_guard(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'bad.zip'
            with zipfile.ZipFile(p,'w') as z:z.writestr('../final.json','{}')
            with self.assertRaises(ValueError): import_v2(p)
    def test_checkpoint_tamper(self):
        import v3_planner as vp
        a=row(); b=dict(a,PrefillTokensPerSec=999)
        with self.assertRaises(ValueError): vp._compare_rows([a],[b],None)
    def test_duplicate_case_fold(self):
        c=case(Profile(),'cold','one'); d=case(Profile(),'cold','ONE')
        with self.assertRaises(ValueError): plan('screen',[c,d])
    def test_partial_refused(self):
        with self.assertRaises(ValueError): screen_plan({'historical_state':'partial_not_final','rows':[]})
    def test_validation_abba(self):
        p=validate_stage(Profile(ubatch=256)); self.assertEqual(len(p['cases']),12)
        self.assertEqual([Profile(**p['cases'][i]['profile']).ubatch for i in (0,3,6,9)],[128,256,256,128])
        self.assertEqual({x['seed'] for x in p['cases']},{281,593})
        self.assertTrue(all(x['profile']['context']==CONTEXT for x in p['cases']))
        with self.assertRaises(ValueError): validate_stage(Profile(ubatch=256),seed=281)
        with self.assertRaises(ValueError): validate_stage(Profile(mtp=2))
    def test_dry_run_no_host(self):
        from lab import cli
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'plan.json'; atomic_json(p,pilot_plan())
            with contextlib.redirect_stdout(io.StringIO()) as o: self.assertEqual(cli(['run',str(p),'--host',str(Path(d)/'missing.json')]),0)
            self.assertIn('DRY RUN ONLY',o.getvalue())
    def test_mtp_conservative(self):
        p=mtp_plan(Profile()); self.assertEqual([x['profile']['mtp'] for x in p['cases']],[0,1,1])
