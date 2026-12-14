"""Loopback llama-server API. Strict evidence, SSE stream assembly and actual template tokenization."""
from __future__ import annotations
import http.client, json, time, threading
from pathlib import Path
from v3_core import *

THINK_OFF={'enable_thinking':False,'reasoning_effort':'off'}

class ProtocolError(RuntimeError): pass

class SSE:
    def __init__(self,expected_model=None):
        self.expected_model=expected_model; self.fingerprint=None
        self.parts=[]; self.reasoning=[]; self.calls={}; self.usage=None; self.timings=None
        self.finish=None; self.id=None; self.done=False; self.first_token=None; self.first_content=None; self.last_elapsed=0
    def feed(self,event,elapsed):
        if self.done: raise ProtocolError('event after DONE')
        if not number(elapsed) or elapsed<self.last_elapsed: raise ProtocolError('invalid SSE event clock')
        self.last_elapsed=elapsed
        if event=='[DONE]': self.done=True; return
        x=json.loads(event)
        if not isinstance(x,dict) or x.get('error'): raise ProtocolError('SSE error: '+str(x.get('error') if isinstance(x,dict) else x))
        if self.expected_model is not None:
            if x.get('model')!=self.expected_model: raise ProtocolError('unexpected or missing SSE model alias')
            fp=x.get('system_fingerprint')
            if not isinstance(fp,str) or not fp or (self.fingerprint is not None and fp!=self.fingerprint): raise ProtocolError('missing or changed SSE backend fingerprint')
            self.fingerprint=fp
            if not isinstance(x.get('id'),str) or not x['id']: raise ProtocolError('missing SSE response ID')
        if x.get('id'):
            if self.id and x['id']!=self.id: raise ProtocolError('response ID changed')
            self.id=x['id']
        choices=x.get('choices',[])
        if not isinstance(choices,list) or len(choices)>1: raise ProtocolError('invalid SSE choice list')
        if self.finish is not None:
            if choices: raise ProtocolError('choice after terminal choice')
            if x.get('usage') is None and x.get('timings') is None:
                raise ProtocolError('non-metadata event after terminal choice')
        for field in ('usage','timings'):
            value=x.get(field)
            if value is not None:
                if not isinstance(value,dict): raise ProtocolError(f'invalid SSE {field}')
                prior=getattr(self,field)
                if prior is not None and canonical(prior)!=canonical(value):
                    raise ProtocolError(f'conflicting SSE {field}')
                setattr(self,field,value)
        for c in choices:
            if not isinstance(c,dict) or type(c.get('index',0)) is not int or c.get('index',0)!=0:
                raise ProtocolError('multiple or invalid choices unsupported')
            d=c.get('delta',{})
            if not isinstance(d,dict): raise ProtocolError('invalid SSE delta')
            if d.get('role') not in (None,'assistant'): raise ProtocolError('unexpected SSE role')
            content=d.get('content'); reason=d.get('reasoning_content'); calls=d.get('tool_calls')
            content='' if content is None else content; reason='' if reason is None else reason
            calls=[] if calls is None else calls
            if not isinstance(content,str) or not isinstance(reason,str): raise ProtocolError('invalid delta text')
            if not isinstance(calls,list) or any(not isinstance(call,dict) for call in calls):
                raise ProtocolError('invalid tool delta list')
            if content or reason or calls:
                if self.first_token is None: self.first_token=elapsed
            if content and self.first_content is None: self.first_content=elapsed
            self.parts.append(content); self.reasoning.append(reason)
            for call in calls:
                i=call.get('index')
                if type(i) is not int or not 0<=i<=15: raise ProtocolError('invalid tool index')
                dst=self.calls.setdefault(i,{'id':'','type':'function','function':{'name':'','arguments':''}})
                if call.get('type') not in (None,'function'): raise ProtocolError('non-function tool')
                identity=call.get('id')
                if identity is not None:
                    if not isinstance(identity,str) or not identity: raise ProtocolError('invalid tool ID')
                    if dst['id'] and dst['id']!=identity: raise ProtocolError('tool ID changed')
                    dst['id']=identity
                f=call.get('function')
                if f is None: f={}
                if not isinstance(f,dict): raise ProtocolError('invalid tool function shape')
                for k in ('name','arguments'):
                    fragment=f.get(k)
                    if fragment is None: fragment=''
                    if not isinstance(fragment,str): raise ProtocolError('non-string tool fragment')
                    dst['function'][k]+=fragment
            if c.get('finish_reason') is not None:
                self.finish=c['finish_reason']
    def result(self,elapsed):
        if not number(elapsed) or elapsed<self.last_elapsed: raise ProtocolError('invalid SSE finish clock')
        if not self.done or self.finish not in ('stop','length','tool_calls'): raise ProtocolError('stream missing terminal event/finish')
        if not isinstance(self.usage,dict) or not isinstance(self.timings,dict): raise ProtocolError('missing final usage/timings')
        m={'role':'assistant','content':''.join(self.parts)}
        if any(self.reasoning): m['reasoning_content']=''.join(self.reasoning)
        if self.calls:
            if sorted(self.calls)!=list(range(len(self.calls))): raise ProtocolError('non-contiguous tool indices')
            m['tool_calls']=[self.calls[i] for i in sorted(self.calls)]
            if len({c['id'] for c in m['tool_calls']})!=len(m['tool_calls']): raise ProtocolError('duplicate tool IDs')
            if self.finish!='tool_calls' or any(not c['id'] or not c['function']['name'] for c in m['tool_calls']): raise ProtocolError('incomplete tool calls')
        elif self.finish=='tool_calls': raise ProtocolError('tool finish without calls')
        return {'id':self.id,'choices':[{'index':0,'message':m,'finish_reason':self.finish}], 'usage':self.usage,'timings':self.timings,
                'client':{'wall_seconds':elapsed,'ttft_seconds':self.first_token,'first_content_seconds':self.first_content,'sse_done':True}}


