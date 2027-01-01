"""Adds the hosted database's round-trip delay: each client->server burst waits N ms."""
import asyncio, sys
lp,dp,ms=int(sys.argv[1]),int(sys.argv[2]),float(sys.argv[3])
async def pipe(r,w,d):
    try:
        while (b:=await r.read(262144)):
            if d: await asyncio.sleep(d)
            w.write(b); await w.drain()
    except (ConnectionError,asyncio.CancelledError): pass
    finally:
        try: w.close()
        except Exception: pass
async def h(r,w):
    try: r2,w2=await asyncio.open_connection("127.0.0.1",dp)
    except OSError: w.close(); return
    await asyncio.gather(pipe(r,w2,ms/1000),pipe(r2,w,0))
async def main():
    s=await asyncio.start_server(h,"127.0.0.1",lp,limit=2**20)
    async with s: await s.serve_forever()
asyncio.run(main())
