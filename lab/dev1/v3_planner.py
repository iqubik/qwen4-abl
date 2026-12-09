"""Import actual v2 output and propose bounded, staged experiments; never starts a server."""
from __future__ import annotations
import json, zipfile, re
from pathlib import Path, PurePosixPath
from v3_core import *

PASS_V2 = {'PASS','REUSED_EXISTING','REUSED_PRIOR_MATRIX','REUSED_BASELINE','BASELINE'}

class Bundle:
    """Bounded, single-root evidence reader; ZIP and directory are equivalent logically.

    Hashes detect corruption or drift, not authenticity. A malicious producer can
    manufacture an internally consistent bundle; historical evidence is screening only.
    """
    def __init__(self,path):
        self.path=Path(path); self.z=None; self.consumed={}; self.base=None
        try:
            if self.path.is_dir():
                self.names=[]
                for f in self.path.rglob('*'):
                    if f.is_symlink(): raise ValueError('symlink in historical directory')
                    if f.is_file(): self.names.append(f.relative_to(self.path).as_posix())
                self.archive_sha=None
            elif self.path.suffix.lower()=='.zip':
                self.archive_sha=file_sha(self.path); self.z=zipfile.ZipFile(self.path); self.names=self.z.namelist()
            else: raise ValueError('v2 source must be directory or ZIP')
            seen=set()
            for n in self.names:
                q=PurePosixPath(n); normalized=n.rstrip('/').casefold()
                if (q.is_absolute() or '..' in q.parts or '\\' in n or ':' in n or normalized in seen or
                        any(not part or part in ('.','..') or part.endswith(('.', ' ')) for part in n.rstrip('/').split('/'))):
                    raise ValueError('unsafe or duplicate historical path: '+n)
                seen.add(normalized)
            self.name_set=set(self.names)
        except BaseException:
            if self.z: self.z.close()
            raise
    def __enter__(self): return self
    def __exit__(self,*args):
        if self.z: self.z.close()
    def raw(self,name,limit=32*1024*1024):
        if name not in self.name_set: return None
        if self.z:
            info=self.z.getinfo(name)
            if info.is_dir() or info.file_size>limit: raise ValueError('invalid or oversized member: '+name)
            raw=self.z.read(info)
        else:
            p=self.path/name
            if p.is_symlink() or not p.resolve().is_relative_to(self.path.resolve()) or p.stat().st_size>limit: raise ValueError('unsafe file: '+name)
            raw=p.read_bytes()
            if len(raw)>limit: raise ValueError('oversized file: '+name)
        h=hashlib.sha256(raw).hexdigest()
        if name in self.consumed and self.consumed[name]!=h: raise ValueError('historical evidence changed during import: '+name)
        self.consumed[name]=h
        return raw
    def read(self,name):
        raw=self.raw(name)
        return json.loads(raw.decode('utf-8-sig')) if raw is not None else None
    def unique(self,suffix):
        matches=[n for n in self.names if n==suffix or n.endswith('/'+suffix)]
        if len(matches)>1: raise ValueError('ambiguous '+suffix)
        return matches[0] if matches else None
    def member(self,relative):
        return (self.base+'/' if self.base else '')+relative
    def fingerprint(self):
        # Fingerprint only evidence used by this importer. Live final-server logs
        # are deliberately excluded; the old runner may still have them open.
        for n in list(self.consumed): self.raw(n)
        if self.z and file_sha(self.path)!=self.archive_sha: raise ValueError('ZIP changed during import')
        prefix=self.base+'/' if self.base else ''
        if any(not n.startswith(prefix) for n in self.consumed): raise ValueError('evidence outside run root')
        manifest={n[len(prefix):]:h for n,h in sorted(self.consumed.items())}
        return digest(manifest),manifest


