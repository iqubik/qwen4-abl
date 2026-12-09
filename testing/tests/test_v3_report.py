import copy, unittest
from v3_core import Profile
from v3_planner import validate_stage
from v3_report import report

class ReportTest(unittest.TestCase):
    def fixtures(self, gain=.2, candidate=None):
        candidate=candidate or Profile(ubatch=256); p=validate_stage(candidate); out=[]
        for c in p['cases']:
            a=Profile(**c['profile'])==Profile(); work=c['workload']; sec=100 if a else 100*(1-gain)
            n=4 if work=='warm' else 1
            steps=[{'valid':True,'request_sha256':'req','template_sha256':'tmpl','token_ids_sha256':'tokens','prompt_tokens':110000} for _ in range(n)]
            q={'passed':True,'correct':10,'total':10}
            if work=='warm': q=[q.copy() for _ in range(4)]
            if work=='tools': q={'passed':True,'hidden':{'total':1000,'passed':1000},'public':{'total':5,'passed':5},'tested_final_revision':True}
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
    def test_memory_gate(self):
        p,r=self.fixtures(.01)
        for x in r:
            if x['case']['profile']['ubatch']==256: x['memory']['min_ram_gib']=7.2
        result=report(p,r); self.assertTrue(result['gate_passed']); self.assertTrue(result['memory_gate']); self.assertFalse(result['performance_gate'])
