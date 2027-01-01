#!/bin/bash
# SOAK = this folder, OLD and NEW = two checkouts, built. Old build on a market morning, then the weekend, then the new one.
set -u; cd $SOAK; mkdir -p run home; B=$(ls -d /usr/lib/postgresql/*/bin | tail -1)
gcc -O2 -shared -fPIC -o clockshift.so clockshift.c -ldl -lpthread
env -u LD_PRELOAD python clock.py "2026-12-31T09:28:00"
export SOAK_CLOCK_FILE=$SOAK/clock.bin
$B/initdb -D data -U loadtest -A trust > run/init.log 2>&1
LD_PRELOAD=$SOAK/clockshift.so TZ=America/New_York nohup $B/postgres -D data -p 57441 -c unix_socket_directories='' -c listen_addresses=127.0.0.1 -c max_connections=200 -c shared_buffers=256MB -c log_min_duration_statement=3000 -c log_line_prefix='%m [%p] ' > run/pg.log 2>&1 &
sleep 5; $B/psql -q -h 127.0.0.1 -p 57441 -U loadtest postgres -c "create database soak"
nohup python delayproxy.py 57442 57441 12 > run/proxy.log 2>&1 &
echo "import sys; sys.path.insert(0, '$SOAK/shim')" > $(python -c "import site;print(site.getsitepackages()[0])")/soak.pth
P0=$PATH
up(){ export APP=$1; export PATH=$P0; . ./env.sh; unset PYTHONPATH LOCKTRACE_OUT PAPER_BUILD_ID PAPER_BOOT_ID REDIS_URL; export PORT=5000 NODE_ENV=production ENVIRONMENT=production PAPER_BROKER_ACCOUNT_ID=11111111-soak ALLOW_ANONYMOUS_VIEWER=false CLERK_SECRET_KEY=sk_test_$(printf 'x%.0s' $(seq 40)) CLERK_PUBLISHABLE_KEY=pk_test_$(printf 'example.clerk.accounts.dev$' | base64) PAPER_EMBEDDED_REDIS=true; cd $APP/artifacts/api-server; nohup node dist/production-server.js > $SOAK/run/gateway-$2.log 2>&1 & GW=$!; cd $SOAK; echo "$(now) gateway $2 started $GW"; }
now(){ LD_PRELOAD=$SOAK/clockshift.so TZ=America/New_York date +"%m-%d %H:%M:%S"; }
watch(){ (cd $1/artifacts/api-server/backend; PYTHONPATH=. REDIS_URL=redis://127.0.0.1:6380/0 exec python watch_first_hour.py) > run/watch-$2.err 2>&1 & W=$!; }
rest(){ env -u LD_PRELOAD sleep $1; }
cp watch.py $OLD/artifacts/api-server/backend/watch_first_hour.py; cp watch.py $NEW/artifacts/api-server/backend/watch_first_hour.py
(export APP=$OLD; . ./env.sh; exec python server.py 57080) > run/server.log 2>&1 &
sleep 3
(export APP=$OLD; . ./env.sh; cd $BE; python -m alembic upgrade head > $SOAK/run/alembic.log 2>&1; python $SOAK/setup.py 2>&1 | tail -6 | cut -c1-600)
up $OLD old; rest 20; watch $OLD old
ok=; for i in $(seq 1 36); do rest 10; grep -q '"account": \[' run/watch.jsonl 2>/dev/null && grep -q '"worker_alive": true' run/watch.jsonl && { ok=1; break; }; done
echo "$(now) up after $((i*10+20)) s"; tail -2 run/watch.jsonl | cut -c1-1500
[ -n "$ok" ] || { echo "NOT UP"; tail -5 run/alembic.log; tail -20 run/watch-old.err; tail -5 run/server.log; tail -c 6000 run/gateway-old.log; kill -9 $GW; pkill -9 -f celery_app; exit 1; }
for i in $(seq 1 ${MORNING:-9}); do rest 240; now; tail -1 run/watch.jsonl | cut -c1-500; done
python bulk.py 2>&1 | tee run/bulk.txt
env -u LD_PRELOAD python clock.py "2027-01-03T09:20:00"; echo "$(now) weekend"
for i in 1 2 3 4 5 6 7; do rest 240; now; tail -1 run/watch.jsonl | cut -c1-700; done
kill $W; echo "$(now) stopping the old build"; kill -TERM $GW; for i in $(seq 1 60); do kill -0 $GW 2>/dev/null || break; rest 1; done; kill -9 $GW 2>/dev/null; echo "$(now) old build gone; left: $(pgrep -fc 'celery|uvicorn|run_stock|run_beat')"; pkill -9 -f 'celery_app|uvicorn|run_stock|run_beat|redis-server'; rest 45
up $NEW new; watch $NEW new
for i in $(seq 1 17); do rest 240; now; tail -1 run/watch.jsonl | cut -c1-900; done
if [ -n "${NEXT:-}" ]; then
cp watch.py $NEXT/artifacts/api-server/backend/watch_first_hour.py
kill $W; echo "$(now) stopping for the third build"; kill -TERM $GW; for i in $(seq 1 60); do kill -0 $GW 2>/dev/null || break; rest 1; done; kill -9 $GW 2>/dev/null; pkill -9 -f 'celery_app|uvicorn|run_stock|run_beat|redis-server'; rest 45
up $NEXT next; watch $NEXT next
for i in $(seq 1 16); do rest 240; now; tail -1 run/watch.jsonl | cut -c1-900; done; fi
kill -TERM $GW; rest 20
Q="$B/psql -h 127.0.0.1 -p 57441 -U loadtest soak -Atc"
$Q "select created_at,resolved_at,severity,status,source,title,left(message,400) from notifications where created_at>'2026-12-31' order by created_at" > run/alerts.txt 2>&1
$Q "select created_at,action,status,actor,left(reason,300) from stock_paper_recovery_events where created_at>'2026-12-31' order by id" > run/recovery.txt 2>&1
$Q "select event_type,action,status,count(*),min(created_at),max(created_at),max(left(message,160)) from audit_logs where created_at>'2027-01-03' group by 1,2,3 order by 1,2,3" > run/jobs.txt 2>&1
$Q "select created_at,symbol,side,quantity,coalesce(leg_role,''),status,source from stock_paper_orders order by id" > run/orders.txt 2>&1
gzip -9 run/gateway-*.log; ls -la run; exit 0
