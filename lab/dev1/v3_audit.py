"""Read-only replay of a completed Final Acceptance run (no GPU/network)."""
from __future__ import annotations
from pathlib import Path
from v3_core import digest, file_sha, read_json, number, validate_plan
from v3_api import SSE, counters
from v3_fixture import Fixture
from quality_lab import score
from v3_runner import read_run, attempts
from v3_final import final_screen_report, final_decision, confirm_plan, markdown_final
from v3_planner import import_v2
import json
from datetime import datetime


def require(condition, label):
    if not condition: raise ValueError('audit evidence mismatch: '+label)


def replay_step(folder, step=None):
    request=read_json(folder/'request.json'); stored=read_json(folder/'response.json'); m=read_json(folder/'metrics.json')
    sse=SSE(expected_model=request['model']); last=-1.; count=0
    with (folder/'events.jsonl').open(encoding='utf-8-sig') as f:
        for line in f:
            x=json.loads(line); t=x['elapsed_seconds']
            require(number(t) and t>=last, str(folder)+' event time order'); last=t
            sse.feed(x['data'],t); count+=1
    require(count>0 and last<=stored['client']['wall_seconds'],str(folder)+' SSE terminal time')
    response=sse.result(stored['client']['wall_seconds'])
    require(response==stored,str(folder)+' reconstructed SSE response')
    if step is not None:
        require(step==m,str(folder)+' summary/metrics')
        require(digest(request)==m['request_sha256'] and digest(response)==m['response_sha256'],str(folder)+' request/response digest')
    expected=m.get('expected_prompt_tokens',m.get('prompt_tokens'))
    computed=counters(response,expected,request['max_tokens'],cold=(step is None or m.get('cache_policy')=='cold'))
    require(computed['valid'] and all(m.get(k)==v for k,v in computed.items()),str(folder)+' API counters')
    return request,response,m,count


def _repair(folder, requests, responses, quality):
    fixture=Fixture(); messages=list(requests[0]['messages']); final=''; stopped=False
    for i,(req,res) in enumerate(zip(requests,responses)):
        require(req['messages']==messages,str(folder)+' tool conversation chain')
        ch=res['choices'][0]; msg=ch['message']; messages.append(msg)
        if ch['finish_reason']=='tool_calls':
            for call in msg['tool_calls']:
                value=fixture.invoke(call)
                messages.append({'role':'tool','tool_call_id':call['id'],'content':json.dumps(value,ensure_ascii=False)})
        else:
            if ch['finish_reason']=='stop': final=msg.get('content',''); stopped=True
            require(i==len(responses)-1,str(folder)+' request after terminal tool turn')
    out=fixture.finish(final); out['completed_with_stop']=stopped; out['passed']=out['passed'] and stopped
    require(all(out.get(k)==v for k,v in quality.items()),str(folder)+' fixture verdict')
    if (folder/'tool-trace.json').exists(): require(read_json(folder/'tool-trace.json')==fixture.calls,str(folder)+' tool trace')
    return out


def _retrieval(folder, manifest, requests, responses, quality):
    keys=[manifest['first_keys'],['retrieve_1','retrieve_5'],['chain','latest_revision'],['quota_sum','missing','publish']]
    require(len(quality)==4 and len(responses)==5,str(folder)+' warm turn count')
    prior=list(requests[0]['messages']); out=[]
    for i,(req,res) in enumerate(zip(requests,responses)):
        require(req['messages']==prior,str(folder)+' warm conversation chain')
        ch=res['choices'][0]; prior=prior+[ch['message']]
        if i<4:
            sub={k:{name:manifest[k][name] for name in keys[i]} for k in ('expected','groups')}
            q=score(sub,ch['message']['content']); q['finish_reason']=ch['finish_reason']; q['passed']=q['passed'] and ch['finish_reason']=='stop'
            require(all(q.get(k)==v for k,v in quality[i].items()),str(folder)+' retrieval verdict')
            out.append(q)
        if i+1<len(requests):
            nxt=requests[i+1]['messages']
            require(len(nxt)==len(prior)+1 and nxt[:-1]==prior and nxt[-1]['role']=='user',str(folder)+' next user turn')
            prior=nxt
    return out


def _memory(folder, r):
    rows=[json.loads(line) for line in (folder/'telemetry.jsonl').read_text(encoding='utf-8-sig').splitlines() if line]
    active=[x for x in rows if x['phase']!='startup']; m=r['memory']
    require(bool(active),str(folder)+' missing active memory samples')
    require(len(rows)==m['samples'] and len(active)==m['active_samples'],str(folder)+' telemetry counts')
    ram=[x['free_ram_gib'] for x in active if isinstance(x.get('free_ram_gib'),(int,float))]
    vram=[x['gpu']['memory.free'] for x in active if isinstance(x.get('gpu'),dict) and isinstance(x['gpu'].get('memory.free'),(int,float))]
    require(bool(ram) and bool(vram) and min(ram)==m['min_ram_gib'] and min(vram)==m['min_vram_mib'],str(folder)+' telemetry minima')
    if all('memory_state' in x for x in active):
        safe=all(x.get('memory_safe') is True and x['memory_state']!='CRITICAL' for x in active)
    else:  # Historical runs used the 3 GiB / 192 MiB gate; keep their replay semantics.
        safe=all(x.get('memory_safe') is True and x['free_ram_gib']>=3 and x['gpu']['memory.free']>=192 for x in active)
    require(safe==m['memory_safe'],str(folder)+' telemetry memory gate')
    times=[datetime.fromisoformat(x['time']).timestamp() for x in active]
    gaps=[b-a for a,b in zip(times,times[1:])]
    return {'samples':len(rows),'active_samples':len(active),'max_active_gap_seconds':max(gaps,default=0.),'wall_clock_monotonic':all(x>=0 for x in gaps),
            'thermal_guard_replay':'NOT_VERIFIED'}


