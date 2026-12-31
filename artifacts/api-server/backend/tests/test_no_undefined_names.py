"""Every global name the app reads exists.

``automate_paper_promotion`` read a name that was never set, so it failed on
every run from 2026-12-22, and its caller caught the error.  Python finds such
a name only when the line runs; this finds it without running anything.
"""
from __future__ import annotations

import ast
import builtins
import dis
from pathlib import Path
from types import CodeType

APP = Path(__file__).resolve().parents[1] / "app"
ALWAYS = set(dir(builtins)) | {"__file__", "__path__", "__annotations__", "__conditional_annotations__"}


def _undefined(source: str) -> set[str]:
    """Names read as globals that nothing in the file sets at the top level or through ``global``."""
    if any(isinstance(node, ast.ImportFrom) and node.names[0].name == "*" for node in ast.walk(ast.parse(source))):
        return set()
    read, written, todo = set(), set(), [compile(source, "module", "exec", dont_inherit=True)]
    while todo:
        code = todo.pop()
        todo += [item for item in code.co_consts if isinstance(item, CodeType)]
        for step in dis.get_instructions(code):
            if step.opname in {"STORE_GLOBAL", "STORE_NAME"} and (step.opname == "STORE_GLOBAL" or code.co_name == "<module>"):
                written.add(step.argval)
            elif step.opname == "LOAD_GLOBAL":
                read.add(step.argval)
    return read - written - ALWAYS


def test_the_check_finds_the_mistake_it_is_for():
    assert _undefined("import os\ndef f(db):\n    return broker.get(os.name, len(db))\n") == {"broker"}
    assert _undefined("def f():\n    def g():\n        return missing\n    return g\n") == {"missing"}
    assert _undefined("from __future__ import annotations\ndef f(x: Unknown) -> Unknown:\n    return x\n") == set()


def test_no_app_module_reads_a_name_that_does_not_exist():
    found = {str(path.relative_to(APP)): sorted(names) for path in sorted(APP.rglob("*.py"))
             if (names := _undefined(path.read_text(encoding="utf-8")))}
    assert found == {}
