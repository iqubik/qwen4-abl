"""TEST ONLY. Fake llama-server process with loopback HTTP/SSE; no model, GPU or Windows claims."""
from __future__ import annotations
import http.server, json, os, re, sys
from pathlib import Path

# This harness imports the Dev1 protocol modules while remaining under testing/.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / 'lab' / 'dev1'))

from v3_core import ALIAS, COMMIT, CONTEXT, REFERENCE_PROMPT
from v3_api import common_prefix
from quality_lab import build
from v3_fixture import BUG,POLICY

FLAGS='--model --alias --host --port --no-webui --jinja --no-context-shift --fit-ctx --api-key-file --slot-save-path --ctx-size --parallel --fit --fit-target --load-mode --lazy-mode --cache-type-k --cache-type-v --flash-attn --batch-size --ubatch-size --threads --threads-batch --spec-type --spec-draft-n-max --moe-cache-mib --verbose --metrics'


def template(body):
    return 'TOOLS:'+json.dumps(body.get('tools',[]),sort_keys=True)+'\n'+''.join(x['role']+':'+(x.get('content') or '')+'\n'+json.dumps(x.get('tool_calls',[]),sort_keys=True)+'\n' for x in body['messages'])+'assistant:'


def tokens(text):
    raw=text.encode(); out=[int.from_bytes(raw[i:i+4],'little') for i in range(0,len(raw),4)]
    if 'Analyze these modules and propose ten architectural improvements' in text: out=out[:REFERENCE_PROMPT]
    return out


def tc(i,name,args): return {'index':i,'id':'call-'+name,'type':'function','function':{'name':name,'arguments':json.dumps(args,separators=(',',':'))}}


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def reply(self,obj,status=200):
        b=json.dumps(obj).encode(); self.send_response(status); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.headers.get('Authorization')!='Bearer '+self.server.key: return self.reply({'error':'auth'},401)
        if self.path=='/health': return self.reply({'status':'ok'})
        if self.path=='/slots': return self.reply([{'id':0,'n_ctx':CONTEXT,'is_processing':False}])
        if self.path=='/v1/models': return self.reply({'data':[{'id':ALIAS}]})
        if self.path=='/metrics':
            b=f'llamacpp:spec_decode_num_draft_tokens_total {self.server.draft}\nllamacpp:spec_decode_num_accepted_tokens_total {self.server.accepted}\n'.encode(); self.send_response(200); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
        self.reply({},404)
    def do_POST(self):
        if self.headers.get('Authorization')!='Bearer '+self.server.key: return self.reply({'error':'auth'},401)
        body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path=='/apply-template': return self.reply({'prompt':template(body)})
        if self.path=='/tokenize': return self.reply({'tokens':tokens(body['content'])})
        if self.path=='/slots/0?action=erase':
            n=len(self.server.previous); self.server.previous=[]; return self.reply({'id_slot':0,'n_erased':n})
        if self.path!='/v1/chat/completions': return self.reply({},404)
        messages=body['messages']; first=messages[0]['content']; last=messages[-1]['content']; ts=tokens(template(body)); n=len(ts)
        cache=common_prefix(self.server.previous,ts) if body['cache_prompt'] else 0; self.server.previous=ts
        calls=[]; finish='stop'; completion=16; text=''
        if first=='Reply with OK.': text='OK'; completion=1
        elif 'Analyze these modules and propose ten architectural improvements' in first: text='Synthetic response'; completion=192; finish='length'
        elif 'FINAL_LONG_DECODE:' in last: text='Synthetic long decode'; completion=1536; finish='length'
        elif body.get('tools'):
            nt=len([m for m in messages if m['role']=='tool'])
            if nt==0: calls=[tc(0,'read_file',{'path':'src/policy.py'}),tc(1,'read_file',{'path':'docs/contract.md'})]; calls[1]['id']='call-doc'
            elif nt==2: calls=[tc(0,'replace_return',{'path':'src/policy.py','old_expression':BUG,'new_expression':POLICY})]
            elif nt==3: calls=[tc(0,'run_tests',{})]
            else: text='{"status":"fixed"}'
            if calls: finish='tool_calls'
        else:
            # Test double deliberately uses deterministic oracle, not model inference.
            records=first.split('BEGIN REGISTRY\n',1)[1].split('\nEND REGISTRY',1)[0].count('\n')+1
            _,oracle=build(body['seed'],records); suffix=last.split('END REGISTRY\n',1)[-1]
            keys=[k for k in oracle['expected'] if re.search(r'(?m)^'+re.escape(k)+r':',suffix)]
            text=json.dumps({k:oracle['expected'][k] for k in keys})
        events=[]
        if calls:
            # Realistic split arguments and multiple tool calls in a single turn.
            initial=[]; final=[]
            for call in calls:
                c=dict(call); f=dict(c['function']); a=f['arguments']; mid=len(a)//2; f['arguments']=a[:mid]; c['function']=f; initial.append(c)
                final.append({'index':c['index'],'function':{'arguments':a[mid:]}})
            events += [{'choices':[{'index':0,'delta':{'tool_calls':initial}}]},{'choices':[{'index':0,'delta':{'tool_calls':final}}]}]
        else: events.append({'choices':[{'index':0,'delta':{'content':text}}]})
        if self.server.mtp: self.server.draft+=completion; self.server.accepted+=max(1,completion//2)
        events += [{'choices':[{'index':0,'delta':{},'finish_reason':finish}]},{'choices':[],'usage':{'prompt_tokens':n,'completion_tokens':completion,'total_tokens':n+completion,'prompt_tokens_details':{'cached_tokens':cache}},'timings':{'cache_n':cache,'prompt_n':n-cache,'predicted_n':completion,'prompt_ms':max(1,n-cache)/120,'predicted_ms':completion/17,'prompt_per_second':120,'predicted_per_second':17}}]
        self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
        for e in events: self.wfile.write(('data: '+json.dumps({'id':'mock','model':ALIAS,'system_fingerprint':'mock-'+COMMIT,**e})+'\n\n').encode()); self.wfile.flush()
        if not (os.environ.get('QWEN_TEST_FAIL_K')==self.server.k and completion==192): self.wfile.write(b'data: [DONE]\n\n'); self.wfile.flush()


def main():
    if '--version' in sys.argv: print('version: 1.1.0-dev (build 1, commit '+COMMIT+') MOCK'); return
    if '--help' in sys.argv: print(FLAGS); return
    arg=lambda flag:sys.argv[sys.argv.index(flag)+1]
    srv=http.server.HTTPServer(('127.0.0.1',int(arg('--port'))),Handler); srv.key=Path(arg('--api-key-file')).read_text(); srv.previous=[]; srv.k=arg('--cache-type-k'); srv.mtp='--spec-type' in sys.argv; srv.draft=0;srv.accepted=0
    srv.serve_forever()

if __name__=='__main__': main()