def response_evidence(r,row):
    if not isinstance(r,dict): return {'status':'missing_raw_response'}
    usage=r.get('usage') or {}; timing=r.get('timings') or {}; detail=usage.get('prompt_tokens_details') or {}
    count=usage.get('prompt_tokens'); out=usage.get('completion_tokens'); cache=timing.get('cache_n'); uc=detail.get('cached_tokens')
    pn=timing.get('prompt_n'); choices=r.get('choices') or []; finish=choices[0].get('finish_reason') if len(choices)==1 else None
    flags=[]
    if not all(integer(x) and x>0 for x in (count,out)) or count!=row.get('PromptTokens') or out!=row.get('CompletionTokens'): flags.append('usage mismatch')
    if type(cache) is not int or cache!=0: flags.append('cache_n not proven zero')
    if uc is not None and (not integer(uc) or uc!=cache): flags.append('cache counters disagree')
    if pn!=count: flags.append('processed tokens not equal usage')
    if finish not in ('length','stop'): flags.append('missing/invalid finish')
    if r.get('model')!=ALIAS: flags.append('model alias mismatch')
    if timing.get('predicted_n')!=out: flags.append('predicted tokens mismatch')
    if not integer(count) or not integer(out) or usage.get('total_tokens')!=count+out: flags.append('total tokens mismatch')
    for key,col in [('prompt_per_second','PrefillTokensPerSec'),('predicted_per_second','DecodeTokensPerSec'),('prompt_ms','PromptMs'),('predicted_ms','DecodeMs')]:
        a,b=timing.get(key),row.get(col)
        if not (number(a) and number(b) and a>0 and b>0 and abs(a/b-1)<=.01): flags.append('timing mismatch '+key)
    if row.get('MTP'):
        d,a=timing.get('draft_n'),timing.get('draft_n_accepted')
        if not(integer(d) and integer(a) and 0<a<=d): flags.append('MTP accepted/draft counters missing')
    return {'status':'verified_cold_response' if not flags else 'unverified_raw_response','flags':flags,'usage':usage,'timings':timing,'finish':finish}


def _index_rows(rows):
    if not isinstance(rows,list) or not rows or len(rows)>100: raise ValueError('invalid historical row list')
    out={}; seen=set()
    for r in rows:
        if not isinstance(r,dict): raise ValueError('invalid historical row')
        cid=r.get('CaseId')
        if not valid_id(cid) or cid.casefold() in seen: raise ValueError('invalid/duplicate historical case id')
        seen.add(cid.casefold()); out[cid]=r
    return out


def _compare_rows(final,checkpoint,choice):
    a,b=_index_rows(final),_index_rows(checkpoint)
    if list(a)!=list(b): raise ValueError('historical result/checkpoint case IDs or order differ')
    for cid,r in a.items():
        old=b[cid]
        if r==old: continue
        # V2 wrote the table/checkpoint before annotating the winning performance
        # row with its separate needle result. This is the ONLY allowed drift.
        quality=a.get('quality-needle-candidate-'+cid)
        if not (r.get('TestType')=='performance' and r.get('QualityStatus')=='PASS' and
                old.get('QualityStatus') in ('','NOT_TESTED') and quality and
                quality.get('Status')=='PASS' and quality.get('QualityStatus')=='PASS' and
                quality.get('ContextSize')==CONTEXT and
                all(quality.get(k)==r.get(k) for k in ('CacheK','CacheV','Batch','UBatch','Threads','ThreadsBatch','FitTarget_MiB','FlashAttention','MTP')) and
                isinstance(choice,dict) and choice.get('CaseId')=='final-'+cid and
                {k:v for k,v in r.items() if k!='QualityStatus'}=={k:v for k,v in old.items() if k!='QualityStatus'}):
            raise ValueError('historical result/checkpoint disagreement: '+cid)


def _metadata_flags(meta,row,profile):
    if not isinstance(meta,dict): return ['missing case metadata']
    if meta.get('SchemaVersion')!='128K-Matrix-v2' or meta.get('BackendCommit')!=COMMIT or meta.get('ModelAlias')!=ALIAS or meta.get('PromptSHA256')!=REFERENCE_HASH or meta.get('PromptChars')!=len(performance_prompt()) or meta.get('ExpectedBaselinePromptTokens')!=REFERENCE_PROMPT or meta.get('MaxTokens')!=192 or meta.get('Temperature')!=0 or meta.get('Thinking') is not False or meta.get('ConfigFileModified') is not False:
        return ['case metadata mismatch']
    expected={'Id':row['CaseId'],'TestType':row['TestType'],'ContextSize':CONTEXT,'PromptLines':3600,
              'K':profile.k,'V':profile.v,'Batch':profile.batch,'UBatch':profile.ubatch,'Threads':profile.threads,
              'ThreadsBatch':profile.threads_batch,'FitTarget':profile.fit_target,'FlashAttention':profile.flash,'MTP':bool(profile.mtp)}
    if profile.mtp: expected['MtpN']=profile.mtp
    c=meta.get('Case')
    if not isinstance(c,dict) or any(c.get(k)!=v for k,v in expected.items()): return ['case/profile metadata mismatch']
    return []


