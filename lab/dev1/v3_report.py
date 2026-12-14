"""Evidence-based screening and paired acceptance. Never edits production config."""
from __future__ import annotations
import statistics
from v3_core import *
from v3_planner import estimate


def valid_memory_evidence(m):
    if (not isinstance(m,dict) or m.get('memory_safe') is not True or m.get('hard_error') or m.get('stop_code')
            or m.get('telemetry_status','HEALTHY') not in ('HEALTHY','DEGRADED')
            or not all(number(m.get(k)) and m[k]>=0 for k in ('min_ram_gib','min_vram_mib'))):
        return False
    # В старых отчётах нет счётчиков фазы. Частичный новый формат не считаем старым.
    fields=('inference_memory_samples','inference_samples','active_samples','samples')
    if 'inference_telemetry_complete' in m or any(k in m for k in fields[:2]):
        return (m.get('inference_telemetry_complete') is True and all(type(m.get(k)) is int for k in fields)
                and 0<m['inference_memory_samples']<=m['inference_samples']<=m['active_samples']<=m['samples'])
    return True


def good(r):
    p=r.get('workload_result') or {}; m=r.get('memory') or {}; log=r.get('log_evidence') or {}
    return (r.get('status')=='PASS' and p.get('passed') is True and valid_memory_evidence(m)
            and log.get('no_reported_hard_error') is True and bool(p.get('steps')) and all(s.get('valid') is True for s in p['steps'])
            and number(p.get('wall_seconds')) and p['wall_seconds']>0)


def valid_mtp_evidence(mtp):
    return (isinstance(mtp,dict) and mtp.get('verified') is True and
            type(mtp.get('draft_tokens')) is int and type(mtp.get('accepted_tokens')) is int and
            0<mtp['accepted_tokens']<=mtp['draft_tokens'])


def screen_report(p,results):
    data=[]; seen=set()
    for r in results:
        c=r['case']; payload=r.get('workload_result') or {}
        if c['workload']!='cold' or not good(r) or not payload.get('performance_comparable'): continue
        prof=Profile(**c['profile'])
        if prof.mtp and not valid_mtp_evidence(payload.get('mtp_evidence')): continue
        s=payload['steps'][0]
        if s['prompt_tokens']!=REFERENCE_PROMPT or s['output_tokens']!=192 or s['cache_tokens']!=0: continue
        if not all(number(s.get(k)) and s[k]>0 for k in ('prefill_tps','decode_tps')): continue
        seen.add(prof.key)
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


def exact_score(score_record, total):
    return (isinstance(score_record,dict) and score_record.get('passed') is True and
            score_record.get('finish_reason')=='stop' and score_record.get('valid_json',True) is True and
            not score_record.get('missing') and not score_record.get('extra') and type(score_record.get('total')) is int and
            type(score_record.get('correct')) is int and score_record['correct']==score_record['total']==total)


def pair_evidence_error(case_obj,payload):
    # Проверяем исходные счётчики. Summary-флаг не подменяет замер.
    steps=payload['steps']; workload=case_obj['workload']; quality=payload.get('quality')
    if not all(number(step.get('wall_seconds')) and step['wall_seconds']>0 for step in steps):
        return 'missing request wall times'
    if abs(sum(step['wall_seconds'] for step in steps)-payload['wall_seconds'])>1e-6:
        return 'request wall times do not match workload total'
    first=steps[0]
    if (type(first.get('prompt_tokens')) is not int or abs(first['prompt_tokens']-case_obj['target'])>128 or
            type(first.get('cache_tokens')) is not int or first['cache_tokens']!=0 or first.get('cache_policy','cold')!='cold'):
        return 'initial prompt calibration or cold-cache proof'
    if workload=='warm':
        if len(steps)!=4 or not isinstance(quality,list) or len(quality)!=4 or not all(
                exact_score(row,n) for row,n in zip(quality,(3,2,2,3))):
            return 'exact four-turn warm proof missing'
        if any(step.get('finish_reason')!='stop' for step in steps):
            return 'warm reply did not stop normally'
        if payload.get('cache_reuse_90pct') is not True or any(
                type(step.get('common_prefix_tokens')) is not int or step['common_prefix_tokens']<=100000 or
                type(step.get('cache_tokens')) is not int or type(step.get('prompt_tokens')) is not int or
                not 0<=step['cache_tokens']<=step['prompt_tokens'] or
                10*step['cache_tokens']<9*step['common_prefix_tokens'] for step in steps[1:]):
            return 'warm cache counter proof missing'
    elif workload=='quality':
        if len(steps)!=1 or steps[0].get('finish_reason')!='stop' or not exact_score(quality,10):
            return 'exact ten-answer quality proof missing'
    elif workload=='tools':
        if not isinstance(quality,dict): return 'complete tool repair proof missing'
        q=quality; hidden=q.get('hidden'); public=q.get('public')
        if not isinstance(hidden,dict) or not isinstance(public,dict): return 'complete tool repair proof missing'
        if (not 2<=len(steps)<=8 or steps[-1].get('finish_reason')!='stop' or
                any(step.get('finish_reason')!='tool_calls' for step in steps[:-1]) or
                not all(q.get(key) is True for key in ('passed','final_json','completed_with_stop','tested_final_revision')) or
                ('repair_passed' in q and q['repair_passed'] is not True) or
                hidden.get('total')!=1000 or hidden.get('passed')!=1000 or
                public.get('total')!=5 or public.get('passed')!=5):
            return 'complete tool repair proof missing'
    return None


