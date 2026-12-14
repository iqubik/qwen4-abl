"""Durable, isolated, strictly sequential Dev2 lab execution. Nothing runs without explicit CLI consent."""
from __future__ import annotations
from core.qwen_console import print_console
import contextlib, dataclasses, json, os, re, time, traceback
from pathlib import Path, PurePosixPath
from v3_core import *
from v3_host import *
from v3_workloads import Workloads, validate_frozen_identity

TERMINAL={'PASS','QUALITY_FAIL','SKIPPED_UNSUPPORTED','SKIPPED_UNSAFE_MEMORY'}


def printlog(text): print_console(f'[{utc()}] {text}',flush=True)


def artifact_hashes(folder):
    out={}; names=set()
    for p in sorted(folder.rglob('*')):
        if p.is_symlink(): raise ValueError('symlink in case artifacts: '+str(p))
        if p.is_file() and p!=folder/'result.json':
            name=p.relative_to(folder).as_posix()
            if name.casefold() in names: raise ValueError('case-insensitive artifact collision: '+name)
            names.add(name.casefold()); out[name]=file_sha(p)
    return out


def load_result(path,c,prov,*,verify_artifacts=True):
    p=Path(path); r=read_json(p)
    if r.get('result_sha256')!=digest({k:v for k,v in r.items() if k!='result_sha256'}): raise ValueError('result integrity mismatch: '+str(p))
    if r.get('case')!=c or r.get('provenance_sha256')!=prov or r.get('schema')!=SCHEMA: raise ValueError('result provenance/case mismatch: '+str(p))
    if r.get('status') not in TERMINAL|{'FAILED'}: raise ValueError('unknown result status')
    if verify_artifacts:
        for name,h in r['artifacts'].items():
            pp=PurePosixPath(name)
            if pp.is_absolute() or '..' in pp.parts or '\\' in name or ':' in name: raise ValueError('invalid artifact path')
            dest=(p.parent/name).resolve()
            if not dest.is_relative_to(p.parent.resolve()) or not dest.is_file() or file_sha(dest)!=h: raise ValueError('artifact mismatch: '+name)
        if r['artifacts']!=artifact_hashes(p.parent): raise ValueError('artifact set changed: '+str(p))
    return r


def attempts(run_dir,c):
    d=Path(run_dir)/'cases'/c['id']
    if d.is_symlink(): raise ValueError('symlink in case directory: '+str(d))
    found=sorted(d.glob('attempt-*'))
    if any(p.is_symlink() or not p.is_dir() or not re.fullmatch(r'attempt-\d{4}',p.name) for p in found):
        raise ValueError('invalid attempt directory: '+str(d))
    if [p.name for p in found]!=[f'attempt-{i:04d}' for i in range(1,len(found)+1)]:
        raise ValueError('non-contiguous attempt history: '+str(d))
    return found


