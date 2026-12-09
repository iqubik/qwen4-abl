"""Deterministic cross-file repair fixture. Model-supplied expressions are interpreted, never executed."""
from __future__ import annotations
import ast, itertools, json
from quality_lab import strict_json, answer_object_diagnostics

NAMES=('ready','signed','require_signature','used','incoming','quota')
BUG='ready and signed and used + incoming < quota'
POLICY='ready and (signed or not require_signature) and used >= 0 and incoming >= 0 and quota >= 0 and used + incoming <= quota'
SOURCE='def eligible(ready, signed, require_signature, used, incoming, quota):\n    return '+BUG+'\n'
DOC='''# Release eligibility contract
A release can publish only if ready is true. When require_signature is true, signed must be true; otherwise a signature is optional. used, incoming and quota must each be nonnegative. Capacity is inclusive: used plus incoming may equal quota. These constraints all apply; there is no override. The function must return a Boolean. Keep the existing signature and change only the return expression.'''
PUBLIC=[((True,True,True,4,6,10),True),((True,False,False,1,1,10),True),((False,True,False,0,0,10),False),((True,True,False,-1,1,10),False),((True,False,True,0,0,10),False)]


def expected(args):
    ready,signed,required,used,incoming,quota=args
    return ready and (signed or not required) and min(used,incoming,quota)>=0 and used+incoming<=quota

# Hidden tests are not placed in the prompt or emitted by run_tests.
HIDDEN=[(x,expected(x)) for x in itertools.product((False,True),(False,True),(False,True),(-1,0,1,4,10),(-1,0,1,6,10),(-1,0,1,10,20))]


def parse_expr(expr):
    if not isinstance(expr,str) or not 1<=len(expr)<=512 or '\n' in expr or '\r' in expr: raise ValueError('expression length/line')
    tree=ast.parse(expr,mode='eval')
    allowed=(ast.Expression,ast.BoolOp,ast.And,ast.Or,ast.UnaryOp,ast.Not,ast.USub,ast.UAdd,ast.Compare,ast.Lt,ast.LtE,ast.Gt,ast.GtE,ast.Eq,ast.NotEq,ast.BinOp,ast.Add,ast.Sub,ast.Name,ast.Load,ast.Constant)
    nodes=list(ast.walk(tree))
    if len(nodes)>100: raise ValueError('expression too complex')
    for node in nodes:
        if not isinstance(node,allowed): raise ValueError('unsupported syntax '+type(node).__name__)
        if isinstance(node,ast.Name) and node.id not in NAMES: raise ValueError('unknown variable')
        if isinstance(node,ast.Constant) and (type(node.value) not in (int,bool) or abs(node.value)>1000000): raise ValueError('invalid constant')
    return tree.body


def interpret(node, env):
    f=lambda n: interpret(n,env)
    if isinstance(node,ast.Constant): return node.value
    if isinstance(node,ast.Name): return env[node.id]
    if isinstance(node,ast.BoolOp):
        vals=node.values
        val=f(vals[0])
        for n in vals[1:]:
            if isinstance(node.op,ast.And) and not val or isinstance(node.op,ast.Or) and val: return val
            val=f(n)
        return val
    if isinstance(node,ast.UnaryOp):
        v=f(node.operand)
        if isinstance(node.op,ast.Not): return not v
        return -v if isinstance(node.op,ast.USub) else +v
    if isinstance(node,ast.BinOp):
        a,b=f(node.left),f(node.right); return a+b if isinstance(node.op,ast.Add) else a-b
    if isinstance(node,ast.Compare):
        a=f(node.left)
        for op,n in zip(node.ops,node.comparators):
            b=f(n)
            if isinstance(op,ast.Lt): ok=a<b
            elif isinstance(op,ast.LtE): ok=a<=b
            elif isinstance(op,ast.Gt): ok=a>b
            elif isinstance(op,ast.GtE): ok=a>=b
            elif isinstance(op,ast.Eq): ok=a==b
            else: ok=a!=b
            if not ok: return False
            a=b
        return True
    raise ValueError('unsupported AST')


