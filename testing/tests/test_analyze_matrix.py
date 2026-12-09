import unittest
from analyze_matrix import screen, PROMPT, PROMPT_HASH, BASE_PP, BASE_TG

class MatrixTest(unittest.TestCase):
    def row(self, name, pp, tg, **kwargs):
        r=dict(CaseId=name,TestType='performance',Status='PASS',ContextSize=131072,PromptTokens=PROMPT,PromptSHA256=PROMPT_HASH,CompletionTokens=192,PrefillTokensPerSec=pp,DecodeTokensPerSec=tg,MemorySafe=True,MTP=False)
        r.update(kwargs); return r
    def test_pareto(self):
        r=screen([self.row('base',BASE_PP,BASE_TG),self.row('q4',122.187,12.093),self.row('slow',100,10),self.row('invalid',999,999,ContextSize=65536)])
        self.assertEqual(set(r['pareto_speed_candidates']),{'base','q4'})
        self.assertIn('context',r['rows'][-1]['screen_reasons'])
        self.assertGreater(r['rows'][1]['times']['cold_192']['time_saved_percent'],0)
        self.assertLess(r['rows'][1]['times']['cold_4096']['time_saved_percent'],0)
    def test_incomplete(self):
        r=screen([self.row('short',120,17,CompletionTokens=100),self.row('unsafe',200,20,MemorySafe=False)])
        self.assertEqual(r['pareto_speed_candidates'],[])
        self.assertIn('completion length',r['rows'][0]['screen_reasons'])
if __name__=='__main__': unittest.main()
