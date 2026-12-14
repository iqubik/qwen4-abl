#!/usr/bin/env python3
"""Qwen4 fixed 128K Dev1 / adaptive v4 CLI. Offline planning by default; live requires --execute."""
from __future__ import annotations
from core.qwen_console import print_console
import argparse, dataclasses, json, os, sys, tempfile
from pathlib import Path
from v3_core import *
from v3_planner import import_v2, screen_plan, pilot_plan, probe_plan, validate_stage, mtp_plan
from v3_host import Host, pid_alive
from v3_runner import run_plan, read_run
from v3_report import report, markdown
from v3_final import final_plan, run_final, final_status, bundle_final
from v3_audit import audit_final
from v4_matrix import (probe_capabilities, build_screen_plan, build_combination_plan_from_run,
                       build_refinement_from_run, build_screen_report, v4_report_markdown)

PROJECT_ROOT=Path(__file__).resolve().parents[2]
ROOT=PROJECT_ROOT/'data'/'dev1'
sys.path.insert(0,str(PROJECT_ROOT/'tools'/'project_transfer'))
from transfer_common import package_lab_run, publish_new_file


def profile_arg(path):
    if path is None: return Profile()
    obj=read_json(path)
    if 'profile' in obj: obj=obj['profile']
    return Profile(**obj)


def write_new_report(path, text):
    p=Path(path); p.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(prefix='.'+p.name+'.',dir=p.parent)
    staged=Path(name)
    try:
        with os.fdopen(fd,'w',encoding='utf-8',newline='\n') as stream:
            stream.write(text); stream.flush(); os.fsync(stream.fileno())
        publish_new_file(staged,p)
    finally:
        staged.unlink(missing_ok=True)
    return p


def save(path,obj):
    print(write_new_report(path,json.dumps(obj,ensure_ascii=False,indent=2,allow_nan=False)+'\n').resolve())


def bundle_run(run_dir,out):
    root=Path(run_dir); out=Path(out)
    state=read_json(root/'state.json')
    if state.get('status') not in ('FINISHED','STOPPED'): raise ValueError('only finished/stopped runs may be bundled')
    plan_obj,_,_,results=read_run(root)
    if state.get('status')=='FINISHED':
        _require_full_stage(plan_obj,results)
    exported=package_lab_run(root,out,PROJECT_ROOT)
    print(exported); return exported


def _require_full_stage(plan_obj,results):
    from v3_runner import TERMINAL
    expected={case['id'] for case in plan_obj['cases']}
    complete={result['case']['id'] for result in results if result['status'] in TERMINAL}
    if not expected or complete!=expected or len(results)!=len(expected):
        raise ValueError('Finished run has incomplete evidence')


def verify_final_bundle_evidence(folder,state):
    if state['status']=='FINISHED':
        # Не доверяем сохранённому флагу: аудит заново восстанавливает решение
        # и проверяет обязательные стадии и хеши их артефактов.
        audit_final(folder)
        return
    for stage in ('screen','confirm'):
        path=folder/stage/'run.json'
        if path.exists() or (stage=='screen' and state.get('phase')=='confirm'):
            plan_obj,_,_,results=read_run(folder/stage)
            if stage=='screen' and state.get('phase')=='confirm':
                _require_full_stage(plan_obj,results)


def load_project_host(path):
    host=Host(**read_json(path))
    configured=Path(host.v2_root)
    # Иначе runner создаёт lock в старом checkout и не защищает рабочий сервер.
    if not configured.is_absolute() or configured.resolve()!=PROJECT_ROOT:
        raise ValueError('host.json belongs to another checkout; regenerate it with make-host')
    return host


