"""List every place that locks a row it already has in memory, without re-reading it."""
import json, os
import locktrace
seen=set()
def install():
    from sqlalchemy import event, inspect
    from sqlalchemy.orm import Session
    @event.listens_for(Session,"do_orm_execute")
    def h(s):
        st=s.statement; fu=getattr(st,"_for_update_arg",None)
        if fu is None or not s.is_select: return
        if s.execution_options.get("populate_existing") or getattr(s.load_options,"_populate_existing",False): return
        ents=[m.class_ for m in s.all_mappers]
        loaded=[o for o in s.session.identity_map.values() if type(o) in ents and not inspect(o).expired]
        if not loaded: return
        w=[x for x in locktrace.where() if not x.startswith("session.")]
        k=(tuple(e.__name__ for e in ents),tuple(w[:3]))
        if k in seen or not w: return
        seen.add(k); open(os.environ["LOCKTRACE_OUT"]+".stale","a").write(json.dumps({"e":[e.__name__ for e in ents],"n":len(loaded),"w":w[:7]})+"\n")
