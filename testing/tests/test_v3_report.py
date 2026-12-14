import copy, unittest
from v3_core import Profile
from v3_planner import validate_stage
from v3_report import report

class ReportTest(unittest.TestCase):
    def fixtures(self, gain=.2, candidate=None):
        candidate=candidate or Profile(ubatch=256); p=validate_stage(candidate); out=[]
        for c in p['cases']:
            a=Profile(**c['profile'])==Profile(); work=c['workload']; sec=100 if a else 100*(1-gain)
            n=4 if work=='warm' else 2 if work=='tools' else 1
            steps=[{'valid':True,'request_sha256':'req','template_sha256':'tmpl','token_ids_sha256':'tokens',
                    'prompt_tokens':c['target'],'wall_seconds':sec/n,'cache_tokens':0,'finish_reason':'stop'} for _ in range(n)]
            q={'passed':True,'correct':10,'total':10,'finish_reason':'stop'}
            if work=='warm':
                q=[{'passed':True,'correct':count,'total':count,'finish_reason':'stop'} for count in (3,2,2,3)]
                for step in steps[1:]: step.update(cache_tokens=109999,common_prefix_tokens=110000)
            if work=='tools':
                steps[0]['finish_reason']='tool_calls'
                q={'passed':True,'hidden':{'total':1000,'passed':1000},'public':{'total':5,'passed':5},'tested_final_revision':True,
                   'final_json':True,'completed_with_stop':True}
            w={'passed':True,'wall_seconds':sec,'steps':steps,'quality':q,'corpus_sha256':work+str(c['seed']),'cache_reuse_90pct':True}
            out.append({'case':c,'status':'PASS','memory':{'memory_safe':True,'min_ram_gib':6,'min_vram_mib':700},'log_evidence':{'no_reported_hard_error':True},'workload_result':w})
        return p,out
    def test_accept_only_manual(self):
        p,r=self.fixtures(); x=report(p,r); self.assertTrue(x['gate_passed']); self.assertFalse(x['production_approved']); self.assertEqual(x['recommended_profile']['ubatch'],256)
    def test_slow_candidate(self):
        p,r=self.fixtures(.02); x=report(p,r); self.assertFalse(x['gate_passed']); self.assertEqual(x['recommended_profile']['ubatch'],128)
    def test_missing_pair(self):
        p,r=self.fixtures(); self.assertFalse(report(p,r[:-1])['gate_passed'])
    def test_wrong_corpus(self):
        p,r=self.fixtures(); r[3]['workload_result']['corpus_sha256']='bad'; self.assertFalse(report(p,r)['gate_passed'])
    def test_cache_failure(self):
        p,r=self.fixtures(); r[3]['workload_result']['cache_reuse_90pct']=False; self.assertFalse(report(p,r)['gate_passed'])
    def test_reference_failure(self):
        p,r=self.fixtures(); r[0]['status']='QUALITY_FAIL'; self.assertFalse(report(p,r)['gate_passed'])
    def test_no_mtp_proof(self):
        p,r=self.fixtures(candidate=Profile(mtp=1)); self.assertFalse(report(p,r)['gate_passed'])
    def test_mtp_candidate_requires_real_positive_counters(self):
        for evidence, expected in (
                ({'verified':True,'draft_tokens':8,'accepted_tokens':3},True),
                ({'verified':True},False),
                ({'verified':True,'draft_tokens':0,'accepted_tokens':0},False),
                ({'verified':'yes','draft_tokens':8,'accepted_tokens':3},False)):
            p,rs=self.fixtures(candidate=Profile(mtp=1))
            for r in rs:
                if r['case']['profile']['mtp']:
                    r['workload_result']['mtp_evidence']=evidence
            with self.subTest(evidence=evidence):
                self.assertIs(report(p,rs)['gate_passed'],expected)
    def test_false_passes_on_incomplete_evidence_are_rejected(self):
        for kind in ('wrong-order','tiny-quality','fake-cache','bad-wall','tool-no-stop','duplicate','same-holdout','empty-first-request','reported-repair-false','bad-quality-shape'):
            p,rs=self.fixtures()
            warm=rs[0]['workload_result']; quality=rs[1]['workload_result']; tools=rs[2]['workload_result']
            if kind=='wrong-order': p['cases'][:3],p['cases'][3:6]=p['cases'][3:6],p['cases'][:3]
            elif kind=='tiny-quality': quality['quality'].update(correct=1,total=1)
            elif kind=='fake-cache': warm['steps'][1]['cache_tokens']=0
            elif kind=='bad-wall': warm['wall_seconds']=0.01
            elif kind=='tool-no-stop': tools['quality']['completed_with_stop']=False
            elif kind=='same-holdout':
                for r in rs: r['workload_result']['corpus_sha256']=r['case']['workload']
            elif kind=='empty-first-request':
                for r in rs: r['workload_result']['steps'][0]['request_sha256']=''
            elif kind=='reported-repair-false': tools['quality']['repair_passed']=False
            elif kind=='bad-quality-shape': tools['quality']=['not a report']
            elif kind=='duplicate': rs.insert(0,dict(rs[0],status='FAILED'))
            with self.subTest(kind=kind):
                self.assertFalse(report(p,rs)['gate_passed'])

    def test_memory_gate(self):
        p,r=self.fixtures(.01)
        for x in r:
            if x['case']['profile']['ubatch']==256: x['memory']['min_ram_gib']=7.2
        result=report(p,r); self.assertTrue(result['gate_passed']); self.assertTrue(result['memory_gate']); self.assertFalse(result['performance_gate'])
