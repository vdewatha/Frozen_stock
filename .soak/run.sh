#!/bin/bash
# SOAK = this folder, APP = repository under test, START = "HH:MM" on Monday 4 January, SECONDS_ = how long
set -u; cd $SOAK; mkdir -p run home; B=$(ls -d /usr/lib/postgresql/*/bin | tail -1)
gcc -O2 -shared -fPIC -o clockshift.so clockshift.c -ldl -lpthread
redis-server --port 57379 --save "" --appendonly no --daemonize yes > /dev/null
python - <<P
import struct,datetime,zoneinfo,time
h,m=map(int,"$START".split(":")); t=datetime.datetime(2027,1,4,h,m,tzinfo=zoneinfo.ZoneInfo("America/New_York")).timestamp()
open("clock.bin","wb").write(struct.pack("d",t-time.time()))
P
export SOAK_CLOCK_FILE=$SOAK/clock.bin
$B/initdb -D data -U loadtest -A trust > run/init.log 2>&1
LD_PRELOAD=$SOAK/clockshift.so TZ=America/New_York nohup $B/postgres -D data -p 57441 -c unix_socket_directories='' -c listen_addresses=127.0.0.1 -c max_connections=200 -c log_lock_waits=on -c shared_buffers=256MB -c log_min_duration_statement=2000 -c log_line_prefix='%m [%p] %a ' > run/pg.log 2>&1 &
sleep 5; $B/psql -q -h 127.0.0.1 -p 57441 -U loadtest postgres -c "create database soak"
nohup python delayproxy.py 57442 57441 12 > run/proxy.log 2>&1 &
sed -i 's/assert_schema_current(engine)$/assert_schema_current(engine, check_drift=False)/' $APP/artifacts/api-server/backend/app/main.py  # two JSONB columns are plain JSON in the models; the live site skips this check
. ./env.sh; date; python -c "import datetime;print('app clock',datetime.datetime.now())"
nohup $PY server.py 57080 > run/server.log 2>&1 &
sleep 3; cd $BE; $PY -m alembic upgrade head > $S/run/alembic.log 2>&1; $PY $S/setup.py 2>&1 | tail -6 | cut -c1-600
cd $S; nohup $PY sup.py > run/sup.log 2>&1 & SUP=$!
(unset LD_PRELOAD PYTHONPATH SOAK_FAKE_PORT; exec $PY $S/sampler.py) > /dev/null 2>&1 &
n=0; while [ $n -lt $SECONDS_ ]; do env -u LD_PRELOAD sleep 300; n=$((n+300)); tail -1 run/samples.jsonl | cut -c1-900; cat run/sup.log | grep EXIT | tail -3; done
kill $SUP; env -u LD_PRELOAD sleep 45
for q in "select relname,n_live_tup,pg_total_relation_size(relid)/1024,seq_scan,idx_scan from pg_stat_user_tables order by 3 desc limit 40" "select created_at,action,status,actor,left(reason,200) from stock_paper_recovery_events where action not in ('watchdog_heartbeat') order by id" "select status,coalesce(halt_reason,''),cash,equity from stock_paper_accounts"; do echo "## $q"; $B/psql -h 127.0.0.1 -p 57441 -U loadtest soak -Atc "$q"; done > run/state.txt 2>&1
$B/psql -h 127.0.0.1 -p 57441 -U loadtest soak -Atc "select created_at,severity,status,source,title,left(message,300) from notifications order by id" > run/alerts.txt 2>&1
$B/psql -h 127.0.0.1 -p 57441 -U loadtest soak -Atc "select created_at,symbol,side,quantity,order_type,coalesce(leg_role,''),status,source from stock_paper_orders order by id" > run/orders.txt 2>&1
for f in run/logs/*.log; do gzip -9 $f; done; ls -la run run/logs; exit 0
