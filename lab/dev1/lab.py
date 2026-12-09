#!/usr/bin/env python3
"""Qwen4 fixed 128K Dev2 CLI. Offline planning by default; live requires --execute."""
from __future__ import annotations
import argparse, dataclasses, json, os, sys, tempfile, zipfile
from pathlib import Path
from v3_core import *
from v3_planner import import_v2, screen_plan, pilot_plan, probe_plan, validate_stage, mtp_plan
from v3_host import Host, pid_alive
from v3_runner import run_plan, read_run
from v3_report import report, markdown
from v3_final import final_plan, run_final, final_status, bundle_final
from v3_audit import audit_final

PROJECT_ROOT=Path(__file__).resolve().parents[2]
ROOT=PROJECT_ROOT/'data'/'dev1'


def profile_arg(path):
    if path is None: return Profile()
    obj=read_json(path)
    if 'profile' in obj: obj=obj['profile']
    return Profile(**obj)


def save(path,obj):
    p=Path(path)
    if p.exists(): raise FileExistsError(f'not overwriting {p}; choose a new output')
    atomic_json(p,obj); print(p.resolve())


def bundle_run(run_dir,out):
    root=Path(run_dir).resolve(); out=Path(out).resolve()
    if out.is_relative_to(root): raise ValueError('bundle output must be outside run directory')
    if out.exists(): raise FileExistsError(out)
    state=read_json(root/'state.json')
    if state.get('status') not in ('FINISHED','STOPPED'): raise ValueError('only finished/stopped runs may be bundled')
    read_run(root)
    out.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(prefix='.bundle-',suffix='.zip',dir=out.parent); os.close(fd)
    try:
        with zipfile.ZipFile(temp,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=6) as z:
            for p in sorted(root.rglob('*')):
                if p.is_symlink(): raise ValueError('symlink in run output')
                if p.is_file(): z.write(p,arcname=root.name+'/'+p.relative_to(root).as_posix())
        with zipfile.ZipFile(temp) as z:
            if z.testzip() is not None: raise RuntimeError('ZIP CRC verification failed')
        os.replace(temp,out)
    finally:
        if os.path.exists(temp): os.unlink(temp)
    print(out); return out


def cli(argv=None):
    p=argparse.ArgumentParser(description=__doc__); sub=p.add_subparsers(dest='cmd',required=True)
    h=sub.add_parser('make-host',help='write local path template; no backend/network access'); h.add_argument('--out',type=Path,default=ROOT/'host.json')
    imp=sub.add_parser('import-v2'); imp.add_argument('source',type=Path); imp.add_argument('--out',type=Path,required=True)
    s=sub.add_parser('plan-screen'); s.add_argument('imported',type=Path); s.add_argument('--out',type=Path,required=True); s.add_argument('--budget',type=int,default=8); s.add_argument('--include-moe',action='store_true')
    probe=sub.add_parser('plan-probe'); probe.add_argument('--profile',type=Path); probe.add_argument('--out',type=Path,required=True)
    pilot=sub.add_parser('plan-pilot'); pilot.add_argument('--profile',type=Path); pilot.add_argument('--out',type=Path,required=True)
    v=sub.add_parser('plan-validate'); group=v.add_mutually_exclusive_group(required=True); group.add_argument('--profile',type=Path); group.add_argument('--screen-run',type=Path); v.add_argument('--out',type=Path,required=True)
    mtp=sub.add_parser('plan-mtp'); mtp.add_argument('--profile',type=Path,required=True); mtp.add_argument('--out',type=Path,required=True)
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
    elif a.cmd in ('final-run','final-status','final-bundle'):
        if not valid_id(a.run_name): raise ValueError('invalid final run name')
        folder=ROOT/'runs'/a.run_name
        if a.cmd=='final-status': print(json.dumps(final_status(folder),ensure_ascii=False,indent=2))
        elif a.cmd=='final-bundle':
            state=final_status(folder)
            if state['status'] not in ('FINISHED','STOPPED') or state['runner_pid_alive']: raise ValueError('stop the final runner before bundling')
            for stage in ('screen','confirm'):
                if (folder/stage/'run.json').exists(): read_run(folder/stage)
            print(bundle_final(folder,a.out))
        else:
            obj=final_plan(import_v2(a.source),a.mtp_depth)
            print('Final plan:',obj['plan_sha256'],'fixed context:',CONTEXT,flush=True)
            for c in obj['cases']: print(c['id'],c['profile'],flush=True)
            print('Then one matched long-tool pair only if a candidate passes; run directory:',folder,flush=True)
            if not a.execute: print('DRY RUN ONLY. No backend or API started.'); return 0
            host=Host(**read_json(a.host)) if a.host else Host.default()
            result=run_final(obj,host,folder,resume=a.resume,retry_failed=a.retry_failed,timeout=a.timeout)
            print('Decision:',result['status'],'report:',folder/'final-report.md',flush=True)
            out=ROOT/'exports'/(a.run_name+'.zip')
            if out.exists(): print('Export already exists; use final-bundle with a new output path:',out)
            else: print('Results ZIP:',bundle_final(folder,out))
    elif a.cmd=='final-audit':
        if a.out.resolve().is_relative_to(a.run_dir.resolve()): raise ValueError('audit output must be outside original run')
        save(a.out,audit_final(a.run_dir,a.historical))
    elif a.cmd=='show-plan':
        obj=validate_plan(read_json(a.plan)); print('Stage:',obj['stage'],'cases:',len(obj['cases']),'fixed context:',obj['context']); print('Plan hash:',obj['plan_sha256'])
        for i,c in enumerate(obj['cases'],1): print(i,c['id'],c['workload'],c['profile'],c['reason'])
    elif a.cmd=='run':
        obj=validate_plan(read_json(a.plan))
        if not a.execute:
            print('DRY RUN ONLY. No host configuration read, no model/API/process started.'); print('Cases:',len(obj['cases']),'stage:',obj['stage']); return 0
        host=Host(**read_json(a.host)); name=a.run_name or f'{obj["stage"]}-{obj["plan_sha256"][:12]}'
        if not valid_id(name): raise ValueError('invalid run name')
        folder=ROOT/'runs'/name; print('Run directory:',folder,flush=True)
        state=run_plan(obj,host,folder,resume=a.resume,retry_failed=a.retry_failed,timeout=a.timeout)
        print(json.dumps(state,ensure_ascii=False,indent=2))
    elif a.cmd=='status':
        state=read_json(a.run_dir/'state.json'); state['runner_pid_alive']=pid_alive(state.get('pid')); print(json.dumps(state,ensure_ascii=False,indent=2))
    elif a.cmd=='bundle': bundle_run(a.run_dir,a.out)
    elif a.cmd=='report':
        md=a.out.with_suffix('.md')
        if md.exists() or a.out.exists() or a.out.suffix.lower()!='.json': raise ValueError('choose unused .json output and matching .md path')
        obj,_,_,results=read_run(a.run_dir); r=report(obj,results); save(a.out,r)
        md.write_text(markdown(r),encoding='utf-8'); print(md.resolve())
    return 0

if __name__=='__main__':
    try: sys.exit(cli())
    except (ValueError,RuntimeError,OSError) as exc:
        print(f'ERROR: {exc}',file=sys.stderr); sys.exit(1)
    except KeyboardInterrupt:
        print('Interrupted.',file=sys.stderr); sys.exit(130)
