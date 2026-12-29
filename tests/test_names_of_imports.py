"""An import in one branch of a function makes the name local to all of it.
Where that branch did not run, the function failed with "cannot access local
variable", although the file imports the same name at its top. Most of these
errors were caught, so something else went wrong: the server console said that
no traffic runs, and the settings of a device were left out.
"""
import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INNER = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def names(node):
    return {one.asname or one.name.split(".")[0] for one in node.names}


def ends(line):
    """Nothing after it runs"""
    call = line.value if isinstance(line, ast.Expr) else None
    return isinstance(line, (ast.Return, ast.Raise, ast.Continue, ast.Break)) or (
        isinstance(call, ast.Call) and ast.unparse(call.func) in ("sys.exit", "os._exit"))


def missing(function):
    """[(name, line)] of names that are imported in the function, where the
    import may not have run"""
    own, look = set(), list(function.body)
    while look:
        node = look.pop()
        if isinstance(node, INNER):
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            own |= names(node)
        look += ast.iter_child_nodes(node)
    for node in ast.walk(function):
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            own -= set(node.names)
    found = []

    def used(node, have):
        if isinstance(node, INNER):
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in own - have:
            found.append((node.id, node.lineno))
        for part in ast.iter_child_nodes(node):
            used(part, have)

    def both(ways):
        ways = [way for way in ways if way is not None]
        return set.intersection(*ways) if ways else None

    def run(lines, have):
        """The names there are after ``lines``, or None: it does not get there"""
        for line in lines:
            if isinstance(line, (ast.Import, ast.ImportFrom)):
                have = have | names(line)
            elif isinstance(line, ast.If):
                used(line.test, have)
                have = both([run(line.body, have), run(line.orelse, have)])
            elif isinstance(line, (ast.For, ast.AsyncFor, ast.While)):
                used(line.test if isinstance(line, ast.While) else line.iter, have)
                run(line.body, have)
                run(line.orelse, have)
            elif isinstance(line, (ast.With, ast.AsyncWith)):
                for item in line.items:
                    used(item, have)
                have = run(line.body, have)
            elif isinstance(line, ast.Try):
                after = both([run(line.body + line.orelse, have)]
                             + [run(handler.body, have) for handler in line.handlers])
                last = run(line.finalbody, have)
                have = None if after is None or last is None else after | last
            elif isinstance(line, INNER):
                have = have | {line.name}
            else:
                used(line, have)
                if isinstance(line, ast.Assign):
                    have = have | {node.id for target in line.targets
                                   for node in ast.walk(target) if isinstance(node, ast.Name)}
            if have is None or ends(line):
                return None
        return have
    run(function.body, set())
    return sorted(set(found), key=lambda one: one[1])


def in_file(text):
    return [(node.name, *one) for node in ast.walk(ast.parse(text))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) for one in missing(node)]


@pytest.mark.parametrize("body, found", [
    ("if a:\n  import time\n time.time()", ["time"]),
    ("if a:\n  import time\n else:\n  import time\n time.time()", []),
    ("if a:\n  import time\n else:\n  return\n time.time()", []),
    ("time.time()\n import time", ["time"]),
    ("try:\n  import time\n except OSError:\n  time = None\n time.time()", []),
    ("try:\n  import time\n except OSError:\n  pass\n time.time()", ["time"]),
    ("try:\n  import time\n except OSError:\n  sys.exit(1)\n time.time()", []),
    ("for b in a:\n  import time\n time.time()", ["time"]),
    ("with a:\n  import time\n time.time()", []),
])
def test_the_search_itself(body, found):
    assert [name for _function, name, _line in in_file(f"def f(a):\n {body}\n")] == found


def test_no_function_needs_an_import_that_may_not_have_run():
    files = [*ROOT.glob("*.py"), *(name for part in ("utils", "widgets", "traffic_client")
                                   for name in (ROOT / part).rglob("*.py"))]
    assert ROOT / "run_tgen_server.py" in files and len(files) > 100
    found = [f"{name.relative_to(ROOT)}:{line}: {what} in {function}"
             for name in files for function, what, line in in_file(name.read_text(encoding="utf-8"))]
    assert not found, "\n".join(found)