def _prompt_matches(raw):
    if raw is None: return False
    try: text=raw.decode('utf-8-sig')
    except UnicodeError: return False
    # Set-Content appends a single platform newline; the API text was hashed
    # before serialization. Do not normalize internal whitespace or line ends.
    expected=performance_prompt()
    return text in (expected,expected+'\n',expected+'\r\n')


def _mtp_smoke_ok(raw):
    try:
        choices=raw['choices']; ch=choices[0]; calls=ch['message']['tool_calls']; call=calls[0]
        from quality_lab import strict_json
        return (raw.get('model')==ALIAS and len(choices)==1 and ch['finish_reason']=='tool_calls' and len(calls)==1 and
                call.get('type')=='function' and call['function']['name']=='qwen4_ping' and strict_json(call['function']['arguments'])=={'value':'ping'})
    except (KeyError,TypeError,IndexError,ValueError): return False


def import_v2(path):
    with Bundle(path) as b:
        final=b.unique('final.json'); rows_name=b.unique('matrix-results.json')
        if not final and not rows_name: raise ValueError('missing final.json / matrix-results.json')
        root=PurePosixPath(final or rows_name).parent
        b.base='' if str(root)=='.' else root.as_posix()
        if rows_name and rows_name!=b.member('matrix-results.json'): raise ValueError('matrix rows outside final run root')
        raw=b.read(final or rows_name)
        if final:
            if not isinstance(raw,dict) or not isinstance(raw.get('Results'),list): raise ValueError('invalid final.json')
            expected={'Engine':'llama.cpp','BackendCommit':COMMIT,'ContextSize':CONTEXT,'ModelAlias':ALIAS,'StrataIncluded':False,
                      'LowerContextSweep':False,'ConfigFileModified':False,'PerformancePromptSHA256':REFERENCE_HASH}
            if any(raw.get(k)!=v for k,v in expected.items()): raise ValueError('historical final header mismatch or missing provenance')
            rows=raw['Results']; indexed=_index_rows(rows)
            if not integer(raw.get('CompletedCases')) or raw['CompletedCases']!=len(rows) or type(raw.get('FatalStop')) is not bool or not raw.get('RunId') or not raw.get('FinishedAt'):
                raise ValueError('incomplete historical final metadata')
            checkpoint=b.read(b.member('matrix-results.json')); state=b.read(b.member('matrix-state.json'))
            if checkpoint is None or state is None: raise ValueError('missing matrix-results.json or matrix-state.json; final evidence incomplete')
            if not isinstance(state,dict) or state.get('RunId')!=raw['RunId'] or state.get('CompletedCases')!=len(rows) or state.get('FatalStop') is not raw['FatalStop']:
                raise ValueError('historical state metadata mismatch')
            _compare_rows(rows,checkpoint,raw.get('FinalChoice')); _compare_rows(rows,state.get('Results'),raw.get('FinalChoice'))
            run_status='finished_fatal' if raw['FatalStop'] else 'finished'
        else:
            rows=raw; _index_rows(rows); run_status='partial_not_final'
        result=[]
        for row in rows:
            if row.get('TestType') not in ('performance','baseline'): continue
            cid=row['CaseId']; flags=[]
            try: prof=Profile.from_row(row)
            except (KeyError,TypeError,ValueError) as exc: prof=None; flags.append('unsupported profile: '+str(exc))
            if row.get('Status') not in PASS_V2: flags.append('status')
            if row.get('ContextSize')!=CONTEXT or row.get('PromptTokens')!=REFERENCE_PROMPT or row.get('PromptSHA256')!=REFERENCE_HASH or row.get('CompletionTokens')!=192: flags.append('incomparable prompt/completion')
            pp,tg=row.get('PrefillTokensPerSec'),row.get('DecodeTokensPerSec')
            if not all(number(x) and x>0 for x in (pp,tg)): flags.append('invalid timings')
            if row.get('MemorySafe') is not True: flags.append('memory guard')
            if prof and prof.mtp and row.get('ToolCallStatus')!='PASS': flags.append('MTP smoke')
            case_root='cases/'+cid+'/'
            ev=response_evidence(b.read(b.member(case_root+'response.json')),row)
            meta=b.read(b.member(case_root+'case.json'))
            if row.get('Status')=='PASS' and prof:
                flags+=_metadata_flags(meta,row,prof)
                if not _prompt_matches(b.raw(b.member(case_root+'prompt.txt'))): flags.append('missing or mismatched raw performance prompt')
                if ev['status']!='verified_cold_response': flags.append('missing or unverified raw response')
                if prof.mtp and not _mtp_smoke_ok(b.read(b.member(case_root+'mtp-tool-smoke-response.json'))): flags.append('missing or invalid raw MTP tool smoke')
            if ev['status']=='unverified_raw_response': flags += ['raw: '+x for x in ev['flags']]
            # Missing raw evidence for historical reused baseline rows is explicitly
            # allowed only for screening; final acceptance measures reference anew.
            result.append(dict(id=cid,profile=prof.as_dict() if prof else None,profile_key=prof.key if prof else None,
                               prefill=pp,decode=tg,status=row.get('Status'),reasons=flags,
                               memory={'min_ram_gib':row.get('MinFreeRAM_GB'),'min_vram_mib':row.get('MinGPUFree_MiB'),'samples':row.get('TelemetrySamples')},
                               evidence=ev,metadata_present=bool(meta),quality=row.get('QualityStatus')))
        content_hash,manifest=b.fingerprint()
        return dict(schema=SCHEMA,historical_state=run_status,source=str(path),source_sha256=b.archive_sha or content_hash,
                    source_hash_kind='zip_bytes' if b.archive_sha else 'consumed_member_manifest',source_content_sha256=content_hash,
                    source_evidence_manifest=manifest,context=CONTEXT,rows=result,
                    note='Historical screening only. Hashes establish internal consistency, not authenticity. No raw proof means no acceptance; no v2 case is rerun merely because its result is negative.')