def report_paths(run_dir, output):
    # Отчёт не должен менять инвентарь файлов ни одной попытки прогона.
    markdown_path=output.with_suffix('.md')
    run_root=run_dir.resolve()
    for path in (output,markdown_path):
        resolved=path.resolve()
        if resolved.is_relative_to(run_root):
            child=resolved.relative_to(run_root).parts
            if len(child)!=1:
                raise ValueError('report output must be outside immutable run subdirectories')
        if path.exists() or path.is_symlink(): raise ValueError('report output already exists')
    if output.suffix.lower()!='.json': raise ValueError('choose .json output and matching .md path')
    return markdown_path

def cli(argv=None):
    p=argparse.ArgumentParser(description=__doc__); sub=p.add_subparsers(dest='cmd',required=True)
    h=sub.add_parser('make-host',help='write local path template; no backend/network access'); h.add_argument('--out',type=Path,default=ROOT/'host.json')
    imp=sub.add_parser('import-v2'); imp.add_argument('source',type=Path); imp.add_argument('--out',type=Path,required=True)
    s=sub.add_parser('plan-screen'); s.add_argument('imported',type=Path); s.add_argument('--out',type=Path,required=True); s.add_argument('--budget',type=int,default=8); s.add_argument('--include-moe',action='store_true')
    probe=sub.add_parser('plan-probe'); probe.add_argument('--profile',type=Path); probe.add_argument('--out',type=Path,required=True)
    pilot=sub.add_parser('plan-pilot'); pilot.add_argument('--profile',type=Path); pilot.add_argument('--out',type=Path,required=True)
    v=sub.add_parser('plan-validate'); group=v.add_mutually_exclusive_group(required=True); group.add_argument('--profile',type=Path); group.add_argument('--screen-run',type=Path); v.add_argument('--out',type=Path,required=True)
    mtp=sub.add_parser('plan-mtp'); mtp.add_argument('--profile',type=Path,required=True); mtp.add_argument('--out',type=Path,required=True)
    v4p=sub.add_parser('v4-probe',help='inspect pinned backend CLI capabilities; no model inference'); v4p.add_argument('--host',type=Path,default=ROOT/'host.json'); v4p.add_argument('--out',type=Path,default=ROOT/'capabilities.json')
    v4s=sub.add_parser('v4-plan',help='create adaptive v4 screening plan; offline'); v4s.add_argument('--capabilities',type=Path,default=ROOT/'capabilities.json'); v4s.add_argument('--out',type=Path,default=ROOT/'plans'/'v4-screen.json'); v4s.add_argument('--budget',type=int,default=23)
    v4c=sub.add_parser('v4-combine-plan',help='build bounded pairwise combinations from measured one-factor results; offline'); v4c.add_argument('run_dir',type=Path); v4c.add_argument('--out',type=Path,required=True); v4c.add_argument('--budget',type=int,default=8)
    v4n=sub.add_parser('v4-refine-plan',help='select a passing screen candidate and build matched ABBA validation'); v4n.add_argument('run_dir',type=Path); v4n.add_argument('--candidate-index',type=int,default=1); v4n.add_argument('--out',type=Path,default=ROOT/'plans'/'v4-validation.json')
    v4r=sub.add_parser('v4-report',help='build v4 screen report from a completed/partial run'); v4r.add_argument('run_dir',type=Path); v4r.add_argument('--out',type=Path,required=True)
    f=sub.add_parser('final-run',help='bounded final comparison; dry-run unless --execute'); f.add_argument('source',type=Path); f.add_argument('--mtp-depth',type=int,choices=(1,3),default=1); f.add_argument('--host',type=Path); f.add_argument('--execute',action='store_true'); f.add_argument('--resume',action='store_true'); f.add_argument('--retry-failed',action='store_true'); f.add_argument('--timeout',type=int,default=3600); f.add_argument('--run-name',default='final-128k')
    fs=sub.add_parser('final-status'); fs.add_argument('--run-name',default='final-128k')
    fb=sub.add_parser('final-bundle'); fb.add_argument('--run-name',default='final-128k'); fb.add_argument('--out',type=Path,required=True)
    fa=sub.add_parser('final-audit',help='offline evidence replay; no server or GPU'); fa.add_argument('run_dir',type=Path); fa.add_argument('--historical',type=Path); fa.add_argument('--out',type=Path,required=True)
    d=sub.add_parser('show-plan'); d.add_argument('plan',type=Path)
    run=sub.add_parser('run',help='start owned local server sequentially (requires explicit --execute)'); run.add_argument('plan',type=Path); run.add_argument('--host',type=Path,default=ROOT/'host.json'); run.add_argument('--execute',action='store_true'); run.add_argument('--resume',action='store_true'); run.add_argument('--retry-failed',action='store_true'); run.add_argument('--timeout',type=int,default=3600); run.add_argument('--run-name')
    stat=sub.add_parser('status'); stat.add_argument('run_dir',type=Path)
    bundle=sub.add_parser('bundle'); bundle.add_argument('run_dir',type=Path); bundle.add_argument('--out',type=Path,required=True)
    rep=sub.add_parser('report'); rep.add_argument('run_dir',type=Path); rep.add_argument('--out',type=Path,required=True)
    a=p.parse_args(argv)
    if a.cmd=='make-host': save(a.out,dataclasses.asdict(Host.default()))
    elif a.cmd=='import-v2':
        obj=import_v2(a.source); save(a.out,obj); print('Imported',len(obj['rows']),'historical rows;',obj['historical_state'])
    elif a.cmd=='plan-screen': save(a.out,screen_plan(read_json(a.imported),a.budget,a.include_moe))
    elif a.cmd=='plan-probe': save(a.out,probe_plan(profile_arg(a.profile)))
    elif a.cmd=='plan-pilot': save(a.out,pilot_plan(profile_arg(a.profile)))
    elif a.cmd=='plan-validate':
        if a.profile: candidate=profile_arg(a.profile)
        else:
            plan_obj,_,_,results=read_run(a.screen_run)
            if plan_obj['stage']!='screen' or len(results)!=len(plan_obj['cases']) or any(r['status']=='FAILED' for r in results): raise ValueError('screen run is incomplete or failed')
            r=report(plan_obj,results); item=r.get('next_candidate')
            if not item: raise ValueError('no non-baseline screening candidate')
            candidate=Profile(**item['profile'])
        save(a.out,validate_stage(candidate))
    elif a.cmd=='plan-mtp': save(a.out,mtp_plan(profile_arg(a.profile)))
    elif a.cmd=='v4-probe':
        host=load_project_host(a.host); obj=probe_capabilities(host); save(a.out,obj)
        print('Backend capabilities inspected; no inference was started.')
    elif a.cmd=='v4-plan':
        obj=build_screen_plan(read_json(a.capabilities),a.budget); save(a.out,obj)
        print_console('V4 screening cases:',len(obj['cases']),'MoE cache cases:',sum(1 for c in obj['cases'] if Profile(**c['profile']).moe_cache))
    elif a.cmd=='v4-combine-plan':
        obj=build_combination_plan_from_run(a.run_dir,a.budget); save(a.out,obj)
        print_console('V4 combination-screen cases:',len(obj['cases']),'one-factor winners:',json.dumps(obj['evidence']['one_factor_winners'],ensure_ascii=False))
    elif a.cmd=='v4-refine-plan':
        obj=build_refinement_from_run(a.run_dir,a.candidate_index); save(a.out,obj)
        print_console('Matched ABBA validation cases:',len(obj['cases']),'candidate:',obj['evidence']['candidate'])
    elif a.cmd=='v4-report':
        plan_obj,_,provenance,results=read_run(a.run_dir)
        if plan_obj.get('stage') not in ('v4-screen','v4-combination-screen'): raise ValueError('v4-report requires a v4-screen or v4-combination-screen run')
        obj=build_screen_report(plan_obj,results,run_provenance_sha256=provenance['provenance_sha256'])
        md=report_paths(a.run_dir,a.out)
        save(a.out,obj)
        write_new_report(md,v4_report_markdown(obj))
        print(md.resolve())
    elif a.cmd in ('final-run','final-status','final-bundle'):
        if not valid_id(a.run_name): raise ValueError('invalid final run name')
        folder=ROOT/'runs'/a.run_name
        if a.cmd=='final-status': print(json.dumps(final_status(folder),ensure_ascii=False,indent=2))
        elif a.cmd=='final-bundle':
            state=final_status(folder)
            if state['status'] not in ('FINISHED','STOPPED') or state['runner_pid_alive']: raise ValueError('stop the final runner before bundling')
            verify_final_bundle_evidence(folder,state)
            print(bundle_final(folder,a.out))
        else:
            obj=final_plan(import_v2(a.source),a.mtp_depth)
            print_console('Final plan:',obj['plan_sha256'],'fixed context:',CONTEXT,flush=True)
            for c in obj['cases']: print(c['id'],c['profile'],flush=True)
            print('Then one matched long-tool pair only if a candidate passes; run directory:',folder,flush=True)
            if not a.execute: print_console('DRY RUN ONLY. No backend or API started.'); return 0
            host=load_project_host(a.host) if a.host else Host.default()
            result=run_final(obj,host,folder,resume=a.resume,retry_failed=a.retry_failed,timeout=a.timeout)
            print_console('Decision:',result['status'],'report:',folder/'final-report.md',flush=True)
            out=ROOT/'exports'/(a.run_name+'.zip')
            if out.exists(): print('Export already exists; use final-bundle with a new output path:',out)
            else: print_console('Results ZIP:',bundle_final(folder,out))
    elif a.cmd=='final-audit':
        if a.out.resolve().is_relative_to(a.run_dir.resolve()): raise ValueError('audit output must be outside original run')
        save(a.out,audit_final(a.run_dir,a.historical))
    elif a.cmd=='show-plan':
        obj=validate_plan(read_json(a.plan)); print_console('Stage:',obj['stage'],'cases:',len(obj['cases']),'fixed context:',obj['context']); print('Plan hash:',obj['plan_sha256'])
        for i,c in enumerate(obj['cases'],1): print(i,c['id'],c['workload'],c['profile'],c['reason'])
    elif a.cmd=='run':
        obj=validate_plan(read_json(a.plan))
        if not a.execute:
            print_console('DRY RUN ONLY. No host configuration read, no model/API/process started.'); print_console('Cases:',len(obj['cases']),'stage:',obj['stage']); return 0
        host=load_project_host(a.host); name=a.run_name or f'{obj["stage"]}-{obj["plan_sha256"][:12]}'
        if not valid_id(name): raise ValueError('invalid run name')
        folder=ROOT/'runs'/name; print_console('Run directory:',folder,flush=True)
        state=run_plan(obj,host,folder,resume=a.resume,retry_failed=a.retry_failed,timeout=a.timeout)
        print(json.dumps(state,ensure_ascii=False,indent=2))
    elif a.cmd=='status':
        state=read_json(a.run_dir/'state.json'); state['runner_pid_alive']=pid_alive(state.get('pid')); print(json.dumps(state,ensure_ascii=False,indent=2))
    elif a.cmd=='bundle': bundle_run(a.run_dir,a.out)
    elif a.cmd=='report':
        md=report_paths(a.run_dir,a.out)
        obj,_,prov,results=read_run(a.run_dir); is_v4=obj.get('stage') in ('v4-screen','v4-combination-screen')
        r=build_screen_report(obj,results,run_provenance_sha256=prov['provenance_sha256']) if is_v4 else report(obj,results); save(a.out,r)
        write_new_report(md,v4_report_markdown(r) if is_v4 else markdown(r)); print(md.resolve())
    return 0

if __name__=='__main__':
    try: sys.exit(cli())
    except (ValueError,RuntimeError,OSError) as exc:
        print_console(f'ERROR: {exc}',file=sys.stderr); sys.exit(1)
    except KeyboardInterrupt:
        print_console('Interrupted.',file=sys.stderr); sys.exit(130)
