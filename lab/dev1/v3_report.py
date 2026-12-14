"""Evidence-based screening and paired acceptance. Never edits production config."""
from __future__ import annotations
import statistics
from v3_core import *
from v3_planner import estimate


def good(r):
    p=r.get('workload_result') or {}; m=r.get('memory') or {}; log=r.get('log_evidence') or {}
    return (r.get('status')=='PASS' and p.get('passed') is True and m.get('memory_safe') is True and not m.get('hard_error')
            and number(m.get('min_ram_gib')) and number(m.get('min_vram_mib'))
            and log.get('no_reported_hard_error') is True and bool(p.get('steps')) and all(s.get('valid') is True for s in p['steps'])
            and number(p.get('wall_seconds')) and p['wall_seconds']>0)


def screen_report(p,results):
    data=[]; seen=set()
    for r in results:
        c=r['case']; payload=r.get('workload_result') or {}
        if c['workload']!='cold' or not good(r) or not payload.get('performance_comparable'): continue
        s=payload['steps'][0]
        if s['prompt_tokens']!=REFERENCE_PROMPT or s['output_tokens']!=192 or s['cache_tokens']!=0: continue
        if not all(number(s.get(k)) and s[k]>0 for k in ('prefill_tps','decode_tps')): continue
        prof=Profile(**c['profile']); seen.add(prof.key)
        data.append({'id':c['id'],'profile':prof.as_dict(),'profile_key':prof.key,'prefill':s['prefill_tps'],'decode':s['decode_tps'],'evidence':'v3 verified cold request','wall_seconds':payload['wall_seconds']})
    for h in p.get('evidence',{}).get('anchors',[]):
        if h['profile_key'] not in seen and not h.get('reasons'):
            data.append({'id':h['id'],'profile':h['profile'],'profile_key':h['profile_key'],'prefill':h['prefill'],'decode':h['decode'],'evidence':'historical v2 only','wall_seconds':None})
    for item in data:
        item['estimated_mixed_seconds']=round(estimate(item),3)
        item['estimated_decode_4096_seconds']=round(estimate(item,'decode'),3)
    data.sort(key=lambda x:x['estimated_mixed_seconds'])
    frontier=[a for a in data if not any(b['prefill']>=a['prefill'] and b['decode']>=a['decode'] and (b['prefill']>a['prefill'] or b['decode']>a['decode']) for b in data)]
    # Distinguish preferred candidate for next validation from production acceptance.
    candidates=[x for x in data if Profile(**x['profile'])!=Profile() and not x['profile']['mtp']]
    return {'stage':'screen','rows':data,'frontier':[x['id'] for x in frontier],'next_candidate':candidates[0] if candidates else None,
            'note':'Single-run estimated ranking only, not a measured agent performance or production approval.'}


