import json, unittest
from v3_fixture import *
from v3_workloads import warm_builder,quality_builder,calibrate
from v3_core import digest,text_sha


def call(i,name,args): return {'id':str(i),'type':'function','function':{'name':name,'arguments':json.dumps(args)}}

class FixtureTest(unittest.TestCase):
    def test_bug_and_fixed(self):
        self.assertLess(check(BUG,PUBLIC)['passed'],len(PUBLIC)); self.assertEqual(check(POLICY,HIDDEN)['passed'],1000)
    def test_no_execution(self):
        for e in ('__import__("os")','ready.__class__','[x for x in []]','(lambda: 1)()','open("secret")','ready\nprint(1)','2 ** 100000'):
            with self.subTest(e=e),self.assertRaises((ValueError,SyntaxError)):parse_expr(e)
    def test_roundtrip(self):
        f=Fixture(); self.assertTrue(f.invoke(call(1,'read_file',{'path':'src/policy.py'}))['ok']); f.invoke(call(2,'read_file',{'path':'docs/contract.md'}))
        self.assertTrue(f.invoke(call(3,'replace_return',{'path':'src/policy.py','old_expression':BUG,'new_expression':POLICY}))['ok']); self.assertFalse(f.finish('{"status":"fixed"}')['passed'])
        f.invoke(call(4,'run_tests',{})); self.assertTrue(f.finish('{"status":"fixed"}')['passed'])
    def test_paths_and_duplicate(self):
        f=Fixture(); self.assertFalse(f.invoke(call(1,'read_file',{'path':'../../secret'}))['ok']); self.assertFalse(f.invoke(call(1,'read_file',{'path':'src/policy.py'}))['ok'])
    def test_wrong_semantics(self): self.assertLess(check('True',HIDDEN)['passed'],1000)
    def test_warm_fresh_questions(self):
        msg,m,_=warm_builder(137)(300); suffix=msg[0]['content'].split('END REGISTRY')[1]; self.assertEqual(set(m['first_keys']),{'retrieve_2','retrieve_3','retrieve_4'}); self.assertNotIn('latest_revision:',suffix); self.assertNotIn('retrieve_1:',suffix)
    def test_calibration(self):
        def tok(messages,tools):
            t=messages[0]['content']; count=len(t)//4; return {'count':count,'template_sha256':text_sha(t),'token_ids_sha256':digest([count]),'tokens':[1]*count}
        x=calibrate(quality_builder(137),tok,110000); self.assertLessEqual(abs(x['expected_prompt_tokens']-110000),128)
    def test_calibration_refuses(self):
        from v3_api import ProtocolError
        with self.assertRaises(ProtocolError): calibrate(quality_builder(137),lambda m,t:{'count':1},110000,max_attempts=2)
