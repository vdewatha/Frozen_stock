"""One deliberate mistake at a time in the lines this release changes. usage: mut.py SHARD SHARDS WORKERS OUT"""
import ast, json, os, re, shutil, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue

SHARD, SHARDS, WORKERS, OUT = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
LIMIT = float(os.environ.get("MUT_SECONDS", "15000")); T0 = time.time()
HERE = Path.cwd()
CHANGED = json.load(open("scripts/tmpmut/changed.json"))  # {file: [lines]}
SECONDS = {}
for k, v in json.load(open("tests/.test_durations")).items():
    f = k.split("::")[0].split("backend/")[-1]; SECONDS[f] = SECONDS.get(f, 0) + v
SWAP = {"<": "<=", "<=": "<", ">": ">=", ">=": ">", "==": "!=", "!=": "==", "in": "not in", "not in": "in", "is": "is not",
        "is not": "is", "and": "or", "or": "and", "+": "-", "-": "+", "*": "/", "/": "*", "|": "&", "&": "|"}


def mutants(path, lines):
    src = (HERE / path).read_text(); raw = src.encode().splitlines(keepends=True); want = set(lines); out = {}
    starts = [0]
    for r in raw: starts.append(starts[-1] + len(r))
    whole = src.encode()

    def put(line, a, b, new, what):
        if line not in want: return
        text = (whole[:a] + new.encode() + whole[b:]).decode()
        try: compile(text, "x", "exec")
        except (SyntaxError, ValueError): return
        out[f"{path}:{line}:{a}:{what}"] = dict(file=path, line=line, what=what, a=a, b=b, new=new, code=raw[line - 1].decode().strip()[:160])

    def at(node, end=False):
        return starts[(node.end_lineno if end else node.lineno) - 1] + (node.end_col_offset if end else node.col_offset)
    for node in ast.walk(ast.parse(src)):
        pairs = []
        if isinstance(node, ast.Compare): pairs = list(zip([node.left] + node.comparators, node.comparators))
        elif isinstance(node, ast.BinOp): pairs = [(node.left, node.right)]
        elif isinstance(node, ast.BoolOp): pairs = list(zip(node.values, node.values[1:]))
        for left, right in pairs:
            a, b = at(left, True), at(right); gap = whole[a:b].decode()
            m = re.search(r"not in|is not|<=|>=|==|!=|<|>|\bin\b|\bis\b|\band\b|\bor\b|[-+*/|&]", re.sub(r"#.*", lambda x: " " * len(x.group()), gap))
            if m and m.group() in SWAP:
                line = whole[:a + m.start()].count(b"\n") + 1
                put(line, a + m.start(), a + m.end(), SWAP[m.group()], f"{m.group()} -> {SWAP[m.group()]}")
        if isinstance(node, ast.Constant) and isinstance(node.value, bool):
            put(node.lineno, at(node), at(node, True), str(not node.value), f"{node.value} -> {not node.value}")
        elif isinstance(node, ast.Constant) and type(node.value) is int:
            put(node.lineno, at(node), at(node, True), str(node.value + 1), f"{node.value} -> {node.value + 1}")
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            put(node.lineno, at(node), at(node) + 3, "", "not removed")
        elif isinstance(node, (ast.If, ast.IfExp, ast.While)):
            for value in ("True", "False"):
                put(node.test.lineno, at(node.test), at(node.test, True), f"({value})", f"condition always {value}")
        elif isinstance(node, (ast.Expr, ast.Assign, ast.AugAssign, ast.Raise, ast.Continue, ast.Break, ast.Return)):
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant): continue
            put(node.lineno, at(node), at(node, True), "pass", "statement removed")
    return list(out.values())


def tests_for(path):
    name = Path(path).stem; hits = []
    for f in sorted(HERE.glob("tests/test_*.py")):
        t = f.read_text(errors="replace")
        if "postgres" in f.name or "crash" in f.name: continue
        if re.search(rf"\b{name}\b", t): hits.append("tests/" + f.name)
    return hits


DIRECT = json.load(open("scripts/tmpmut/tests.json"))  # test files this release changes, by module
root = Path(tempfile.mkdtemp(prefix="mut-"))


def run(copy, tests, limit):
    env = dict(os.environ, PYTHONPATH=".", PYTHONDONTWRITEBYTECODE="1", TMPDIR=str(copy.parent), OMP_NUM_THREADS="1")
    try: p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "--tb=no", "-p", "no:warnings", "-p", "no:cacheprovider", *tests], cwd=copy, env=env, capture_output=True, text=True, timeout=limit)
    except subprocess.TimeoutExpired: return 99, "timeout"
    f = re.search(r"^(?:FAILED|ERROR|SUBFAILED\S*) (\S+)", p.stdout, re.M)
    return p.returncode, f.group(1) if f else p.stdout[-150:]


copies = Queue()
for i in range(WORKERS):
    repo = root / f"w{i}" / "repo"; c = repo / "artifacts/api-server/backend"
    shutil.copytree(HERE.parents[2], repo, symlinks=True, ignore=shutil.ignore_patterns("__pycache__", "out", ".git", "node_modules", "reports")); copies.put(c)
items = [m for path, lines in CHANGED.items() for m in mutants(path, lines)][SHARD::SHARDS]
print(len(items), "mistakes in this part", flush=True)
plan = {}
for path in sorted({m["file"] for m in items}):
    fast, spent = [], 0
    for t in sorted(DIRECT.get(Path(path).stem, []), key=lambda t: (Path(path).stem not in t, SECONDS.get(t, 2))):
        spent += SECONDS.get(t, 2)
        if spent < 100 or not fast: fast.append(t)
    wide = [t for t in tests_for(path) if t not in fast and SECONDS.get(t, 2) < 90]
    wide.sort(key=lambda t: SECONDS.get(t, 2)); total, keep = 0, []
    for t in wide:
        total += SECONDS.get(t, 2)
        if total < 150: keep.append(t)
    wide = keep; plan[path] = (fast, wide)
    c = copies.get(); bad = []
    for name, tests in (("fast", fast), ("wide", wide)):
        t = time.time(); code, text = run(c, tests, 1800) if tests else (0, "")
        for _ in range(8):  # a test that fails without any mistake is left out
            gone = [x for x in tests if code and text.startswith(x)]
            if not gone: break
            tests.remove(gone[0]); print("  left out", text, flush=True); code, text = run(c, tests, 1800) if tests else (0, "")
        print(path, name, len(tests), "files", round(time.time() - t), "s", code, text if code else "", flush=True)
        if code: bad.append(name)
    copies.put(c); plan[path] += (bad,)
log = open(OUT, "a")


def one(m):
    if time.time() - T0 > LIMIT: return
    fast, wide, bad = plan[m["file"]]; c = copies.get()
    try:
        f = c / m["file"]; src = f.read_bytes(); f.write_bytes(src[:m["a"]] + m["new"].encode() + src[m["b"]:])
        status, by = "survived", ""
        for name, tests in (("fast", fast), ("wide", wide)):
            if not tests or name in bad: continue
            code, by = run(c, tests, 1500)
            if code: status = "timeout" if code == 99 else "caught"; break
        f.write_bytes(src)
    finally: copies.put(c)
    log.write(json.dumps(dict(m, status=status, by=by if status != "survived" else "")) + "\n"); log.flush()


with ThreadPoolExecutor(WORKERS) as pool: list(pool.map(one, items))
print("done", round(time.time() - T0), "s")