def paired_report(p,results):
    base=Profile(**p['evidence']['baseline']); candidate=Profile(**p['evidence']['candidate']); byid={r['case']['id']:r for r in results}
    groups={}; blockers=[]; pairs=[]
    for c in p['cases']:
        key=(c['workload'],c['seed']); role='A' if Profile(**c['profile'])==base else 'B' if Profile(**c['profile'])==candidate else None
        if role is None: blockers.append('unexpected profile '+c['id']); continue
        if role in groups.setdefault(key,{}): blockers.append('duplicate paired case '+c['id']); continue
        groups[key][role]=byid.get(c['id'])
    for (workload,seed),pair in sorted(groups.items()):
        a,b=pair.get('A'),pair.get('B'); label=f'{workload}/{seed}'
        if not a or not b: blockers.append(label+': missing paired results'); continue
        if not good(a) or not good(b): blockers.append(label+': reference or candidate failed quality/evidence/memory'); continue
        x,y=a['workload_result'],b['workload_result']
        if not x.get('corpus_sha256') or x['corpus_sha256']!=y.get('corpus_sha256'): blockers.append(label+': corpus mismatch'); continue
        # First request must be identical across profiles (subsequent tool path may vary as part of measured task).
        sx,sy=x['steps'][0],y['steps'][0]
        if any(sx.get(k) is None or sx.get(k)!=sy.get(k) for k in ('request_sha256','template_sha256','token_ids_sha256','prompt_tokens')):
            blockers.append(label+': first request mismatch'); continue
        if workload=='warm':
            if len(x['steps'])!=4 or len(y['steps'])!=4: blockers.append(label+': warm step count'); continue
            if x.get('cache_reuse_90pct') is not True or y.get('cache_reuse_90pct') is not True: blockers.append(label+': reference or candidate cache coverage below 90% of previous input prefix')
        if workload=='tools':
            for k,v in (('A',x),('B',y)):
                q=v.get('quality') or {}; hidden=q.get('hidden') or {}; public=q.get('public') or {}
                if q.get('passed') is not True or hidden.get('total')!=1000 or hidden.get('passed')!=1000 or public.get('total')!=5 or public.get('passed')!=5 or q.get('tested_final_revision') is not True:
                    blockers.append(label+': '+k+' tool repair proof missing')
        if workload in ('warm','quality'):
            for k,v in (('A',x),('B',y)):
                q=v.get('quality'); scores=q if isinstance(q,list) else [q]
                if not scores or not all(isinstance(s,dict) and s.get('passed') is True and s.get('correct')==s.get('total') and s.get('total',0)>0 for s in scores): blockers.append(label+': '+k+' exact quality proof missing')
        for k,r in (('A',a),('B',b)):
            if Profile(**r['case']['profile']).mtp and not r['workload_result'].get('mtp_evidence',{}).get('verified'):
                blockers.append(label+': '+k+' MTP actual draft/acceptance evidence missing')
        ma,mb=a['memory'],b['memory']
        ram=mb.get('min_ram_gib'); ram0=ma.get('min_ram_gib'); vr=mb.get('min_vram_mib'); vr0=ma.get('min_vram_mib')
        if not all(number(v) for v in (ram,ram0,vr,vr0)): blockers.append(label+': sampled minima missing'); continue
        pairs.append({'workload':workload,'seed':seed,'a_seconds':x['wall_seconds'],'b_seconds':y['wall_seconds'],
                      'saved_percent':100*(x['wall_seconds']-y['wall_seconds'])/x['wall_seconds'], 'ram_gain_gib':ram-ram0,'vram_gain_mib':vr-vr0,
                      'cache_a':x.get('cache_reuse_90pct'),'cache_b':y.get('cache_reuse_90pct')})
    seeds=sorted({c['seed'] for c in p['cases']})
    agent=[]
    for seed in seeds:
        rows=[x for x in pairs if x['seed']==seed and x['workload'] in ('warm','tools')]
        if len(rows)!=2: continue
        a=sum(x['a_seconds'] for x in rows); b=sum(x['b_seconds'] for x in rows)
        agent.append({'seed':seed,'a_seconds':a,'b_seconds':b,'saved_percent':100*(a-b)/a})
    savings=[r['saved_percent'] for r in agent]; near=[x['saved_percent'] for x in pairs if x['workload']=='quality']
    if len(seeds)!=2 or len(pairs)!=6 or len(agent)!=2 or len(near)!=2: blockers.append('incomplete two matched seed pairs across 3 workloads')
    perf=bool(len(savings)==2 and statistics.median(savings)>=10 and min(savings)>0 and near and min(near)>=-5)
    memory=bool(len(pairs)==6 and len(savings)==2 and min(savings)>=-5 and near and min(near)>=-5 and
                (all(x['ram_gain_gib']>=1.0 and x['vram_gain_mib']>=-128 for x in pairs) or all(x['vram_gain_mib']>=512 and x['ram_gain_gib']>=-.25 for x in pairs)))
    passed=not blockers and (perf or memory)
    if not passed and not blockers: blockers.append('neither performance nor conservative memory benefit demonstrated')
    return {'stage':'validate','gate_passed':passed,'production_approved':False,'status':'CANDIDATE_FOR_MANUAL_PRODUCTION_ACCEPTANCE' if passed else 'KEEP_REFERENCE','recommended_profile':candidate.as_dict() if passed else base.as_dict(),
            'candidate_flags':candidate.flags() if passed else None,'paired_results':pairs,'agent_pairs':agent,'median_agent_saving_pct':statistics.median(savings) if savings else None,
            'performance_gate':perf,'memory_gate':memory,'blockers':blockers,
            'remaining_gates':['actual OpenCode provider roundtrip','sustained load/restart and recovery test','manual review of effective CUDA path and provenance','explicit production config backup/diff'],
            'note':'Two paired seeds are not statistical equivalence. Synthetic fixture is not routerfw or actual OpenCode. No auto-apply.'}


def report(p,results):
    result={'schema':SCHEMA,'plan_sha256':p['plan_sha256'],'cases_total':len(p['cases']),'cases_measured':len(results),
            'statuses':[{'id':r['case']['id'],'status':r['status'],'error':r.get('error')} for r in results]}
    if p['stage']=='screen': result.update(screen_report(p,results))
    elif p['stage']=='validate': result.update(paired_report(p,results))
    else:
        result.update(stage=p['stage'],gate_passed=False,note='Pilot/MTP diagnostics only, not production acceptance.',measurements=[{'id':r['case']['id'],'profile':r['case']['profile'],'memory':r['memory'],'workload_result':r['workload_result']} for r in results])
    return result


def markdown(r):
    lines=['# Qwen4 128K v3 report','',f'Stage: {r["stage"]}; cases {r["cases_measured"]}/{r["cases_total"]}.','',r.get('note',''),'','| Case | Status |','|---|---|']
    for s in r['statuses']: lines.append(f'| {s["id"]} | {s["status"]} |')
    if r['stage']=='screen':
        lines+=['','## Screening (not acceptance)','','| Profile | Prefill | Decode | Estimated mixed seconds | Evidence |','|---|---:|---:|---:|---|']
        for x in r['rows']: lines.append(f'| {x["id"]} | {x["prefill"]:.2f} | {x["decode"]:.2f} | {x["estimated_mixed_seconds"]:.2f} | {x["evidence"]} |')
    elif r['stage']=='validate':
        lines+=['',f'## {r["status"]}','','| Workload | Seed | Reference s | Candidate s | Savings % |','|---|---:|---:|---:|---:|']
        for x in r['paired_results']: lines.append(f'| {x["workload"]} | {x["seed"]} | {x["a_seconds"]:.2f} | {x["b_seconds"]:.2f} | {x["saved_percent"]:.2f} |')
        lines+=['','Blockers: '+('; '.join(r['blockers']) or 'none for this limited gate'),'Remaining gates: '+('; '.join(r['remaining_gates']))]
    return '\n'.join(lines)+'\n'