def estimate(row, mode='mixed'):
    p,d=row['prefill'],row['decode']
    # Transparent priorities, not a measured warm agent score.
    if mode=='cold': return REFERENCE_PROMPT/p+1024/d
    if mode=='decode': return 4096/d
    if mode=='mixed': return REFERENCE_PROMPT/p+4096/d
    raise ValueError('unknown ranking mode')


def select_historical(imported, n=2):
    rows=[r for r in imported['rows'] if not r['reasons'] and r['profile'] and not r['profile']['mtp']]
    frontier=[a for a in rows if not any(b['prefill']>=a['prefill'] and b['decode']>=a['decode'] and (b['prefill']>a['prefill'] or b['decode']>a['decode']) for b in rows)]
    selected=[]; keys=set()
    for mode in ('mixed','decode','cold'):
        for r in sorted(frontier,key=lambda r:estimate(r,mode)):
            if r['profile_key'] not in keys:
                selected.append(r); keys.add(r['profile_key']); break
        if len(selected)>=n: break
    return selected[:n]


def screen_plan(imported, budget=8, include_moe=False):
    if not 1<=budget<=24: raise ValueError('budget must be 1..24')
    if imported['historical_state']!='finished': raise ValueError('v2 not finished normally; explicit recovery/import needed')
    selected=select_historical(imported,2)
    if not selected: raise ValueError('no eligible v2 speed rows')
    seen={r['profile_key'] for r in imported['rows'] if r['profile_key']}
    queue=[]; skipped=[]
    def add(p, reason):
        if p.key in seen:
            skipped.append({'profile':p.as_dict(),'reason':'already measured / duplicate'}); return
        seen.add(p.key); queue.append((p,reason))
    # Round-robin across up to two anchors; vary a single field except batch floor for larger ubatch.
    anchors=[Profile(**r['profile']) for r in selected]
    variants=[('ubatch',256),('ubatch',512),('batch',1024),('threads_batch',6),('threads',4),('threads_batch',12),('fit_target',768),('fit_target',1280),('ubatch',1024),('batch',2048),('ubatch',2048)]
    for field,val in variants:
        for p in anchors:
            if getattr(p,field)==val: continue
            if field=='ubatch' and val>p.batch:
                # Separate batch-floor change if possible, otherwise mark coupled change.
                q=p.change(batch=val,ubatch=val)
                reason=f'{p.key}: coupled batch floor and ubatch={val}'
            elif field=='batch' and val<p.ubatch: continue
            else: q=p.change(**{field:val}); reason=f'{p.key}: {field}={val}'
            add(q,reason)
    if include_moe:
        # Only after separate CLI capability check and explicit opt-in; prioritize two modest budgets.
        for p in anchors:
            for size in (256,512):
                q=p.change(moe_cache=size)
                if q.key not in seen:
                    seen.add(q.key); queue.insert(0,(q,f'{p.key}: expert cache {size} MiB (capability/memory gated)'))
    cases=[case(p,'cold',f'screen-{i+1:02d}-{p.key[:10]}',reason=why) for i,(p,why) in enumerate(queue[:budget])]
    if not cases: raise ValueError('nothing novel to screen')
    return plan('screen',cases,{'historical_source':imported['source'],'historical_source_sha256':imported.get('source_sha256'),'historical_source_content_sha256':imported.get('source_content_sha256'),'anchors':selected,'excluded_duplicates':skipped,'deferred_profiles':len(queue)-len(cases),'budget':budget})


