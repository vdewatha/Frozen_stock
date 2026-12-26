"""Time and peak memory of one full production-style fit.  python run_cost.py <symbols>"""
import json
import resource
import sys
import time

import numpy as np

import run_gate

count = int(sys.argv[1])
run_gate.SYMBOLS = tuple(f"S{i:02d}" for i in range(count))
before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
began = time.time()
run_gate.one((0, 0.0003))
print(json.dumps({"symbols": count, "seconds": round(time.time() - began, 1),
                  "import_mb": round(before / 2 ** 20), "peak_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2 ** 20)}))
