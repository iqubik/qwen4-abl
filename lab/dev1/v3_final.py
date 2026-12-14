"""Bounded final acceptance on the real v2 evidence; no production writes.
Phase 1: near-capacity warm conversation + short complete tool loop per profile.
Phase 2: one matched long-context tool pair for the winner and original reference.
"""
from __future__ import annotations
import os
from pathlib import Path
from v3_core import *
from v3_planner import import_v2
from v3_report import good
from v3_runner import run_plan, read_run, printlog
from v3_host import HostLock

TARGET=123000
TOOL_TARGET=110000
SEED=281
HOLDOUT=593


def final_plan(imported, mtp_depth=1):
    if mtp_depth not in (1,3): raise ValueError('final MTP depth must be 1 or explicitly selected 3')
    if imported.get('historical_state')!='finished' or imported.get('context')!=CONTEXT: raise ValueError('final stage requires completed, non-fatal fixed-128K v2 matrix')
    rows={r['id']:r for r in imported['rows']}
    base=Profile(); champion=base.change(k='q4_0',v='q4_0',ubatch=256)
    historical=[('baseline-q8q8-128k-existing',base),('q4q4-128k-b512-u256-t6',champion),
                ('q4q8-128k-b512-u128-t6',base.change(k='q4_0')),('q4q4-128k-mtp3',champion.change(ubatch=128,mtp=3))]
    for cid,profile in historical:
        row=rows.get(cid)
        if not row or row.get('reasons') or row.get('profile')!=profile.as_dict(): raise ValueError('missing comparable v2 evidence: '+cid)
        if cid!='baseline-q8q8-128k-existing' and row.get('evidence',{}).get('status')!='verified_cold_response': raise ValueError('raw v2 response not verified: '+cid)
    # The original U128 control is necessary on the new workload. Q8/U256 is
    # the missing cross-check: do not attribute an ubatch effect to KV precision.
    profiles={'reference':base,'q8-u256':base.change(ubatch=256),'champion':champion,
              'mixed':champion.change(v='q8_0'),'mtp':champion.change(mtp=mtp_depth)}
    cases=[]
    for role,prof in profiles.items():
        cases += [case(prof,'probe',role+'-tools-smoke',seed=SEED,reason='complete short code repair/tool roundtrip; API preflight'),
                  case(prof,'final-warm',role+'-near-warm',seed=SEED,target=TARGET,reason='identical calibrated near-capacity registry, 4 exact retrieval/reasoning turns + 1536-token cached decode')]
    return plan('final',cases,{'profiles':{k:v.as_dict() for k,v in profiles.items()},'allow_mtp3':mtp_depth==3,
                'historical_source':imported['source'],'historical_source_sha256':imported.get('source_sha256'),
                'historical_source_content_sha256':imported.get('source_content_sha256'),
                'historical_source_hash_kind':imported.get('source_hash_kind'),
                'historical_rows':[rows[k] for k,_ in historical],
                'note':'No v2 synthetic performance request is repeated. Fresh Q8 control is on a different corpus and workload.'})


def first_request_equal(a,b):
    x,y=a['steps'][0],b['steps'][0]
    return all(x.get(k) is not None and x[k]==y.get(k) for k in ('request_sha256','template_sha256','token_ids_sha256','prompt_tokens'))


def first_equal(a,b):
    return bool(a.get('corpus_sha256')) and a['corpus_sha256']==b.get('corpus_sha256') and first_request_equal(a,b)


def tools_ok(r):
    if not r or not good(r): return False
    p=r['workload_result']; q=p.get('quality') or {}; h=q.get('hidden') or {}; public=q.get('public') or {}
    return (q.get('passed') is True and h.get('total')==1000 and h.get('passed')==1000 and
            public.get('total')==5 and public.get('passed')==5 and q.get('tested_final_revision') is True and
            (not r['case']['profile']['mtp'] or p.get('mtp_evidence',{}).get('verified') is True))


