import contextlib, io, json, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from v3_core import Profile, CONTEXT, validate_plan, read_json
from v3_final import final_plan, final_screen_report, confirm_plan, final_decision, warm_ok, TARGET, run_final, bundle_final
from v3_host import Host, Unsupported, command
from v3_workloads import mtp_log_counts
from v3_audit import _memory, audit_final, replay_case


def history():
    p=Profile(); q=p.change(k='q4_0',v='q4_0',ubatch=256)
    items=[('baseline-q8q8-128k-existing',p),('q4q4-128k-b512-u256-t6',q),('q4q8-128k-b512-u128-t6',p.change(k='q4_0')),('q4q4-128k-mtp3',q.change(ubatch=128,mtp=3))]
    return {'historical_state':'finished','context':CONTEXT,'source':'matrix.zip','source_sha256':'test-only',
            'rows':[{'id':i,'profile':p.as_dict(),'reasons':[],'evidence':{'status':'verified_cold_response'}} for i,p in items]}


def result(c,seconds=100):
    warm=c['workload']=='final-warm'; probe=c['workload']=='probe'; n=5 if warm else 1
    steps=[{'valid':True,'request_sha256':'req','template_sha256':'tmpl','token_ids_sha256':'tokens','prompt_tokens':TARGET if warm else (30 if probe else 110000),
            'cache_tokens':0,'output_tokens':20,'ttft_seconds':1.,'prefill_tps':120.,'decode_tps':17.,'finish_reason':'stop'} for _ in range(n)]
    if warm:
        for s in steps[1:]: s.update(cache_tokens=122990,common_prefix_tokens=123000)
        steps[-1].update(output_tokens=1536,finish_reason='length')
        q=[{'passed':True,'correct':i,'total':i} for i in (3,2,2,3)]
    else: q={'passed':True,'hidden':{'total':1000,'passed':1000},'public':{'total':5,'passed':5},'tested_final_revision':True}
    payload={'passed':True,'quality':q,'steps':steps,'wall_seconds':seconds,'corpus_sha256':c['workload']+str(c['seed']),
             'cold_seconds':seconds*.8,'warm_seconds':seconds*.2,'cache_reuse_90pct':True,
             'long_decode':{'comparable':True,'output_tokens':1536,'decode_tps':17.,'seconds':10.},'mtp_evidence':{'verified':True}}
    return {'case':c,'status':'PASS','memory':{'memory_safe':True,'min_ram_gib':6,'min_vram_mib':800},'log_evidence':{'no_reported_hard_error':True},'workload_result':payload}


