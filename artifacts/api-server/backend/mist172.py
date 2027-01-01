"""One deliberate mistake at a time. usage: dm.py module funcs(comma) testfiles(comma) out shard/of"""
import ast,sys,os,json,time,importlib,types,copy,io,contextlib,signal
file,out,shard=sys.argv[1:4]; plan=json.load(open('plan172.json'))[file]; tests=plan['tests']; only=set(plan['lines']); mod=file[:-3].replace('/','.'); k,n=map(int,shard.split('/'))
import pytest
M=importlib.import_module(mod); src=open(M.__file__).read(); tree=ast.parse(src); lines=src.splitlines()
CMP={ast.Lt:ast.LtE,ast.LtE:ast.Lt,ast.Gt:ast.GtE,ast.GtE:ast.Gt,ast.Eq:ast.NotEq,ast.NotEq:ast.Eq,ast.In:ast.NotIn,ast.NotIn:ast.In,ast.Is:ast.IsNot,ast.IsNot:ast.Is}
FLIP={ast.Lt:ast.Gt,ast.LtE:ast.GtE,ast.Gt:ast.Lt,ast.GtE:ast.LtE}
BIN={ast.Add:ast.Sub,ast.Sub:ast.Add,ast.Mult:ast.Div,ast.Div:ast.Mult,ast.FloorDiv:ast.Mult}
def sites(f):
    """(description, mutate(node)) addressed by walk index, so a deepcopy can be changed."""
    res=[]
    for i,nd in enumerate(ast.walk(f)):
        ln=getattr(nd,'lineno',f.lineno)
        if isinstance(nd,ast.Compare):
            for j,op in enumerate(nd.ops):
                for T in (CMP,FLIP):
                    if type(op) in T: res.append((i,ln,f'{type(op).__name__}->{T[type(op)].__name__}',lambda x,j=j,c=T[type(op)]: x.ops.__setitem__(j,c())))
        elif isinstance(nd,ast.BoolOp): res.append((i,ln,'and<->or',lambda x: setattr(x,'op',ast.Or() if isinstance(x.op,ast.And) else ast.And())))
        elif isinstance(nd,ast.BinOp) and type(nd.op) in BIN and not any(isinstance(s,ast.Constant) and isinstance(s.value,str) or isinstance(s,ast.JoinedStr) for s in(nd.left,nd.right)):
            res.append((i,ln,f'{type(nd.op).__name__}->{BIN[type(nd.op)].__name__}',lambda x: setattr(x,'op',BIN[type(x.op)]())))
        elif isinstance(nd,ast.UnaryOp) and isinstance(nd.op,ast.Not): res.append((i,ln,'drop not',lambda x: setattr(x,'op',ast.Not()) or setattr(x,'operand',ast.UnaryOp(ast.Not(),x.operand))))
        elif isinstance(nd,ast.UnaryOp) and isinstance(nd.op,ast.USub): res.append((i,ln,'drop minus',lambda x: setattr(x,'op',ast.UAdd())))
        elif isinstance(nd,ast.Constant) and isinstance(nd.value,bool): res.append((i,ln,f'{nd.value}->{not nd.value}',lambda x: setattr(x,'value',not x.value)))
        elif isinstance(nd,ast.Constant) and isinstance(nd.value,(int,float)): res.append((i,ln,f'{nd.value}->{nd.value+1}',lambda x: setattr(x,'value',x.value+1)))
        elif isinstance(nd,ast.IfExp): res.append((i,ln,'swap if/else',lambda x: (lambda a,b:(setattr(x,'body',b),setattr(x,'orelse',a)))(x.body,x.orelse)))
        elif isinstance(nd,(ast.Continue,ast.Break)): res.append((i,ln,'continue/break->pass','PASS'))
        elif isinstance(nd,ast.Expr) and isinstance(nd.value,ast.Call): res.append((i,ln,'drop call',lambda x: setattr(x,'value',ast.Constant(None))))
        elif isinstance(nd,ast.Call) and isinstance(nd.func,ast.Name) and nd.func.id in('min','max','any','all'): res.append((i,ln,nd.func.id+' swapped',lambda x: setattr(x.func,'id',{'min':'max','max':'min','any':'all','all':'any'}[x.func.id])))
    return res