def warm_ok(r):
    if not r or not good(r): return False
    p=r['workload_result']; q=p.get('quality'); steps=p['steps']; d=p.get('long_decode') or {}
    if not isinstance(q,list) or len(q)!=4 or len(steps)!=5: return False
    if not all(x.get('passed') is True and x.get('correct')==x.get('total') and x.get('total',0)>0 for x in q): return False
    if sum(x['total'] for x in q)!=10: return False
    return (abs(steps[0].get('prompt_tokens',0)-TARGET)<=128 and steps[0].get('cache_tokens')==0 and
            p.get('cache_reuse_90pct') is True and all(s.get('common_prefix_tokens',0)>100000 and s.get('cache_tokens',-1)>=.90*s['common_prefix_tokens'] for s in steps[1:]) and
            d.get('comparable') is True and d.get('output_tokens')==1536 and steps[-1].get('output_tokens')==1536 and steps[-1].get('finish_reason')=='length' and
            (not r['case']['profile']['mtp'] or p.get('mtp_evidence',{}).get('verified') is True))


def margins(results):
    ram=[r['memory'].get('min_ram_gib') for r in results]; vr=[r['memory'].get('min_vram_mib') for r in results]
    if not all(number(x) for x in ram+vr): return None
    return {'ram_gib':min(ram),'vram_mib':min(vr)}


def benefit(a,b):
    """Positive percentage means elapsed time saved, not throughput increase."""
    saving=100*(a['seconds']-b['seconds'])/a['seconds']
    ram=b['margin']['ram_gib']-a['margin']['ram_gib']; vr=b['margin']['vram_mib']-a['margin']['vram_mib']
    mem=(ram>=1 and vr>=-128) or (vr>=512 and ram>=-.25)
    return {'saving_pct':saving,'ram_gain_gib':ram,'vram_gain_mib':vr,
            'performance_gate':saving>=10,'memory_gate':saving>=-5 and mem}


def _results_by_id(p,results):
    expected={c['id']:c for c in p['cases']}; out={}
    for r in results:
        c=r.get('case') or {}; cid=c.get('id')
        if cid not in expected or c!=expected[cid] or cid in out: raise ValueError('unexpected, duplicate or mismatched case result: '+str(cid))
        out[cid]=r
    return out


def quality_details(r):
    if not r: return None
    w=r.get('workload_result') or {}; q=w.get('quality'); steps=w.get('steps') or []
    item={'case_id':r['case']['id'],'status':r.get('status'),'error':r.get('error'),'seconds':w.get('wall_seconds'),
          'memory':r.get('memory'),'step_count':len(steps)}
    if isinstance(q,dict):
        pub=q.get('public') or {}; hidden=q.get('hidden') or {}
        # Old archives did not expose repair_passed separately. Reconstruct only
        # the same finite fixture criteria from their preserved evidence.
        repair=(q.get('revision',0)>0 and q.get('tested_final_revision') is True and
                {'src/policy.py','docs/contract.md'}<=set(q.get('read_paths') or []) and
                pub.get('total')==5 and pub.get('passed')==5 and hidden.get('total')==1000 and hidden.get('passed')==1000)
        item.update(repair_passed=q.get('repair_passed',repair),final_json=q.get('final_json'),
                    final_answer_format=q.get('final_answer_format'),final_answer_semantic_exact=q.get('final_answer_semantic_exact'),
                    public=pub,hidden=hidden,invalid_calls=q.get('invalid_calls'),
                    finish_reason=steps[-1].get('finish_reason') if steps else None)
    elif isinstance(q,list):
        item['quality_turns']=[{'strict_passed':x.get('passed'),'strict_correct':x.get('correct'),'total':x.get('total'),
                                'diagnostic':x.get('diagnostic'),'finish_reason':x.get('finish_reason')} for x in q]
    return item


