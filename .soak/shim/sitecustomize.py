"""Every outside HTTP request goes to the local fake server; nothing leaves this machine."""
import os
PORT=os.environ.get("SOAK_FAKE_PORT")
if PORT:
    BASE=f"http://127.0.0.1:{PORT}/"
    def local(url):
        s=str(url)
        if s.startswith(("http://127.0.0.1","http://localhost")): return s
        return BASE+s.split("://",1)[1]
    import sys, importlib.abc, importlib.util
    def patch_httpx(m):
        for name in("HTTPTransport","AsyncHTTPTransport"):
            t=getattr(m,name); f=t.handle_request if name=="HTTPTransport" else t.handle_async_request
            def g(self,request,_f=f): request.url=m.URL(local(request.url)); request.headers["host"]=f"127.0.0.1:{PORT}"; return _f(self,request)
            setattr(t,"handle_request" if name=="HTTPTransport" else "handle_async_request",g)
    def patch_requests(m):
        f=m.HTTPAdapter.send
        def send(self,request,**k): request.url=local(request.url); k["proxies"]={}; return f(self,request,**k)
        m.HTTPAdapter.send=send
    def patch_urllib(m):
        f=m.OpenerDirector.open
        def open_(self,full,data=None,*a,**k):
            r=full if isinstance(full,m.Request) else m.Request(full); n=m.Request(local(r.full_url),data=r.data,headers=dict(r.header_items()),method=r.get_method()); return f(self,n,data,*a,**k)
        m.OpenerDirector.open=open_
    def patch_session(m):
        if os.environ.get("LOCKTRACE_OUT"):
            import locktrace; locktrace.install(m.engine)
    HOOK={"app.db.session":patch_session,"httpx":patch_httpx,"requests.adapters":patch_requests,"urllib.request":patch_urllib}
    class F(importlib.abc.MetaPathFinder):
        busy=set()
        def find_spec(self,name,path,target=None):
            if name not in HOOK or name in self.busy: return None
            self.busy.add(name)
            try: spec=importlib.util.find_spec(name)
            finally: self.busy.discard(name)
            ex=spec.loader.exec_module
            def run(m): ex(m); HOOK[name](m)
            spec.loader.exec_module=run; return spec
    for n in list(HOOK):
        if n in sys.modules: HOOK[n](sys.modules[n])
    sys.meta_path.insert(0,F())