def pass_out(f,idx):
    t=list(ast.walk(f))[idx]
    for nd in ast.walk(f):
        for fl in('body','orelse'):
            b=getattr(nd,fl,None)
            if isinstance(b,list) and t in b: b[b.index(t)]=ast.copy_location(ast.Pass(),t)
def code(f):
    m=ast.Module([f],[]); ast.fix_missing_locations(m); c=compile(m,M.__file__,'exec',flags=__import__('__future__').annotations.compiler_flag)
    return next(x for x in c.co_consts if isinstance(x,types.CodeType) and x.co_name==f.name)
jobs=[]
for f in tree.body:
    if isinstance(f,ast.FunctionDef):
        for s in sites(f):
            if s[1] in only: jobs.append((f,s))
args=['-q','-x','-p','no:cacheprovider','--no-header','-W','ignore']
def run(limit):
    r,w=os.pipe(); pid=os.fork()
    if pid==0:
        os.close(r); dn=os.open(os.devnull,os.O_WRONLY); o=os.dup(1); os.dup2(dn,1); os.dup2(dn,2)
        class P:
            bad=''
            def pytest_runtest_logreport(s,report):
                if report.failed and not s.bad: s.bad=report.nodeid
        p=P()
        try: rc=int(pytest.main(args+tests,plugins=[p]))
        except BaseException as e: rc=99; p.bad=repr(e)[:80]
        os.write(w,json.dumps([rc,p.bad]).encode()[:900]); os._exit(0)
    os.close(w); t0=time.time(); import select
    ok,_,_=select.select([r],[],[],limit)
    data=os.read(r,1000) if ok else b''
    if not data: 
        try: os.kill(pid,9)
        except ProcessLookupError: pass
    os.waitpid(pid,0); os.close(r); return json.loads(data) if data else [98,'timeout or crash']
# warm: import the test modules once in the parent
import app.main
for t in tests: importlib.import_module(t[:-3].replace('/','.'))
if not [1 for q in range(len(jobs)) if q%n==k]: print('nothing here'); sys.exit()
while True:
    t0=time.time(); rc=run(600); base=time.time()-t0; print(file,'clean run',rc,round(base,1),'s;',len(jobs),'mistakes',flush=True)
    if rc[0]==0: break
    bad=[t for t in tests if t.split('/')[-1] in rc[1]]; assert bad,rc; tests.remove(bad[0]); print('left out',bad[0])
import gc
def funcs_of(name): return [o for o in gc.get_objects() if isinstance(o,types.FunctionType) and o.__code__.co_name==name and o.__code__.co_filename==M.__file__ and o.__qualname__==name]
done=set()
if os.path.exists(out): done={(d['f'],d['i'],d['what']) for d in map(json.loads,open(out))}
for q,(f,(i,ln,what,fn)) in enumerate(jobs):
    if q%n!=k or (f.name,i,what) in done: continue
    g=copy.deepcopy(f); 
    if fn=='PASS': pass_out(g,i)
    else: fn(list(ast.walk(g))[i])
    targets=funcs_of(f.name)
    if not targets: print('no function',f.name); continue
    old=targets[0].__code__
    try: new=code(g)
    except Exception as e: print('skip',f.name,ln,what,e); continue
    for t in targets: t.__code__=new
    rc=run(base*4+20)
    for t in targets: t.__code__=old
    open(out,'a').write(json.dumps(dict(m=file,f=f.name,i=i,line=ln,what=what,rc=rc[0],by=rc[1],text=lines[ln-1].strip()[:170]))+'\n')
print('finished')
