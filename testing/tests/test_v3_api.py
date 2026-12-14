import json, unittest
from v3_api import *

class ApiTest(unittest.TestCase):
    def stream(self):
        s=SSE()
        for x,t in [({'id':'r','choices':[{'index':0,'delta':{'role':'assistant'}}]},.1),({'id':'r','choices':[{'index':0,'delta':{'content':'ok'}}]},.2),({'id':'r','choices':[{'index':0,'delta':{},'finish_reason':'stop'}]},.3),({'id':'r','choices':[],'usage':{'prompt_tokens':10,'completion_tokens':1,'total_tokens':11,'prompt_tokens_details':{'cached_tokens':0}},'timings':{'cache_n':0,'prompt_n':10,'predicted_n':1,'prompt_ms':50,'predicted_ms':25,'prompt_per_second':200,'predicted_per_second':40}},.4)]: s.feed(json.dumps(x),t)
        s.feed('[DONE]',.5); return s.result(.5)
    def test_text_sse(self):
        r=self.stream(); self.assertEqual(r['choices'][0]['message']['content'],'ok'); self.assertEqual(r['client']['ttft_seconds'],.2); self.assertTrue(counters(r,10,8,cold=True)['valid'])
    def test_counter_fail_closed(self):
        r=self.stream(); r['timings']['cache_n']=3; self.assertFalse(counters(r,10,8,cold=True)['valid'])
        r=self.stream(); r['usage']['prompt_tokens']=11; self.assertFalse(counters(r,10,8)['valid'])
        r=self.stream(); r['timings'].pop('prompt_n'); self.assertFalse(counters(r,10,8)['valid'])
    def test_counters_reject_coercion_and_invalid_client_clock(self):
        for section,key,bad in (('usage','prompt_tokens_details',[]), ('usage','total_tokens',11.0),
                                ('client','ttft_seconds',-0.1), ('client','first_content_seconds',0.1)):
            with self.subTest(section=section,key=key):
                result=self.stream(); result[section][key]=bad
                self.assertFalse(counters(result,10,8,cold=True)['valid'])
        result=self.stream(); result['usage']['prompt_tokens_details']['cached_tokens']=False
        self.assertFalse(counters(result,10,8,cold=True)['valid'])
    def test_sse_rejects_bad_roles_tool_objects_and_clock(self):
        for delta,elapsed in (({'role':'user'},1), ({'content':'ok'},-0.1),
                              ({'tool_calls':[{'index':0,'function':'bad'}]},1),
                              ({'tool_calls':[{'index':0,'id':42}]},1)):
            with self.subTest(delta=delta,elapsed=elapsed), self.assertRaises(ProtocolError):
                SSE().feed(json.dumps({'choices':[{'delta':delta}]}),elapsed)
    def test_sse_rejects_duplicate_tool_identifiers(self):
        s=SSE()
        calls=[{'index':i,'id':'same','function':{'name':'one','arguments':'{}'}} for i in range(2)]
        s.feed(json.dumps({'choices':[{'delta':{'tool_calls':calls},'finish_reason':'tool_calls'}],
                           'usage':{},'timings':{}}),1)
        s.feed('[DONE]',2)
        with self.assertRaisesRegex(ProtocolError,'duplicate'):
            s.result(2)
    def test_missing_done(self):
        s=SSE(); s.feed(json.dumps({'choices':[{'finish_reason':'stop'}]}),1)
        with self.assertRaises(ProtocolError):s.result(2)
    def test_tool_fragments(self):
        s=SSE()
        for d in ({'tool_calls':[{'index':0,'id':'call-1','type':'function','function':{'name':'read_file','arguments':'{"pa'}}]},{'tool_calls':[{'index':0,'function':{'arguments':'th":"x"}'}}]}):s.feed(json.dumps({'choices':[{'delta':d}]}),1)
        s.feed(json.dumps({'choices':[{'delta':{},'finish_reason':'tool_calls'}],'usage':{},'timings':{}}),2); s.feed('[DONE]',2)
        r=s.result(2); c=r['choices'][0]['message']['tool_calls'][0]; self.assertEqual(c['function']['name'],'read_file'); self.assertEqual(json.loads(c['function']['arguments']),{'path':'x'})
    def test_bad_tool_index(self):
        s=SSE()
        with self.assertRaises(ProtocolError): s.feed(json.dumps({'choices':[{'delta':{'tool_calls':[{'index':-1}]}}]}),1)
    def test_no_timings(self):
        s=SSE(); s.feed(json.dumps({'choices':[{'delta':{'content':'ok'},'finish_reason':'stop'}],'usage':{}}),1); s.feed('[DONE]',1)
        with self.assertRaises(ProtocolError):s.result(1)
    def test_sse_model_fingerprint_guard(self):
        s=SSE(expected_model=ALIAS)
        for bad in ({'id':'r','model':'other','system_fingerprint':'f'},{'id':'r','model':ALIAS}):
            with self.assertRaises(ProtocolError): s.feed(json.dumps(bad),.1)
        s.feed(json.dumps({'id':'r','model':ALIAS,'system_fingerprint':'f'}),.2)
        with self.assertRaises(ProtocolError): s.feed(json.dumps({'id':'r','model':ALIAS,'system_fingerprint':'g'}),.3)
    def test_terminal_rejects_late_choice_even_with_duplicate_finish(self):
        for late in ({'delta':{'content':'late'}}, {'finish_reason':'stop'}, {'delta':{'tool_calls':[{}]}}):
            s=SSE()
            s.feed(json.dumps({'choices':[{'finish_reason':'stop'}]}),.1)
            with self.assertRaisesRegex(ProtocolError,'after terminal'):
                s.feed(json.dumps({'choices':[late]}),.2)

    def test_terminal_metadata_can_repeat_exactly_but_cannot_change(self):
        for field in ('usage','timings'):
            s=SSE()
            s.feed(json.dumps({'choices':[{'finish_reason':'stop'}], field:{'n':1}}),.1)
            s.feed(json.dumps({'choices':[],field:{'n':1}}),.2)
            with self.assertRaisesRegex(ProtocolError,'conflicting SSE'):
                s.feed(json.dumps({'choices':[],field:{'n':True}}),.3)

    def test_prefix(self): self.assertEqual(common_prefix([1,2,3,4],[1,2,5]),2)
