"""Temporary: run the whole suite in one process in a seeded random order."""
import json, os, random
from pathlib import Path
SEED, MODE = int(os.environ.get("RAND_SEED", "0")), os.environ.get("RAND_MODE", "files")

def pytest_collection_modifyitems(config, items):
    if os.environ.get("RAND_ORDER"):
        want = {n: i for i, n in enumerate(Path(os.environ["RAND_ORDER"]).read_text().splitlines())}
        items[:] = sorted((i for i in items if i.nodeid in want), key=lambda i: want[i.nodeid]); return
    r = random.Random(SEED)
    if MODE == "all": r.shuffle(items)
    else:
        by = {}
        for i in items: by.setdefault(i.fspath, []).append(i)
        files = list(by); r.shuffle(files)
        for f in files: r.shuffle(by[f])
        items[:] = [i for f in files for i in by[f]]
    Path(os.environ["RAND_OUT"]).write_text("\n".join(i.nodeid for i in items))