class FinalTests(unittest.TestCase):
    def test_replay_rejects_contradictory_case_evidence(self):
        from v3_audit import _check_case_evidence
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp); log=path/'server.stderr.log'; log.write_text('ok')
            row=result({'id':'probe','workload':'probe','seed':1,'profile':{'mtp':0}})
            w=row['workload_result']; q=w['quality']
            def check(): _check_case_evidence(path,row,q)
            check()
            self.assertRaisesRegex(ValueError,'tool verdict',_check_case_evidence,path,row,{'passed':False})
            row['status']='QUALITY_FAIL'
            self.assertRaisesRegex(ValueError,'workload verdict',check)
            row['case']['profile']['mtp']=1
            w.update(passed=False,mtp_evidence={'before':{'draft':0,'accepted':0},'after':{'draft':2,'accepted':0},
                     'draft_tokens':2,'accepted_tokens':0,'verified':False,'acceptance_rate':0.0})
            check()
            w['mtp_evidence']['verified']=True
            self.assertRaisesRegex(ValueError,'MTP counters',check)
            log.write_text('failed to allocate')
            self.assertRaisesRegex(ValueError,'server hard error',check)

    def test_replay_reconstructs_warm_timing(self):
        from v3_audit import _check_case_evidence
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp); (path/'server.stderr.log').write_text('ok')
            row=result({'id':'warm','workload':'final-warm','seed':1,'profile':{'mtp':0}})
            w=row['workload_result']; w['long_decode'].update(ttft_seconds=1.,seconds=5.)
            for i,s in enumerate(w['steps']): s['wall_seconds']=5. if i else 80.
            _check_case_evidence(path,row,w['quality'])
            w['steps'][-1].update(output_tokens=9,finish_reason='stop')
            w['long_decode'].update(output_tokens=9,comparable=False)
            _check_case_evidence(path,row,w['quality'])
            w['long_decode']['seconds']=0.1
            self.assertRaisesRegex(ValueError,'warm timing',_check_case_evidence,path,row,w['quality'])

    def test_replay_treats_startup_skip_as_not_replayed(self):
        for status in ("SKIPPED_UNSUPPORTED", "SKIPPED_UNSAFE_MEMORY"):
            row = replay_case(Path("not-needed"), {"case":{"id":"fixture"}, "status":status,
                                                  "workload_result":None, "reason_code":"fixture"})
            self.assertEqual(row["status"], status)
            self.assertFalse(row["replayed"])
            self.assertEqual(row["request_count"], 0)
            self.assertIsNone(row["quality"])

    def fixtures(self):
        p=final_plan(history()); results=[result(c,70 if c['id'].startswith('champion-') else 100) for c in p['cases']]
        return p,results
    def test_screen_decision_is_independent_of_json_object_order(self):
        plan, rows = self.fixtures()
        reloaded = validate_plan(json.loads(json.dumps(plan, sort_keys=True)))
        expected = final_screen_report(plan, rows)
        self.assertEqual(expected["next_candidate"]["role"], "champion")
        self.assertEqual(final_screen_report(reloaded, rows), expected)

    def test_full_offline_audit_keeps_startup_skips_without_inventing_turns(self):
        plan, rows = self.fixtures()
        reasons = ("SKIPPED_UNSUPPORTED", "SKIPPED_UNSAFE_MEMORY")
        for i, row in enumerate(rows):
            row.update(status=reasons[i % len(reasons)], workload_result=None, reason_code="fixture")
        original = final_decision(final_screen_report(plan, rows))
        with patch("v3_audit.read_json", side_effect=[original, plan, {"status":"FINISHED","phase":"done",
                 "plan_sha256":plan["plan_sha256"],"decision":original["status"]},
                 {"status":"FINISHED","completed":[{"id":r["case"]["id"],"status":r["status"]} for r in rows]}]), \
             patch("v3_audit.read_run", return_value=(plan, {}, {}, rows)), \
             patch("v3_audit.file_sha", return_value="fixture"):
            result = audit_final(Path("unused"))
        self.assertEqual(result["requests_replayed"], 0)
        self.assertEqual(result["smoke_requests_replayed"], 0)
        self.assertEqual({row["status"] for row in result["cases"]}, set(reasons))
        self.assertTrue(all(not row["replayed"] for row in result["cases"]))
        for row in result["decision"]["screen"]["rows"]:
            self.assertNotIn("quality_turns", row["warm_details"])

    def test_final_replay_rejects_forged_decision_or_unfinished_stage(self):
        plan, rows = self.fixtures()
        for row in rows:
            row.update(status="SKIPPED_UNSUPPORTED", workload_result=None)
        original = final_decision(final_screen_report(plan, rows))
        for edits, status, message in (
            ({"production_approved":True}, "FINISHED", "production_approved"),
            ({"gate_passed":0}, "FINISHED", "gate_passed"),
            ({"comparison_status":"MATCHED_GATES_PASSED"}, "FINISHED", "comparison_status"),
            ({}, "STOPPED", "screen did not finish"),
        ):
            with self.subTest(edits=edits,status=status), patch("v3_audit.read_json", side_effect=[
                original | edits, plan,
                {"status":"FINISHED","phase":"done","plan_sha256":plan["plan_sha256"],"decision":original["status"]},
                {"status":status,"completed":[{"id":r["case"]["id"],"status":r["status"]} for r in rows]},
            ]), patch("v3_audit.read_run", return_value=(plan, {}, {}, rows)):
                with self.assertRaisesRegex(ValueError,message):
                    audit_final(Path("unused"))

    def test_exact_candidates_no_old_cold(self):
        p=final_plan(history(),3); validate_plan(p); self.assertEqual(len(p['cases']),10)
        self.assertEqual(set(c['workload'] for c in p['cases']),{'probe','final-warm'})
        self.assertEqual(p['evidence']['profiles']['q8-u256']['ubatch'],256)
        self.assertEqual(p['evidence']['profiles']['mtp']['mtp'],3)
        self.assertTrue(p['evidence']['allow_mtp3']); self.assertFalse(final_plan(history())['evidence']['allow_mtp3'])
    def test_requires_verified_v2(self):
        h=history(); h['rows'][1]['evidence']['status']='missing_raw_response'
        with self.assertRaises(ValueError): final_plan(h)
        h=history(); h['historical_state']='partial_not_final'
        with self.assertRaises(ValueError): final_plan(h)
    def test_select_then_confirm(self):
        p,rs=self.fixtures(); sr=final_screen_report(p,rs); self.assertEqual(sr['next_candidate']['role'],'champion')
        cp=confirm_plan(p,sr); self.assertEqual(len(cp['cases']),2)
        rr=[result(c,100 if i==0 else 75) for i,c in enumerate(cp['cases'])]
        out=final_decision(sr,rr,provenance_equal=True)
        self.assertTrue(out['gate_passed']); self.assertFalse(out['production_approved'])
        self.assertEqual(out['recommended_profile']['k'],'q4_0')
        self.assertFalse(final_decision(sr,rr,provenance_equal=False)['gate_passed'])
        rr[1]['workload_result']['quality']['hidden']['passed']=999
        self.assertFalse(final_decision(sr,rr,provenance_equal=True)['gate_passed'])
    def test_reference_control_failure_is_inconclusive(self):
        p,rs=self.fixtures(); sr=final_screen_report(p,rs); cp=confirm_plan(p,sr)
        rr=[result(c,100 if i==0 else 75) for i,c in enumerate(cp['cases'])]
        rr[0]['status']='QUALITY_FAIL'; rr[0]['workload_result']['quality']['passed']=False
        out=final_decision(sr,rr,provenance_equal=True)
        self.assertEqual(out['status'],'KEEP_REFERENCE'); self.assertEqual(out['comparison_status'],'REFERENCE_CONTROL_FAILED')
        self.assertFalse(out['candidate_rejected']); self.assertFalse(out['gate_passed'])
        self.assertFalse(out['observed_confirmation_not_necessarily_comparable']['comparable_for_acceptance'])
    def test_no_candidate_on_cache_or_wrong_corpus(self):
        p,rs=self.fixtures(); w=next(r for r in rs if r['case']['id']=='champion-near-warm')
        w['workload_result']['steps'][4]['cache_tokens']=100; self.assertFalse(warm_ok(w)); self.assertIsNone(final_screen_report(p,rs)['next_candidate'])
        p,rs=self.fixtures(); w=next(r for r in rs if r['case']['id']=='champion-near-warm'); w['workload_result']['corpus_sha256']='other'
        self.assertIsNone(final_screen_report(p,rs)['next_candidate'])
    def test_no_acceptance_when_incomplete_or_reference_fails(self):
        p,rs=self.fixtures(); self.assertIsNone(final_screen_report(p,rs[:-1])['next_candidate'])
        rs[0]['status']='QUALITY_FAIL'; sr=final_screen_report(p,rs); self.assertFalse(sr['reference_valid'])
        self.assertEqual(final_decision(sr)['status'],'NO_RECOMMENDATION')
    def test_mtp3_only_explicit_same_backend(self):
        h=Host('server','one','two','vendor','root'); p=Profile(mtp=3); helptext=' '.join(['--model','--alias','--host','--port','--no-webui','--jinja','--no-context-shift','--fit-ctx','--api-key-file','--verbose','--metrics',*p.flags()])
        with self.assertRaises(Unsupported): command(h,p,helptext,'key')
        self.assertIn('draft-mtp',command(h,p,helptext,'key',allow_mtp3=True))
        with self.assertRaises(Unsupported): command(h,Profile(mtp=2),helptext,'key',allow_mtp3=True)
    def test_mtp_log_actual_format(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'server.log'; p.write_text('16.29.975.898 I slot print_timing: id  0 | task 0 | draft acceptance = 0.53670 (  117 accepted /   218 generated), mean len =  2.60\nother statistics #acc tokens = 117\n')
            self.assertEqual(mtp_log_counts(p),{'draft':218,'accepted':117})
    def test_memory_audit_reads_legacy_and_pressure_telemetry(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)
            base={'phase':'inference','time':'2026-12-11T00:00:00+00:00','free_ram_gib':3.43,
                  'gpu':{'memory.free':156}}
            (folder/'telemetry.jsonl').write_text(json.dumps(base)+'\n')
            old={'memory':{'samples':1,'active_samples':1,'min_ram_gib':3.43,'min_vram_mib':156,'memory_safe':False}}
            self.assertEqual(_memory(folder,old)['active_samples'],1)
            current=base|{'memory_state':'PRESSURE','memory_safe':True}
            (folder/'telemetry.jsonl').write_text(json.dumps(current)+'\n')
            new={'memory':{'samples':1,'active_samples':1,'min_ram_gib':3.43,'min_vram_mib':156,'memory_safe':True}}
            self.assertEqual(_memory(folder,new)['active_samples'],1)
            self.assertEqual(_memory(folder,new)['thermal_guard_replay'],'NOT_VERIFIED')
    def test_memory_audit_replays_paired_samples_and_streaks(self):
        from v3_report import good
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)
            row={'phase':'inference','time':'2026-12-11T00:00:00+00:00','free_ram_gib':4,
                 'gpu':{'memory.free':27,'memory.total':1024},'memory_state':'PRESSURE','memory_safe':True}
            gap={k:v for k,v in row.items() if k!='gpu'}
            ok=row|{'gpu':{'memory.free':500},'memory_state':'NORMAL'}
            m={'samples':3,'active_samples':3,'inference_samples':3,'inference_memory_samples':2,
               'inference_telemetry_complete':True,'memory_safe':True,'min_ram_gib':4,'min_vram_mib':27,
               'guard_config':Host('server','one','two','vendor',d).memory_guard_config()}
            def check(rows,**overrides):
                (folder/'telemetry.jsonl').write_text(''.join(json.dumps(x)+'\n' for x in rows))
                return _memory(folder,{'memory':m|overrides})
            valid=[row,gap,ok]
            self.assertEqual(check(valid)['samples'],3)
            self.assertTrue(good(result({'workload':'probe','seed':42})|{'memory':m}))
            for last in (row,ok|{'free_ram_gib':True},ok|{'memory_state':'unknown'},ok|{'gpu':{'memory.free':500,'memory.total':400}}):
                with self.assertRaises(ValueError): check([row,gap,last])
            for bad in ({'stop_code':'THERMAL_LIMIT'},{'min_ram_gib':-1},{'inference_samples':True},
                        {'inference_telemetry_complete':False},{'inference_memory_samples':4}):
                with self.assertRaises(ValueError): check(valid,**bad)
                self.assertFalse(good(result({'workload':'probe','seed':42})|{'memory':m|bad}))
            with self.assertRaises(ValueError): check(valid,inference_memory_samples=1)
    def test_full_orchestration_and_bundle(self):
        p,rs=self.fixtures(); sr=final_screen_report(p,rs); cp=confirm_plan(p,sr); rr=[result(c,100 if i==0 else 75) for i,c in enumerate(cp['cases'])]
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'final'; host=Host('server','one','two','vendor',d)
            def fake_run(pl,h,path,**kw):
                path.mkdir(); return {'status':'FINISHED'}
            def fake_read(path): return (p if path.name=='screen' else cp,{}, {'provenance_sha256':'same'}, rs if path.name=='screen' else rr)
            with patch('v3_final.run_plan',side_effect=fake_run),patch('v3_final.read_run',side_effect=fake_read),contextlib.redirect_stdout(io.StringIO()):
                out=run_final(p,host,root,allow_non_windows=True)
            self.assertTrue(out['gate_passed']); self.assertEqual(read_json(root/'final-state.json')['status'],'FINISHED')
            self.assertTrue(bundle_final(root,Path(d)/'bundle.zip').is_file())