def check(expr,cases):
    tree=parse_expr(expr); failures=[]
    for args,want in cases:
        got=interpret(tree,dict(zip(NAMES,args)))
        if type(got) is not bool or got!=want: failures.append({'args':list(args),'expected':want,'actual':got})
    return {'passed':len(cases)-len(failures),'total':len(cases),'failures':failures}


def function(name,desc,props,required):
    return {'type':'function','function':{'name':name,'description':desc,'parameters':{'type':'object','properties':props,'required':required,'additionalProperties':False}}}

TOOLS=[function('read_file','Read an allowlisted fixture file.',{'path':{'type':'string'}},['path']),
       function('replace_return','Replace only the return expression in src/policy.py, no other statements.',{'path':{'type':'string'},'old_expression':{'type':'string'},'new_expression':{'type':'string'}},['path','old_expression','new_expression']),
       function('run_tests','Run public deterministic tests in the fixture (no shell).',{},[])]

class Fixture:
    def __init__(self):
        self.expr=BUG; self.reads=set(); self.calls=[]; self.revision=0; self.tested_revision=-1; self.ids=set(); self.invalid=0
    def invoke(self,call):
        name=None; cid=call.get('id'); args=None
        try:
            if not isinstance(cid,str) or not cid or cid in self.ids: raise ValueError('invalid/repeated tool call ID')
            self.ids.add(cid)
            if call.get('type')!='function': raise ValueError('invalid call type')
            name=call['function']['name']; raw=call['function']['arguments']
            if not isinstance(raw,str) or len(raw)>4096: raise ValueError('invalid tool arguments')
            args=strict_json(raw)
            if not isinstance(args,dict): raise ValueError('arguments must be object')
            if name=='read_file' and set(args)=={'path'}:
                path=args['path']
                files={'src/policy.py':SOURCE.replace(BUG,self.expr),'docs/contract.md':DOC,'tests/public.json':json.dumps(PUBLIC)}
                if path not in files: raise ValueError('path is outside fixture or does not exist')
                self.reads.add(path); result={'ok':True,'path':path,'content':files[path]}
            elif name=='replace_return' and set(args)=={'path','old_expression','new_expression'}:
                if args['path']!='src/policy.py' or args['old_expression']!=self.expr: raise ValueError('path or expected old expression mismatch')
                if not {'src/policy.py','docs/contract.md'}<=self.reads: raise ValueError('read source and contract first')
                new=args['new_expression']; parse_expr(new)
                if new==self.expr: raise ValueError('no-op edit')
                self.expr=new; self.revision+=1; result={'ok':True,'revision':self.revision}
            elif name=='run_tests' and not args:
                result={'ok':True,**check(self.expr,PUBLIC)}; self.tested_revision=self.revision
            else: raise ValueError('unknown tool or invalid argument schema')
        except (ValueError,TypeError,KeyError,SyntaxError) as e:
            self.invalid+=1; result={'ok':False,'error':str(e)}
        self.calls.append({'id':cid,'tool':name,'arguments':args,'result':result})
        return result
    def finish(self,text):
        fmt,obj,_=answer_object_diagnostics(text)
        final=fmt=='strict_json' and obj=={'status':'fixed'}
        pub=check(self.expr,PUBLIC); hidden=check(self.expr,HIDDEN)
        repair_ok=self.revision>0 and self.tested_revision==self.revision and {'src/policy.py','docs/contract.md'}<=self.reads and not pub['failures'] and not hidden['failures']
        passed=final and repair_ok
        return {'passed':passed,'final_json':final,'repair_passed':repair_ok,
                'final_answer_format':fmt,'final_answer_semantic_exact':(obj=={'status':'fixed'} if obj is not None else None),
                'revision':self.revision,'tested_final_revision':self.tested_revision==self.revision,'read_paths':sorted(self.reads),
                'public':{k:v for k,v in pub.items() if k!='failures'},'hidden':{k:v for k,v in hidden.items() if k!='failures'},'invalid_calls':self.invalid,'expression':self.expr,'calls':self.calls}

TASK='''A regression in the release eligibility function causes incorrect boundary and signature decisions. Use tools to read src/policy.py and docs/contract.md, fix only the return expression, and run tests after the final edit. Tool results are authoritative. Do not execute shell commands. After all tests pass, return exactly {"status":"fixed"}.'''