def execute_case(host,c,helptext,folder,prov,timeout,*,allow_mtp3=False):
    folder.mkdir(parents=True,exist_ok=False); started=utc(); clock=time.monotonic(); server=OwnedServer(host,Profile(**c['profile']),helptext,folder,timeout,allow_mtp3=allow_mtp3)
    payload=None; error=None; status='FAILED'; stage='startup'; memory={}; evidence={}; reason_code=None
    atomic_json(folder/'case.json',{'schema':SCHEMA,'case':c,'provenance_sha256':prov,'started':started})
    try:
        with server as client:
            stage='inference'; server.telemetry.set_phase('inference')
            runner=Workloads(client,folder,folder.parents[2]/'corpora',server.telemetry.guard)
            payload=runner.execute(c)
            memory=server.telemetry.summary()
            if memory.get('inference_telemetry_complete') is False and not memory.get('hard_error'):
                raise TelemetryLost('no paired RAM/VRAM observation during inference')
            if not memory['memory_safe'] or memory.get('hard_error'): raise UnsafeMemory('unsafe sampled inference memory')
        evidence=log_evidence(folder/'server.stderr.log')
        if not evidence['no_reported_hard_error']: raise RuntimeError('hard error indicated in server log; inspect exact lines')
        if server.telemetry: memory=server.telemetry.summary()
        if not memory.get('memory_safe') or memory.get('hard_error'): raise UnsafeMemory('unsafe or incomplete final telemetry')
        status='PASS' if payload['passed'] else 'QUALITY_FAIL'
    except Unsupported as exc:
        status='SKIPPED_UNSUPPORTED' if stage=='startup' else 'FAILED'; error=str(exc)
        if status=='FAILED': reason_code='RUNNER_FAILURE'
    except (ThermalLimit, TelemetryLost) as exc:
        status='FAILED'; error=str(exc); reason_code=exc.stop_code
    except UnsafeMemory as exc:
        status='SKIPPED_UNSAFE_MEMORY' if stage=='startup' and not (server.telemetry and server.telemetry.hard_error) else 'FAILED'; error=str(exc)
        reason_code=(server.telemetry.stop_code if server.telemetry and server.telemetry.stop_code else getattr(exc,'stop_code',None) or 'MEMORY_GUARD')
    except BaseException as exc:
        status='FAILED'; error=f'{type(exc).__name__}: {exc}'
        (folder/'exception.txt').write_text(traceback.format_exc(),encoding='utf-8')
        if isinstance(exc,KeyboardInterrupt):
            notes=getattr(exc,'__notes__',[])
            error='interrupted by operator'+('; '+ '; '.join(notes) if notes else '')
            reason_code='MANUAL_STOP'
        else: reason_code=server.telemetry.stop_code if server.telemetry and server.telemetry.stop_code else 'RUNNER_FAILURE'
    if server.telemetry: memory=server.telemetry.summary()
    if not evidence: evidence=log_evidence(folder/'server.stderr.log')
    atomic_json(folder/'log-evidence.json',evidence)
    if status in ('PASS','QUALITY_FAIL'): reason_code='NORMAL_COMPLETION'
    result={'schema':SCHEMA,'case':c,'provenance_sha256':prov,'started':started,'ended':utc(),'elapsed_seconds':time.monotonic()-clock,
            'status':status,'reason_code':reason_code,'error':error,'memory':memory,'workload_result':payload,'log_evidence':{'no_reported_hard_error':evidence['no_reported_hard_error'],'cuda_kernel_proven':False},
            'artifacts':artifact_hashes(folder)}
    result['result_sha256']=digest(result); atomic_json(folder/'result.json',result)
    return result


def read_run(run_dir,*,verify_artifacts=True):
    d=Path(run_dir); meta=read_json(d/'run.json'); p=read_json(d/'plan.json'); validate_plan(p)
    if meta['plan_sha256']!=p['plan_sha256']: raise ValueError('run plan mismatch')
    prov=read_json(d/'provenance.json')
    if prov['provenance_sha256']!=digest({k:v for k,v in prov.items() if k!='provenance_sha256'}) or meta['provenance_sha256']!=prov['provenance_sha256']: raise ValueError('run provenance mismatch')
    results=[]
    for c in p['cases']:
        a=attempts(d,c)
        for previous in a[:-1]:
            path=previous/'result.json'
            if not path.is_file():
                continue  # interrupted attempts can legitimately lack a terminal file
            old=load_result(path,c,prov['provenance_sha256'],verify_artifacts=verify_artifacts)
            if old['status']!='FAILED':
                raise ValueError(f'an earlier attempt for {c["id"]} is already terminal')
        if a and (a[-1]/'result.json').is_file():
            r=load_result(a[-1]/'result.json',c,prov['provenance_sha256'],verify_artifacts=verify_artifacts)
            payload=r.get('workload_result') or {}
            if payload.get('corpus_sha256'):
                corpus_workload='warm' if c['workload']=='final-warm' else c['workload']
                corpus=read_json(d/'corpora'/f'{corpus_workload}-{c["seed"]}-{c["target"]}.json')
                if corpus.get('corpus_sha256')!=digest({k:v for k,v in corpus.items() if k!='corpus_sha256'}) or corpus['corpus_sha256']!=payload['corpus_sha256']: raise ValueError('frozen corpus integrity mismatch')
                validate_frozen_identity(corpus,corpus_workload,c['seed'],c['target'])
                first={'warm':'warm-0','final-warm':'warm-0','quality':'near-capacity','tools':'tool-0'}[c['workload']]
                request=read_json(a[-1]/first/'request.json')
                if request['messages']!=corpus['messages'] or request.get('tools')!=corpus.get('tools'): raise ValueError('saved request does not match frozen corpus')
            results.append(r)
    return p,meta,prov,results