class Client:
    def __init__(self, port, key='', timeout=3600, abort=None):
        if type(port) is not int or not 1<=port<=65535: raise ValueError('bad loopback port')
        self.port=port; self.key=key; self.timeout=timeout; self.abort=abort
    def conn(self,timeout=None): return http.client.HTTPConnection('127.0.0.1',self.port,timeout=timeout or self.timeout)
    def headers(self):
        h={'Content-Type':'application/json','Accept':'application/json'}
        if self.key: h['Authorization']='Bearer '+self.key
        return h
    def json(self,path,body=None,timeout=30):
        if not path.startswith('/') or path.startswith('//'): raise ValueError('invalid API path')
        c=self.conn(timeout)
        try:
            c.request('GET' if body is None else 'POST',path,body=None if body is None else canonical(body),headers=self.headers())
            r=c.getresponse(); raw=r.read(32*1024*1024+1)
            if len(raw)>32*1024*1024: raise ProtocolError('oversized response')
            if r.status!=200: raise ProtocolError(f'{path} HTTP {r.status}: {raw[:500]!r}')
            return json.loads(raw)
        finally: c.close()
    def mtp_metrics(self):
        c=self.conn(10)
        try:
            c.request('GET','/metrics',headers=self.headers()); r=c.getresponse(); raw=r.read(1024*1024+1)
            if r.status!=200 or len(raw)>1024*1024: raise ProtocolError('MTP metrics endpoint unavailable')
            keys={'llamacpp:spec_decode_num_draft_tokens_total':'draft','llamacpp:spec_decode_num_accepted_tokens_total':'accepted'}
            values={}
            for line in raw.decode('utf-8').splitlines():
                fields=line.split()
                if len(fields)==2 and fields[0] in keys:
                    v=float(fields[1]); name=keys[fields[0]]
                    if not math.isfinite(v) or v<0 or v!=int(v) or name in values: raise ProtocolError('invalid MTP metric')
                    values[name]=int(v)
            if set(values)!={'draft','accepted'}: raise ProtocolError('backend does not expose draft/accepted MTP counters')
            return values
        finally: c.close()
    def slot(self):
        data=self.json('/slots',timeout=10)
        if isinstance(data,dict): data=data.get('slots',data.get('data'))
        if not isinstance(data,list) or len(data)!=1 or not isinstance(data[0],dict): raise ProtocolError('exactly one slot required')
        s=data[0]
        if s.get('id',0)!=0: raise ProtocolError('unexpected slot ID')
        n=s.get('n_ctx',s.get('n_ctx_slot',s.get('context_size')))
        if n!=CONTEXT: raise ProtocolError(f'actual slot context {n!r}, expected {CONTEXT}')
        if type(s.get('is_processing')) is not bool: raise ProtocolError('unknown slot busy state')
        return s
    def idle(self):
        if self.slot()['is_processing']: raise ProtocolError('slot is busy')
    def erase(self):
        self.idle(); response=self.json('/slots/0?action=erase',{},timeout=30); self.idle()
        if not isinstance(response,dict) or response.get('id_slot')!=0 or not integer(response.get('n_erased')) or response['n_erased']<0: raise ProtocolError('invalid slot erase acknowledgement')
        return response
    def tokenize_text(self,formatted):
        tokens=self.json('/tokenize',{'content':formatted,'add_special':True,'parse_special':True,'with_pieces':False},timeout=60).get('tokens')
        if not isinstance(tokens,list) or not tokens or any(type(t) is not int for t in tokens): raise ProtocolError('invalid token IDs')
        return tokens
    def tokenize(self,messages,tools=None):
        args={'messages':messages,'chat_template_kwargs':THINK_OFF}
        if tools: args['tools']=tools
        formatted=self.json('/apply-template',args,timeout=60).get('prompt')
        if not isinstance(formatted,str) or not formatted: raise ProtocolError('missing templated prompt')
        tokens=self.tokenize_text(formatted)
        return {'count':len(tokens),'template_sha256':text_sha(formatted),'token_ids_sha256':digest(tokens),'tokens':tokens,'formatted':formatted}
    def chat(self,body,folder):
        folder=Path(folder); folder.mkdir(parents=True,exist_ok=False)
        atomic_json(folder/'request.json',body)
        start=time.monotonic(); sse=SSE(expected_model=body['model']); c=self.conn(); timer=None; expired=threading.Event()
        def deadline():
            expired.set()
            if self.abort: self.abort()  # only owned process; runner then stops whole experiment
            try: c.close()
            except OSError: pass
        if self.abort:
            timer=threading.Timer(self.timeout,deadline); timer.daemon=True; timer.start()
        try:
            headers=self.headers(); headers['Accept']='text/event-stream'
            c.request('POST','/v1/chat/completions',canonical(body),headers=headers)
            r=c.getresponse()
            if r.status!=200: raise ProtocolError(f'chat HTTP {r.status}: {r.read(4096)!r}')
            if 'text/event-stream' not in r.getheader('Content-Type','').lower(): raise ProtocolError('expected SSE')
            total=0; data=[]
            with (folder/'events.jsonl').open('w',encoding='utf-8',newline='\n') as log:
                while True:
                    raw=r.readline(2*1024*1024+1)
                    if not raw: break
                    total+=len(raw)
                    if len(raw)>2*1024*1024 or total>128*1024*1024: raise ProtocolError('oversized stream')
                    if expired.is_set() or time.monotonic()-start>self.timeout: raise TimeoutError('request deadline')
                    line=raw.decode('utf-8').rstrip('\r\n')
                    if line.startswith('data:'): data.append(line[5:].lstrip(' '))
                    elif not line and data:
                        event='\n'.join(data); data=[]; elapsed=time.monotonic()-start
                        log.write(json.dumps({'elapsed_seconds':elapsed,'data':event},ensure_ascii=False)+'\n'); log.flush()
                        sse.feed(event,elapsed)
                        if sse.done: break
                if data and not sse.done: raise ProtocolError('incomplete SSE frame')
            if expired.is_set(): raise TimeoutError('request deadline')
            result=sse.result(time.monotonic()-start); atomic_json(folder/'response.json',result)
            return result
        finally:
            if timer: timer.cancel(); timer.join()
            c.close()