def final_screen_report(p,results):
    byid=_results_by_id(p,results); rows=[]; base_warm=None; base_probe=None
    profiles=p['evidence']['profiles']
    # Контроль проверяем первым: порядок ключей меняется при сохранении JSON.
    for role in ('reference', *sorted(set(profiles)-{'reference'})):
        profile=profiles[role]
        w=byid.get(role+'-near-warm'); t=byid.get(role+'-tools-smoke'); reasons=[]
        if any(r and r['case']['profile']!=profile for r in (w,t)):
            raise ValueError(f'final screen profile does not match planned cases: {role}')
        if not warm_ok(w): reasons.append('near-capacity exact quality/cache/1536 decode/evidence gate')
        if not tools_ok(t): reasons.append('short complete tool/code repair gate')
        if not reasons:
            wp=w['workload_result']; tp=t['workload_result']; margin=margins([w,t]); steps=wp['steps']
            if role=='reference':
                base_warm=wp; base_probe=tp
            else:
                if base_warm is None or not first_equal(base_warm,wp):
                    reasons.append('reference corpus/template mismatch or invalid control')
                if base_probe is None or not first_request_equal(base_probe,tp):
                    reasons.append('short tool probe first request differs from the reference')
            if margin is None: reasons.append('sampled memory margins absent')
            if not reasons:
                rows.append({'role':role,'profile':profile,'eligible':True,'reasons':[],
                             'seconds':wp['wall_seconds']+tp['wall_seconds'],'cold_seconds':wp['cold_seconds'],'warm_seconds':wp['warm_seconds'],
                             'tool_seconds':tp['wall_seconds'],'decode_tps':wp['long_decode']['decode_tps'],'long_decode_seconds':wp['long_decode']['seconds'],
                             'prefill_tps':steps[0]['prefill_tps'],'prompt_tokens':steps[0]['prompt_tokens'],'cold_ttft_seconds':steps[0]['ttft_seconds'],
                             'min_cache_prefix_fraction':min(min(1.,s['cache_tokens']/s['common_prefix_tokens']) for s in steps[1:]),
                             'cache_metric_note':'Coverage of shared previous INPUT token prefix (lower bound), capped at 100%; server can also cache generated tokens.','margin':margin,
                             'mtp_evidence':wp.get('mtp_evidence')}); continue
        rows.append({'role':role,'profile':profile,'eligible':False,'reasons':reasons,'warm_status':w['status'] if w else 'MISSING','tool_status':t['status'] if t else 'MISSING','warm_details':quality_details(w),'tool_details':quality_details(t)})
    ref=next(r for r in rows if r['role']=='reference'); candidates=[]
    if ref['eligible'] and len(byid)==len(p['cases']):
        for r in rows:
            if r['role']!='reference' and r['eligible']:
                r['vs_reference']=benefit(ref,r)
                if r['vs_reference']['performance_gate'] or r['vs_reference']['memory_gate']: candidates.append(r)
    candidates.sort(key=lambda r:(r['seconds'],r['role']))
    return {'stage':'final','rows':rows,'reference_valid':ref['eligible'],'complete':len(byid)==len(p['cases']),
            'next_candidate':candidates[0] if candidates else None,'production_approved':False,
            'note':'Measured scenario: one cold registry, four warm turns including fixed-length decode, short tool loop. One quality corpus; not production approval.'}


def confirm_plan(screen,stage_report):
    selected=stage_report.get('next_candidate')
    if not stage_report.get('complete') or not stage_report.get('reference_valid') or not selected: raise ValueError('no eligible final candidate')
    base=Profile(**screen['evidence']['profiles']['reference']); candidate=Profile(**selected['profile'])
    return plan('final-confirm',[case(base,'tools','reference-long-tools',seed=HOLDOUT,target=TOOL_TARGET,reason='matched long-context full coding/tool cycle'),
                                 case(candidate,'tools','candidate-long-tools',seed=HOLDOUT,target=TOOL_TARGET,reason='same independent corpus and tests')],
                {'baseline':base.as_dict(),'candidate':candidate.as_dict(),'role':selected['role'],'screen_plan_sha256':screen['plan_sha256'],
                 'allow_mtp3':screen['evidence']['allow_mtp3'],'note':'Independent seed, 110K tool workload reserves room for tool results and code repair.'})