def verify_resume_checkpoint(plan, state, results):
    # Потеря подтверждённой попытки не равна пропуску до первого запуска.
    if not isinstance(state,dict) or state.get('status') not in ('RUNNING','STOPPED','FINISHED'):
        raise ValueError('resume refused: invalid or missing checkpoint')
    expected={c['id'] for c in plan['cases']}
    current={r['case']['id']:r['status'] for r in results}
    recorded=state.get('completed')
    if not isinstance(recorded,list):
        raise ValueError('resume refused: invalid completed list')
    seen=set()
    for entry in recorded:
        if not isinstance(entry,dict) or not isinstance(entry.get('id'),str) or entry['id'] not in expected or entry['id'] in seen:
            raise ValueError('resume refused: invalid completed case in checkpoint')
        cid=entry['id']
        seen.add(cid)
        status=entry.get('status')
        if not isinstance(status,str) or status not in TERMINAL|{'FAILED'}:
            raise ValueError('resume refused: invalid checkpoint result status')
        if status in TERMINAL and current.get(cid)!=status:
            raise ValueError(f'resume refused: completed result missing or changed: {cid}')
        if status=='FAILED' and cid not in current:
            raise ValueError(f'resume refused: recorded failed result missing: {cid}')
    if state['status']=='FINISHED' and (
            [entry['id'] for entry in recorded] != [c['id'] for c in plan['cases']]
            or set(current)!=expected or any(v not in TERMINAL for v in current.values())
            or any(entry['status']!=current[entry['id']] for entry in recorded)
            or state.get('current') is not None
            or ('total' in state and (type(state['total']) is not int or state['total']!=len(expected)))):
        raise ValueError('resume refused: finished run has incomplete evidence')


