import struct,datetime,zoneinfo,time,sys,os
t=datetime.datetime.fromisoformat(sys.argv[1]).replace(tzinfo=zoneinfo.ZoneInfo("America/New_York")).timestamp()
real=time.clock_gettime(time.CLOCK_REALTIME)
p=os.path.dirname(os.path.abspath(__file__))+"/clock.bin"; new=not os.path.exists(p)
with open(p,"wb" if new else "r+b") as f: f.write(struct.pack("d",t-real))