def final_decision(screen,confirmation=None, *, provenance_equal=False):
    ref=next(r for r in screen['rows'] if r['role']=='reference'); cand=screen.get('next_candidate'); blockers=[]; pair=None
    comparison='NOT_RUN'; diagnostics=[]; observed=None
    if not screen.get('complete'): blockers.append('incomplete final comparison')
    if not ref['eligible']: blockers.append('reference failed; no quality comparison'); comparison='SCREEN_REFERENCE_FAILED'
    if not cand: blockers.append('no candidate demonstrated 10% scenario saving or conservative memory benefit')
    if cand and ref['eligible']:
        if not confirmation or len(confirmation)!=2: blockers.append('long-context tool confirmation incomplete'); comparison='INCOMPLETE'
        else:
            byid={r['case']['id']:r for r in confirmation}
            if set(byid)!={'reference-long-tools','candidate-long-tools'}:
                blockers.append('unexpected or duplicate confirmation case IDs'); comparison='EVIDENCE_MISMATCH'
            else:
                a,b=(byid[x] for x in ('reference-long-tools','candidate-long-tools'))
                diagnostics=[quality_details(a),quality_details(b)]
                x=a.get('workload_result') or {}; y=b.get('workload_result') or {}
                ax=x.get('wall_seconds'); by=y.get('wall_seconds')
                if number(ax) and ax>0 and number(by) and by>0:
                    observed={'reference_seconds':ax,'candidate_seconds':by,
                              'long_tool_saving_pct':100*(ax-by)/ax,
                              'combined_saving_pct':100*((ref['seconds']+ax)-(cand['seconds']+by))/(ref['seconds']+ax),
                              'comparable_for_acceptance':False}
                if not provenance_equal: blockers.append('backend/model/code/driver provenance differs between stages')
                if a['case']['profile']!=ref['profile'] or b['case']['profile']!=cand['profile'] or any(r['case']['workload']!='tools' for r in (a,b)):
                    blockers.append('long-tool profile/workload mismatch')
                if blockers: comparison='EVIDENCE_MISMATCH'
                else:
                    ar,br=tools_ok(a),tools_ok(b)
                    if not ar and not br:
                        comparison='BOTH_LONG_TOOL_GATES_FAILED'; blockers.append('both long-context coding/tool gates failed')
                    elif not ar:
                        comparison='REFERENCE_CONTROL_FAILED'; blockers.append('reference long-context coding/tool gate failed; candidate not rejected, matched comparison inconclusive')
                    elif not br:
                        comparison='CANDIDATE_GATE_FAILED'; blockers.append('candidate long-context coding/tool gate failed')
                    elif not first_equal(x,y):
                        comparison='EVIDENCE_MISMATCH'; blockers.append('long-tool corpus/template mismatch')
                    elif any(abs(r['workload_result']['steps'][0].get('prompt_tokens',0)-TOOL_TARGET)>128 or r['workload_result']['steps'][0].get('cache_tokens')!=0 for r in (a,b)):
                        comparison='EVIDENCE_MISMATCH'; blockers.append('long-tool initial token count/cache evidence mismatch')
                    else:
                        ma,mb=margins([a]),margins([b])
                        if ma is None or mb is None: comparison='EVIDENCE_MISMATCH'; blockers.append('long-tool memory evidence missing')
                        else:
                            aa={'seconds':ref['seconds']+x['wall_seconds'],'margin':{'ram_gib':min(ref['margin']['ram_gib'],ma['ram_gib']),'vram_mib':min(ref['margin']['vram_mib'],ma['vram_mib'])}}
                            bb={'seconds':cand['seconds']+y['wall_seconds'],'margin':{'ram_gib':min(cand['margin']['ram_gib'],mb['ram_gib']),'vram_mib':min(cand['margin']['vram_mib'],mb['vram_mib'])}}
                            pair=benefit(aa,bb)|{'reference_seconds':aa['seconds'],'candidate_seconds':bb['seconds'],'long_tool_reference_seconds':x['wall_seconds'],'long_tool_candidate_seconds':y['wall_seconds'],'long_tool_saving_pct':100*(x['wall_seconds']-y['wall_seconds'])/x['wall_seconds']}
                            if observed: observed['comparable_for_acceptance']=True
                            if not (pair['performance_gate'] or pair['memory_gate']): blockers.append('combined scenario benefit below gate')
                            if pair['long_tool_saving_pct'] < -5: blockers.append('long-context tool workload regressed more than 5%')
                            comparison='MATCHED_GATES_PASSED' if not blockers else 'MATCHED_BENEFIT_GATE_FAILED'
    passed=not blockers and pair is not None
    return {'status':'CANDIDATE_FOR_MANUAL_PRODUCTION_ACCEPTANCE' if passed else ('KEEP_REFERENCE' if ref['eligible'] else 'NO_RECOMMENDATION'),
            'gate_passed':passed,'production_approved':False,'recommended_profile':cand['profile'] if passed else (ref['profile'] if ref['eligible'] else None),
            'comparison_status':comparison,'candidate_rejected':comparison in ('CANDIDATE_GATE_FAILED','MATCHED_BENEFIT_GATE_FAILED'),
            'selected_role':cand['role'] if cand else None,'blockers':blockers,'screen':screen,'confirmation':pair,
            'confirmation_cases':diagnostics,'observed_confirmation_not_necessarily_comparable':observed,
            'remaining_gates':['actual OpenCode verify/chat using existing connector','review logs, backup and explicit config diff','sustained real workload/restart; no statistical equivalence claim'],
            'note':'A bounded final synthetic/fixture acceptance, not proof of global optimum or OpenCode production approval. KEEP_REFERENCE is a no-change default, not proof of superior reference quality. Existing config was not edited.'}


