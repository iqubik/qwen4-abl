import json
import unittest
from quality_lab import build, score, score_response, sha

class QualityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.prompt, cls.m=build(137,3500)
    def test_reproducibility(self):
        self.assertEqual((self.prompt,self.m),build(137,3500))
        self.assertNotEqual(self.m['prompt_sha256'],build(281,3500)[1]['prompt_sha256'])
        self.assertEqual(sha(self.prompt),self.m['prompt_sha256'])
    def test_expected(self):
        self.assertEqual(len(self.m['expected']),10)
        self.assertTrue(score(self.m,json.dumps(self.m['expected']))['passed'])
    def test_wrong_and_missing(self):
        x=dict(self.m['expected']); x.pop('missing'); x['retrieve_1']='fake'
        self.assertEqual(score(self.m,json.dumps(x))['correct'],8)
    def test_bad_json(self):
        for x in ('{}{}','{"a":1,"a":2}','```json\n{}\n```','{"x":NaN}','[]'):
            self.assertFalse(score(self.m,x)['valid_json'])
    def test_fenced_json_is_diagnostic_not_pass(self):
        text='```json\n'+json.dumps(self.m['expected'])+'\n```'
        r=score(self.m,text); self.assertFalse(r['passed']); self.assertEqual(r['correct'],0)
        self.assertEqual(r['diagnostic']['semantic_correct'],10); self.assertTrue(r['diagnostic']['semantic_exact'])
        self.assertIsNone(score(self.m,'preface\n'+text)['diagnostic']['semantic_exact'])
    def test_extra_and_types(self):
        x=dict(self.m['expected']); x['quota_sum']=str(x['quota_sum']); x['extra']=1
        r=score(self.m,json.dumps(x)); self.assertFalse(r['passed']); self.assertEqual(r['correct'],9)
    def test_depths(self):
        depths=[self.m['anchor_char_fractions'][f'retrieve_{i}'][0] for i in range(1,6)]
        self.assertTrue(depths[0]<.05 and depths[-1]>.93)
        self.assertTrue(.45<depths[2]<.55)
    def test_api(self):
        r={'choices':[{'message':{'content':json.dumps(self.m['expected'])},'finish_reason':'stop'}],'usage':{'prompt_tokens':109000}}
        self.assertTrue(score_response(self.m,r)['quality_gate_passed'])
        r['usage']['prompt_tokens']=500; self.assertFalse(score_response(self.m,r)['quality_gate_passed'])
        r['usage']['prompt_tokens']=109000; r['choices'][0]['finish_reason']='length'; self.assertFalse(score_response(self.m,r)['quality_gate_passed'])

if __name__=='__main__': unittest.main()
