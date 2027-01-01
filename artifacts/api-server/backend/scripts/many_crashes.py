"""Crisis scenarios with many seeds, resumable: one JSON line per run. many.py OUT WORKERS HOURS FIRST_SEED LAST_SEED"""
import json, sys, time, os
from concurrent.futures import ProcessPoolExecutor, wait, FIRST_COMPLETED
sys.path.insert(0, os.getcwd()); sys.path.insert(0, os.getcwd() + "/scripts")
from run_crisis_scenarios import _execute, _load_app
if __name__ == "__main__":
    out, workers, hours, first, last = sys.argv[1], int(sys.argv[2]), float(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])
    end = time.time() + hours * 3600
    done = {(r["scenario"], r["seed"]) for r in map(json.loads, open(out))} if os.path.exists(out) else set()
    names = list(json.load(open("app/services/market_simulator/crisis_rules.json"))["scenarios"])
    jobs = iter([(n, s, None) for s in range(first, last + 1) for n in names if (n, s) not in done])
    with ProcessPoolExecutor(workers, max_tasks_per_child=12) as pool, open(out, "a") as f:
        live = {pool.submit(_execute, j) for j in [next(jobs, None) for _ in range(workers)] if j}
        while live:
            got, live = wait(live, return_when=FIRST_COMPLETED)
            for g in got:
                f.write(json.dumps(g.result(), default=str) + "\n"); f.flush()
                j = next(jobs, None) if time.time() < end else None
                if j: live.add(pool.submit(_execute, j))