def markdown_final(report):
    lines=['# Final 128K report','',report['status'],'',report['note'],'',
           '| Role | Result | Cold s | Warm s | Long decode t/s | Total s | RAM GiB | VRAM MiB |','|---|---|---:|---:|---:|---:|---:|---:|']
    for x in report['screen']['rows']:
        if not x['eligible']: lines.append(f'| {x["role"]} | {"; ".join(x["reasons"])} | — | — | — | — | — | — |'); continue
        lines.append(f'| {x["role"]} | PASS | {x["cold_seconds"]:.2f} | {x["warm_seconds"]:.2f} | {x["decode_tps"]:.2f} | {x["seconds"]:.2f} | {x["margin"]["ram_gib"]:.2f} | {x["margin"]["vram_mib"]:.0f} |')
    if report['confirmation']:
        c=report['confirmation']; lines += ['',f'Combined measured saving: {c["saving_pct"]:.2f}%; long-tool saving: {c["long_tool_saving_pct"]:.2f}%.']
    if report.get('confirmation_cases'):
        lines += ['', '## Confirmation diagnostics', '', 'Comparison: '+report['comparison_status'], '',
                  '| Case | Strict status | Repair | Final JSON | Wall s |','|---|---|---|---|---:|']
        for c in report['confirmation_cases']:
            wall=c['seconds']; label=f'{wall:.2f}' if number(wall) else '—'
            lines.append(f'| {c["case_id"]} | {c["status"]} | {c.get("repair_passed")} | {c.get("final_json")} | {label} |')
        obs=report.get('observed_confirmation_not_necessarily_comparable')
        if obs and not obs['comparable_for_acceptance']:
            lines += ['',f'Observed long-tool time saving {obs["long_tool_saving_pct"]:.2f}% (diagnostic only; invalid matched acceptance pair).']
    lines += ['','Blockers: '+('; '.join(report['blockers']) or 'none for this limited gate'),'Remaining gates: '+'; '.join(report['remaining_gates']),'','Recommended profile:','```json',json.dumps(report['recommended_profile'],indent=2),'```','']
    return '\n'.join(lines)


