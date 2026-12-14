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


class RequestError(ValueError):
    """A malformed or unsupported request that should receive HTTP 400."""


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
    def request_body(self):
        try:
            length=int(self.headers.get('Content-Length',''))
            if length<0 or length>8*1024*1024: raise ValueError('invalid request size')
            value=json.loads(self.rfile.read(length))
        except (ValueError,TypeError,UnicodeDecodeError,json.JSONDecodeError):
            raise RequestError('request body must be valid JSON')
        if not isinstance(value,dict): raise RequestError('request body must be a JSON object')
        return value
    @staticmethod
    def validate_messages(body):
        messages=body.get('messages')
        if not isinstance(messages,list) or not messages: raise RequestError('messages must be a non-empty array')
        for index,message in enumerate(messages):
            if not isinstance(message,dict) or not isinstance(message.get('role'),str) or not message.get('role'):
                raise RequestError(f'messages[{index}].role must be a non-empty string')
            content=message.get('content')
            if content is not None and not isinstance(content,str):
                raise RequestError(f'messages[{index}].content must be a string or null')
        if not isinstance(messages[0].get('content'),str): raise RequestError('messages[0].content must be a string')
        return messages
    @staticmethod
    def validate_tools(body):
        tools=body.get('tools',[])
        if not isinstance(tools,list): raise RequestError('tools must be an array')
        for index,tool in enumerate(tools):
            function=tool.get('function') if isinstance(tool,dict) else None
            if (not isinstance(tool,dict) or tool.get('type')!='function' or not isinstance(function,dict)
                    or not isinstance(function.get('name'),str) or not function.get('name')
                    or ('parameters' in function and not isinstance(function['parameters'],dict))):
                raise RequestError(f'tools[{index}] must be a supported function tool')
        return tools
    @staticmethod
    def validate_quality_case(messages,body):
        start='BEGIN REGISTRY\n'; end='\nEND REGISTRY'
        first=messages[0]['content']
        last=messages[-1].get('content') or ''
        conversation='\n'.join(message.get('content') or '' for message in messages)
        if start not in first:
            raise RequestError('unsupported text request: expected a supported smoke, tool, performance, or Quality Lab scenario')
        registry_and_suffix=first.split(start,1)[1]
        if end not in registry_and_suffix or 'END REGISTRY' not in conversation:
            raise RequestError('Quality Lab request must contain a complete BEGIN REGISTRY / END REGISTRY block')
        registry=registry_and_suffix.split(end,1)[0]
        records=registry.count('\n')+1 if registry else 0
        if records<300: raise RequestError('Quality Lab registry must contain at least 300 records')
        if records>100000: raise RequestError('Quality Lab registry exceeds the 100000-record mock limit')
        seed=body.get('seed')
        if isinstance(seed,bool) or not isinstance(seed,int):
            raise RequestError('Quality Lab request requires an integer seed')
        try:
            _,oracle=build(seed,records)
        except (ValueError,TypeError,OverflowError) as exc:
            raise RequestError(f'unsupported Quality Lab seed or registry: {exc}')
        suffix=last.split('END REGISTRY\n',1)[-1]
        keys=[key for key in oracle['expected'] if re.search(r'(?m)^'+re.escape(key)+r':',suffix)]
        return oracle,keys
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
        if self.path not in ('/apply-template','/tokenize','/slots/0?action=erase','/v1/chat/completions'):
            return self.reply({'error':{'message':'unsupported endpoint','type':'invalid_request_error'}},404)
        try:
            body=self.request_body()
            if self.path=='/apply-template':
                self.validate_messages(body)
                return self.reply({'prompt':template(body)})
            if self.path=='/tokenize':
                if not isinstance(body.get('content'),str): raise RequestError('content must be a string')
                return self.reply({'tokens':tokens(body['content'])})
            if self.path=='/slots/0?action=erase':
                n=len(self.server.previous); self.server.previous=[]; return self.reply({'id_slot':0,'n_erased':n})
            messages=self.validate_messages(body)
            if not isinstance(body.get('cache_prompt'),bool): raise RequestError('cache_prompt must be a boolean')
            tools=self.validate_tools(body)
            first=messages[0]['content']; last=messages[-1].get('content') or ''
            scenario=''
            oracle=None; quality_keys=[]
            if first=='Reply with OK.': scenario='smoke'
            elif 'Analyze these modules and propose ten architectural improvements' in first: scenario='performance'
            elif 'FINAL_LONG_DECODE:' in last: scenario='long-decode'
            elif tools: scenario='tools'
            else:
                scenario='quality'
                oracle,quality_keys=self.validate_quality_case(messages,body)
            ts=tokens(template(body)); n=len(ts)
            cache=common_prefix(self.server.previous,ts) if body['cache_prompt'] else 0
        except RequestError as exc:
            return self.reply({'error':{'message':str(exc),'type':'invalid_request_error'}},400)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            return self.reply({'error':{'message':'mock backend failed to validate the request','type':'server_error'}},500)
        # Do not mutate cache/backend state until the complete supported scenario
        # structure has been checked and any deterministic Quality Lab oracle built.
        self.server.previous=ts
        calls=[]; finish='stop'; completion=16; text=''
        if scenario=='smoke': text='OK'; completion=1
        elif scenario=='performance': text='Synthetic response'; completion=192; finish='length'
        elif scenario=='long-decode': text='Synthetic long decode'; completion=1536; finish='length'
        elif scenario=='tools':
            nt=len([m for m in messages if m['role']=='tool'])
            if nt==0: calls=[tc(0,'read_file',{'path':'src/policy.py'}),tc(1,'read_file',{'path':'docs/contract.md'})]; calls[1]['id']='call-doc'
            elif nt==2: calls=[tc(0,'replace_return',{'path':'src/policy.py','old_expression':BUG,'new_expression':POLICY})]
            elif nt==3: calls=[tc(0,'run_tests',{})]
            else: text='{"status":"fixed"}'
            if calls: finish='tool_calls'
        else:
            # Test double deliberately uses deterministic oracle, not model inference.
            text=json.dumps({key:oracle['expected'][key] for key in quality_keys})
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
        events += [{'choices':[{'index':0,'delta':{},'finish_reason':finish}]},{'choices':[],'usage':{'prompt_tokens':n,'completion_tokens':completion,'total_tokens':n+completion,'prompt_tokens_details':{'cached_tokens':cache}},'timings':{'cache_n':cache,'prompt_n':n-cache,'predicted_n':completion,'prompt_ms':1000*max(1,n-cache)/120,'predicted_ms':1000*completion/17,'prompt_per_second':120,'predicted_per_second':17}}]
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