def paired_report(p,results):
    base=Profile(**p['evidence']['baseline']); candidate=Profile(**p['evidence']['candidate'])
    registered={case_obj['id']:case_obj for case_obj in p['cases']}
    byid={}; groups={}; blockers=[]; pairs=[]; order=[]
    for result in results:
        case_obj=result.get('case') or {}; cid=case_obj.get('id')
        if cid not in registered or case_obj!=registered[cid] or cid in byid:
            blockers.append('unexpected, duplicate or mismatched result: '+str(cid))
            continue
        byid[cid]=result
    holdout={c['seed'] for c in p['cases'] if c['seed']!=281}
    for c in p['cases']:
        key=(c['workload'],c['seed']); role='A' if Profile(**c['profile'])==base else 'B' if Profile(**c['profile'])==candidate else None
        order.append((role,c['seed'],c['repeat'],c['workload']))
        if role is None: blockers.append('unexpected profile '+c['id']); continue
        if role in groups.setdefault(key,{}): blockers.append('duplicate paired case '+c['id']); continue
        groups[key][role]=byid.get(c['id'])
    if len(holdout)!=1:
        blockers.append('expected one independent holdout seed')
    else:
        seed=next(iter(holdout))
        expected=[(role,s,repeat,w) for role,s,repeat in [('A',281,0),('B',281,0),('B',seed,1),('A',seed,1)]
                  for w in ('warm','quality','tools')]
        if order!=expected: blockers.append('plan does not use matched ABBA order')
    used_corpora={}
    for (workload,seed),pair in sorted(groups.items()):
        a,b=pair.get('A'),pair.get('B'); label=f'{workload}/{seed}'
        if not a or not b: blockers.append(label+': missing paired results'); continue
        if not good(a) or not good(b): blockers.append(label+': reference or candidate failed quality/evidence/memory'); continue
        x,y=a['workload_result'],b['workload_result']
        if not x.get('corpus_sha256') or x['corpus_sha256']!=y.get('corpus_sha256'): blockers.append(label+': corpus mismatch'); continue
        used=used_corpora.setdefault(workload,set())
        if x['corpus_sha256'] in used:
            blockers.append(label+': holdout reuses a previous corpus'); continue
        used.add(x['corpus_sha256'])
        # First request must be identical across profiles (subsequent tool path may vary as part of measured task).
        sx,sy=x['steps'][0],y['steps'][0]
        if (any(not isinstance(sx.get(k),str) or not sx[k] or sx[k]!=sy.get(k)
                for k in ('request_sha256','template_sha256','token_ids_sha256')) or
                sx.get('prompt_tokens')!=sy.get('prompt_tokens')):
            blockers.append(label+': first request mismatch'); continue
        insufficiencies=[f'{label}: {role} {reason}' for role,r in (('A',a),('B',b))
                         if (reason:=pair_evidence_error(r['case'],r['workload_result'])) is not None]
        if insufficiencies:
            blockers.extend(insufficiencies)
            continue
        for k,r in (('A',a),('B',b)):
            if Profile(**r['case']['profile']).mtp and not valid_mtp_evidence(r['workload_result'].get('mtp_evidence')):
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