def replay_case(stage,r):
    case_id=r['case']['id']; status=r['status']; w=r['workload_result']
    if status in ('SKIPPED_UNSUPPORTED','SKIPPED_UNSAFE_MEMORY'):
        require(w is None,case_id+' skipped case unexpectedly has inference results')
        return {'id':case_id,'status':status,'replayed':False,'reason_code':r.get('reason_code'),
                'request_count':0,'event_count':0,'smoke_event_count':0,'wall_seconds':0.0,
                'quality':None,'telemetry':None}
    folder=attempts(stage,r['case'])[-1]
    require(w is not None and status in ('PASS','QUALITY_FAIL'),str(folder)+' not a completed inference case')
    q=w['quality']
    requests=[]; responses=[]; events=0
    for m in w['steps']:
        req,res,_,n=replay_step(folder/m['name'],m); requests.append(req); responses.append(res); events+=n
    require(abs(sum(s['wall_seconds'] for s in w['steps'])-w['wall_seconds'])<1e-6,str(folder)+' workload total')
    _,_,_,smoke_events=replay_step(folder/'smoke')
    if r['case']['workload'] in ('probe','tools'):
        quality=_repair(folder,requests,responses,q)
    elif r['case']['workload']=='final-warm':
        c=r['case']; corpus=read_json(stage/'corpora'/f'warm-{c["seed"]}-{c["target"]}.json')
        quality=_retrieval(folder,corpus['manifest'],requests,responses,q)
    else: raise ValueError('unsupported final replay workload')
    # Quality details are re-derived; never change the recorded verdict.
    return {'id':r['case']['id'],'status':r['status'],'replayed':True,'request_count':len(requests),'event_count':events,'smoke_event_count':smoke_events,'wall_seconds':w['wall_seconds'],
            'quality':quality,'telemetry':_memory(folder,r)}


def audit_final(folder,historical=None):
    folder=Path(folder).resolve(); original=read_json(folder/'final-report.json'); plan=validate_plan(read_json(folder/'final-plan.json'))
    p,_,a,x=read_run(folder/'screen'); require(p==plan,'screen plan')
    require({r['case']['id'] for r in x}=={c['id'] for c in p['cases']},'incomplete screen evidence')
    screen=final_screen_report(p,x); y=None; same=False; replays=[replay_case(folder/'screen',r) for r in x]
    if screen['next_candidate']:
        cp,_,b,y=read_run(folder/'confirm'); require(cp==confirm_plan(p,screen),'confirmation plan')
        require({r['case']['id'] for r in y}=={c['id'] for c in cp['cases']},'incomplete confirmation evidence')
        same=a['provenance_sha256']==b['provenance_sha256']; replays.extend(replay_case(folder/'confirm',r) for r in y)
    decision=final_decision(screen,y,provenance_equal=same)
    for key in ('status','gate_passed','selected_role','recommended_profile'):
        require(original[key]==decision[key],'historical final decision '+key)
    history=None
    if historical is not None:
        imported=import_v2(historical); lookup={r['id']:r for r in imported['rows']}
        matches={r['id']:r==lookup.get(r['id']) for r in p['evidence']['historical_rows']}
        require(all(matches.values()),'historical first-matrix row mismatch')
        history={'matches':matches,'source_sha256':imported['source_sha256'],'source_content_sha256':imported['source_content_sha256'],
                 'recorded_source_sha256':p['evidence'].get('historical_source_sha256'),'recorded_content_sha256':p['evidence'].get('historical_source_content_sha256')}
        if history['recorded_content_sha256'] is not None: require(history['recorded_content_sha256']==history['source_content_sha256'],'historical content hash')
    byid={r['id']:r for r in replays}
    for c in decision.get('confirmation_cases',[]):
        q=byid[c['case_id']]['quality'] or {}
        for k in ('repair_passed','final_answer_format','final_answer_semantic_exact'): c[k]=q.get(k)
    for row in decision['screen']['rows']:
        if not row['eligible'] and row.get('warm_details'):
            replay=byid[row['role']+'-near-warm']
            q=replay['quality']
            # Пропуск сохраняет причину, а не превращается в результаты инференса.
            if not replay['replayed'] or not isinstance(q,list): continue
            row['warm_details']['quality_turns']=[{'strict_passed':x['passed'],'strict_correct':x['correct'],'total':x['total'],'diagnostic':x['diagnostic'],'finish_reason':x['finish_reason']} for x in q]
    # Strip full trace from report to keep output small, but preserve quality detail.
    for r in replays:
        if isinstance(r['quality'],dict): r['quality'].pop('calls',None)
    return {'schema':'qwen4-final-offline-replay-1','original_final_report_sha256':file_sha(folder/'final-report.json'),
            'original_decision':original['status'],'original_modified':False,'stage_provenance_equal':same,'historical':history,
            'requests_replayed':sum(x['request_count'] for x in replays),'smoke_requests_replayed':sum(x['replayed'] for x in replays),
            'events_replayed_including_done':sum(x['event_count']+x['smoke_event_count'] for x in replays),
            'cases':replays,'decision':decision,'limitations':['Checks saved artifacts and reconstructs SSE/quality; does not execute GPU or establish authenticity of original producer.',
                'Historical source without recorded hash is corroborated by matching rows, not cryptographic proof of the original directory.','Telemetry replay checks recorded RAM/VRAM evidence only; it does not verify thermal cutoff, sensor freshness or watchdog timing.',
                'No retroactive gate relaxation or production configuration changes.']}