def chat_body(messages, max_tokens, *, tools=None, cache=False, seed=137):
    if not 1<=max_tokens<=8192: raise ValueError('bad output budget')
    body={'model':ALIAS,'messages':messages,'temperature':0,'seed':seed,'max_tokens':max_tokens,
          'chat_template_kwargs':THINK_OFF,'cache_prompt':cache,'stream':True,'stream_options':{'include_usage':True},'n':1}
    if tools: body.update(tools=tools,tool_choice='auto')
    return body


def counters(response, expected, max_tokens, *, cold=False):
    u=response['usage']; t=response['timings']; p=u.get('prompt_tokens'); out=u.get('completion_tokens')
    cache=t.get('cache_n'); processed=t.get('prompt_n'); predicted=t.get('predicted_n')
    details=u.get('prompt_tokens_details')
    cached_usage=details.get('cached_tokens') if isinstance(details,dict) else None
    errors=[]
    if details is not None and not isinstance(details,dict): errors.append('invalid prompt details')
    if p!=expected: errors.append(f'actual prompt usage {p!r} != tokenized {expected}')
    if not all(integer(x) and x>=0 for x in (p,out,cache,processed,predicted)): errors.append('missing/invalid counters')
    else:
        if cache+processed!=p: errors.append('prompt_n + cache_n != prompt_tokens')
        if predicted!=out: errors.append('predicted_n != completion_tokens')
        if not 1<=out<=max_tokens or p+out>CONTEXT: errors.append('output budget/context overflow')
    if cached_usage is not None and (not integer(cached_usage) or cached_usage<0 or cached_usage!=cache): errors.append('usage/timing cached tokens differ')
    if cold and cache!=0: errors.append('cold request reused tokens')
    if integer(p) and p+max_tokens>CONTEXT: errors.append('requested context overflow')
    if u.get('total_tokens') is not None and integer(p) and integer(out) and (not integer(u['total_tokens']) or u['total_tokens']!=p+out): errors.append('total_tokens mismatch')
    for key in ('prompt_ms','predicted_ms','prompt_per_second','predicted_per_second'):
        if not number(t.get(key)) or t[key]<0: errors.append('invalid '+key)
    # Тайминги клиента сравнимы только на одной шкале монотонных часов.
    client=response['client']; wall=client.get('wall_seconds'); ttft=client.get('ttft_seconds')
    first=client.get('first_content_seconds')
    if not number(wall) or wall<=0: errors.append('invalid wall time')
    if not number(ttft) or ttft<0 or (number(wall) and ttft>wall): errors.append('invalid or missing first token time')
    if first is not None and (not number(first) or first<0 or (number(wall) and first>wall)
                              or (number(ttft) and first<ttft)): errors.append('invalid first content time')
    return dict(valid=not errors,errors=errors,prompt_tokens=p,output_tokens=out,cache_tokens=cache,processed_tokens=processed,
                cache_fraction=(cache/p if integer(p) and p>0 and integer(cache) else None),prefill_tps=t.get('prompt_per_second'),decode_tps=t.get('predicted_per_second'),
                prompt_ms=t.get('prompt_ms'),decode_ms=t.get('predicted_ms'),wall_seconds=response['client']['wall_seconds'],ttft_seconds=response['client'].get('ttft_seconds'),
                first_content_seconds=response['client'].get('first_content_seconds'),finish_reason=response['choices'][0]['finish_reason'])


def common_prefix(a,b):
    for i,(x,y) in enumerate(zip(a,b)):
        if x!=y: return i
    return min(len(a),len(b))