def run_plan(p,host,run_dir,*,resume=False,retry_failed=False,timeout=3600,allow_non_windows=False):
    validate_plan(p); run_dir=Path(run_dir).resolve()
    if os.name!='nt' and not allow_non_windows: raise RuntimeError('live lab intended for target Windows host; mock tests are separate')
    if not integer(timeout) or not 30<=timeout<=14400: raise ValueError('timeout must be 30..14400 seconds')
    if p['stage'] in ('screen','v4-screen','v4-combination-screen','final','final-confirm') and host.expected_commit.lower()!=COMMIT: raise ValueError('historical v2 screen must use original backend; new backend is a separate paired validation branch')
    if retry_failed and not resume: raise ValueError('retry-failed requires resume')
    with HostLock(Path(host.v2_root)/'data'/'state'/'qwen4-v3.lock'), windows_server_operation_guard(host.v2_root), Awake():
        host.assert_exclusive(); version,helptext=inspect_backend(host)
        if p['stage'] in ('v4-screen','v4-combination-screen'):
            from v4_matrix import validate_capabilities
            caps=validate_capabilities(p.get('evidence',{}).get('capabilities',{}))
            if caps.get('backend_help_sha256')!=text_sha(helptext) or caps.get('backend_version')!=version.strip():
                raise ValueError('v4 capability probe is stale or belongs to a different backend build; rerun v4-probe')
            if caps.get('capabilities_sha256')!=p.get('evidence',{}).get('capabilities_sha256'):
                raise ValueError('v4 capability record hash mismatch')
        # Avoid consuming the GPU while v2 active, including during long hash scan.
        printlog('Hashing backend, libraries and both model shards; no model inference started.')
        prov=provenance(host,version,helptext); fingerprint=prov['provenance_sha256']
        if p['stage']=='v4-combination-screen' and fingerprint!=p.get('evidence',{}).get('source_provenance_sha256'):
            raise ValueError('combination-screen provenance does not match the source one-factor run; rebuild it from the same backend, model, code and driver state')
        refinement=p.get('evidence',{}).get('refinement_source')
        if p['stage']=='validate' and refinement is not None:
            if not isinstance(refinement,dict) or refinement.get('provenance_sha256')!=fingerprint:
                raise ValueError('validation provenance differs from the source screening run')
        host.assert_exclusive()
        if run_dir.exists():
            if not resume: raise FileExistsError('run already exists; use --resume after inspecting state')
            oldp,meta,oldprov,prior_results=read_run(run_dir,verify_artifacts=True)
            if oldp!=p or oldprov!=prov: raise ValueError('resume refused: plan/backend/model/code/driver provenance changed')
            previous_state=read_json(run_dir/'state.json')
            verify_resume_checkpoint(p,previous_state,prior_results)
            if previous_state['status']=='FINISHED':
                # Полностью проверенный прогон не переписываем даже при resume.
                return {**previous_state,'completed':[dict(x,reused=True) for x in previous_state['completed']]}
            if not retry_failed:
                terminal={r['case']['id'] for r in prior_results if r['status'] in TERMINAL}
                if any(c['id'] not in terminal and attempts(run_dir,c) for c in p['cases']):
                    raise RuntimeError('incomplete/technical failure exists; inspect artifacts, then use --resume --retry-failed')
        else:
            if resume: raise FileNotFoundError('run to resume does not exist')
            run_dir.mkdir(parents=True,exist_ok=False)
            meta={'schema':SCHEMA,'plan_sha256':p['plan_sha256'],'provenance_sha256':fingerprint,
                  'memory_guard':host.memory_guard_config(),'created':utc()}
            atomic_json(run_dir/'run.json',meta); atomic_json(run_dir/'plan.json',p); atomic_json(run_dir/'provenance.json',prov)
            (run_dir/'backend-help.txt').write_text(helptext,encoding='utf-8')
        state={'schema':SCHEMA,'pid':os.getpid(),'run_dir':str(run_dir),'status':'RUNNING','updated':utc(),'completed':[],'current':None,'total':len(p['cases'])}
        def checkpoint(): state['updated']=utc(); atomic_json(run_dir/'state.json',state)
        checkpoint()
        try:
            for i,c in enumerate(p['cases'],1):
                host.assert_exclusive(); a=attempts(run_dir,c)
                if a:
                    r=load_result(a[-1]/'result.json',c,fingerprint) if (a[-1]/'result.json').is_file() else None
                    if r and r['status'] in TERMINAL:
                        printlog(f'[{i}/{len(p["cases"])}] Reuse completed {c["id"]}: {r["status"]}')
                        state['completed'].append({'id':c['id'],'status':r['status'],'reused':True}); checkpoint(); continue
                    if not retry_failed: raise RuntimeError('incomplete/technical failure exists; inspect artifacts, then use --resume --retry-failed')
                folder=run_dir/'cases'/c['id']/f'attempt-{len(a)+1:04d}'
                state['current']={'id':c['id'],'workload':c['workload'],'attempt':str(folder),'started':utc()}; checkpoint()
                printlog(f'[{i}/{len(p["cases"])}] {c["id"]} | {c["workload"]} | {c["profile"]}')
                result=execute_case(host,c,helptext,folder,fingerprint,timeout,allow_mtp3=p['stage'] in ('final','final-confirm','v4-screen','v4-combination-screen','validate') and p['evidence'].get('allow_mtp3') is True)
                state['completed'].append({'id':c['id'],'status':result['status'],'reused':False}); state['current']=None; checkpoint()
                printlog(f'{c["id"]}: {result["status"]}'+(' — '+result['error'] if result['error'] else ''))
                if result.get('reason_code')=='MANUAL_STOP':
                    # Кейс записан, но CLI сохраняет нормальный код прерывания 130.
                    raise KeyboardInterrupt
                if result['status']=='FAILED': raise RuntimeError('technical failure; matrix stopped, evidence retained')
            state['status']='FINISHED'; checkpoint(); return state
        except BaseException as exc:
            state['status']='STOPPED'; state['error']='MANUAL_STOP' if isinstance(exc,KeyboardInterrupt) else str(exc); checkpoint(); raise