def final_status(folder):
    root=Path(folder); out=read_json(root/'final-state.json')
    from v3_host import pid_alive
    out['runner_pid_alive']=pid_alive(out.get('pid'))
    for name in ('screen','confirm'):
        p=root/name/'state.json'
        if p.is_file(): out[name]=read_json(p)
    return out


def bundle_final(root,out):
    from transfer_common import package_lab_run
    return package_lab_run(Path(root),Path(out),Path(__file__).resolve().parents[2])


def run_final(p,host,root,*,resume=False,retry_failed=False,timeout=3600,allow_non_windows=False):
    """One unattended run; existing runner owns/cleans each child, checkpoints attempts."""
    with HostLock(Path(host.v2_root)/'data'/'state'/'qwen4-final.lock'):
        return _run_final(p,host,root,resume=resume,retry_failed=retry_failed,timeout=timeout,allow_non_windows=allow_non_windows)


def _run_final(p,host,root,*,resume=False,retry_failed=False,timeout=3600,allow_non_windows=False):
    root=Path(root).resolve(); validate_plan(p)
    if p['stage']!='final': raise ValueError('not final plan')
    if retry_failed and not resume: raise ValueError('retry-failed requires resume')
    if root.exists():
        if not resume: raise FileExistsError('final run exists; use --resume after inspecting state')
        if read_json(root/'final-plan.json')!=p: raise ValueError('final plan/source changed; use original archive and options')
        prior=read_json(root/'final-state.json')
        if prior.get('status')=='FINISHED':
            raise FileExistsError('final run is already finished; use final-audit or final-bundle')
        if prior.get('status') not in ('STOPPED','RUNNING') or prior.get('plan_sha256')!=p['plan_sha256']:
            raise ValueError('final checkpoint does not match the saved plan')
        if prior.get('phase')=='confirm':
            screen_state=read_json(root/'screen'/'state.json')
            if screen_state.get('status')!='FINISHED':
                raise ValueError('confirm checkpoint requires finished screen evidence')
            sp,_,_,sr=read_run(root/'screen')
            if sp!=p: raise ValueError('screen plan does not match final checkpoint')
            from v3_runner import verify_resume_checkpoint
            verify_resume_checkpoint(sp,screen_state,sr)
    else:
        if resume: raise FileNotFoundError(root)
        root.mkdir(parents=True); atomic_json(root/'final-plan.json',p)
    state={'status':'RUNNING','phase':'screen','pid':os.getpid(),'run_dir':str(root),'plan_sha256':p['plan_sha256']}
    def checkpoint(): state['updated']=utc(); atomic_json(root/'final-state.json',state)
    def stage(pl,name):
        path=root/name
        run_plan(pl,host,path,resume=path.exists() and resume,retry_failed=retry_failed and path.exists(),timeout=timeout,allow_non_windows=allow_non_windows)
        return read_run(path)
    checkpoint()
    try:
        _,_,prov,results=stage(p,'screen'); sr=final_screen_report(p,results); atomic_json(root/'screen-report.json',sr)
        selected=sr['next_candidate']; confirmation=None; same=False
        if selected:
            state['phase']='confirm'; state['selected_role']=selected['role']; checkpoint()
            cp=confirm_plan(p,sr); printlog('Final long-tool pair: reference vs '+selected['role'])
            _,_,prov2,confirmation=stage(cp,'confirm'); same=prov['provenance_sha256']==prov2['provenance_sha256']
        result=final_decision(sr,confirmation,provenance_equal=same)
        atomic_json(root/'final-report.json',result); (root/'final-report.md').write_text(markdown_final(result),encoding='utf-8')
        state['status']='FINISHED'; state['phase']='done'; state['decision']=result['status']; checkpoint(); return result
    except BaseException as exc:
        state['status']='STOPPED'; state['error']='MANUAL_STOP' if isinstance(exc,KeyboardInterrupt) else str(exc); checkpoint(); raise