def probe_plan(profile=None):
    return plan('probe',[case(profile or Profile(),'probe','api-probe',reason='128K allocation, small API/tokenization/SSE/tool roundtrip; no speed or long-context claim')])

def pilot_plan(profile=None):
    return plan('pilot',[case(profile or Profile(),'warm','pilot-warm',reason='API/template/cache protocol pilot; not final acceptance'),case(profile or Profile(),'tools','pilot-tools',reason='sandboxed tool roundtrip pilot')])


def validate_stage(candidate, *, seed=593, target=123000):
    base=Profile()
    if seed==281: raise ValueError('holdout seed must differ from development seed 281')
    if candidate==base: raise ValueError('candidate identical to reference')
    if candidate.mtp>1: raise ValueError('MTP depth >=2 requires separate manually supervised experiment')
    out=[]
    # Two independent corpora, matched pairs and ABBA order. No holdout-based tuning.
    for index,(p,s,rep) in enumerate([(base,281,0),(candidate,281,0),(candidate,seed,1),(base,seed,1)]):
        role='A' if p==base else 'B'
        out.append(case(p,'warm',f'validate-{index+1}-{role}-warm',seed=s,target=110000,repeat=rep,reason='paired actual multi-turn wall time + quality'))
        out.append(case(p,'quality',f'validate-{index+1}-{role}-near',seed=s,target=target,repeat=rep,reason='paired near-capacity exact answer gate'))
        out.append(case(p,'tools',f'validate-{index+1}-{role}-tools',seed=s,target=110000,repeat=rep,reason='paired restricted code repair/tool protocol'))
    return plan('validate',out,{'baseline':base.as_dict(),'candidate':candidate.as_dict(),'sequence':'A B B A; matched seeds 281 and holdout','note':'two paired runs are evidence, not statistical equivalence; no permanent config changes'})


def mtp_plan(anchor):
    if anchor.mtp: raise ValueError('MTP anchor must be OFF')
    return plan('mtp',[case(anchor,'warm','mtp-off',reason='MTP control on chosen profile'),case(anchor.change(mtp=1),'warm','mtp-1',reason='conservative depth 1; upstream depth >=2 issue'),case(anchor.change(mtp=1),'tools','mtp-1-tools',reason='mandatory actual tool roundtrip')],{'depth_2_3':'deferred; require separate confirmed backend fix and supervision'})
