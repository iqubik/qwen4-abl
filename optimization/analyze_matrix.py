#!/usr/bin/env python3
"""Offline screening of v2 performance rows; ranking aid, not acceptance."""
import argparse
import json
import math
from pathlib import Path

PROMPT = 109421
PROMPT_HASH = '8f89421bf5f42e16236bd5e49e3b88aeea93acc001610ead00b36eafb6444cb3'
BASE_PP, BASE_TG = 120.173287638116, 17.0012288951106


def screen(rows):
    out=[]
    for r in rows:
        if r.get('TestType') not in ('performance','baseline'): continue
        reasons=[]
        if r.get('Status') not in ('PASS','REUSED_EXISTING','REUSED_PRIOR_MATRIX','REUSED_BASELINE','BASELINE'): reasons.append('status')
        if r.get('ContextSize')!=131072: reasons.append('context')
        if r.get('PromptTokens')!=PROMPT or r.get('PromptSHA256')!=PROMPT_HASH: reasons.append('prompt')
        if r.get('CompletionTokens')!=192: reasons.append('completion length')
        p,d=r.get('PrefillTokensPerSec'),r.get('DecodeTokensPerSec')
        if not all(isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(x) and x>0 for x in (p,d)): reasons.append('timing')
        if r.get('MemorySafe') is not True: reasons.append('memory safe not established')
        if r.get('MTP') and r.get('ToolCallStatus')!='PASS': reasons.append('MTP tool smoke')
        item={'case':r.get('CaseId'),'prefill':p,'decode':d,'screen_reasons':reasons,'quality_status':r.get('QualityStatus'),'memory_evidence':('sampled' if (r.get('TelemetrySamples') or 0)>0 else 'snapshot_or_unknown'),'cache_reuse_evidence':'inspect original response','times':{},'mtp':r.get('MTP'),'kv':[r.get('CacheK'),r.get('CacheV')]}
        if not reasons:
            for n in (192,1024,4096,8192):
                t=PROMPT/p+n/d; b=PROMPT/BASE_PP+n/BASE_TG
                item['times'][f'cold_{n}']={'seconds':round(t,2),'baseline_seconds':round(b,2),'time_saved_percent':round((1-t/b)*100,2)}
            # Decode-only lower bound for warm continuation at measured depth. No measured cache reuse implied.
            item['decode_only_1024_seconds_estimate']=round(1024/d,2)
        out.append(item)
    eligible=[r for r in out if not r['screen_reasons']]
    frontier=[a['case'] for a in eligible if not any((b['prefill']>=a['prefill'] and b['decode']>=a['decode'] and (b['prefill']>a['prefill'] or b['decode']>a['decode'])) for b in eligible)]
    return {'context_size':131072,'prompt_tokens':PROMPT,'note':'Historical single-run screening only; not an acceptance decision. Estimates extrapolate decode rate; cache and quality not established. Verify original evidence, provenance, and backend path separately.','pareto_speed_candidates':frontier,'rows':out}


def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('input',type=Path); p.add_argument('--out',type=Path); a=p.parse_args()
    v=json.loads(a.input.read_text(encoding='utf-8-sig'))
    rows=v.get('Results') if isinstance(v,dict) and 'Results' in v else v
    if not isinstance(rows,list): rows=[rows]
    if (isinstance(v,dict) and str(v.get('SchemaVersion','')).endswith('-v3') or
            any(isinstance(row,dict) and row.get('TestType')=='control' for row in rows)):
        p.error('This command compares historical v2 data only. Use the same-run v3 matrix report for current results.')
    result=screen(rows); text=json.dumps(result,ensure_ascii=False,indent=2)
    if a.out:
        try:
            with a.out.open('x',encoding='utf-8',newline='\n') as handle: handle.write(text+'\n')
        except FileExistsError:
            p.error('Output already exists; choose a fresh report path.')
    print(text)
if __name__=='__main__': main()
