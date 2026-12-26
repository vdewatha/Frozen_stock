#!/bin/sh
# Rebuild every figure in the report (about 10 seconds).  usage: sh run_all.sh CACHE_DIR   (CACHE_DIR holds raw/ and prices/)
# To refresh prices first: python3 fetch_prices.py data CACHE_DIR/prices   (5-minute bars only go back about 60 days)
set -e; cd "$(dirname "$0")"; C="$1"; T=$(mktemp -d); run() { python3 -W ignore "$1.py" data "$C/prices" > "$T/$1" 2>&1; }
python3 build_dataset.py "$C/raw" data
python3 rebuild_trades.py data "$C/raw"
run a1_trades
run a2_decompose & p2=$!; run a3_withheld & p3=$!; run a4_context & p4=$!
wait $p2; wait $p3; wait $p4
run a5_checks
for s in a1_trades a2_decompose a3_withheld a4_context a5_checks; do echo; echo "######## $s"; cat "$T/$s"; done; rm -r "$T"
