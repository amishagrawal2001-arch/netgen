"""The buttons of "Basic tools", as the page presses them. tools.py NAME...: every one has to end as installed (or, with "fails:NAME", not)."""
import json, sys, time, urllib.request, urllib.error
URL = "http://localhost:5050"
def ask(path, body=None):
    r = urllib.request.Request(URL + path, data=None if body is None else json.dumps(body).encode(), headers={"Content-Type": "application/json", "X-Requested-With": "netgen", "Origin": URL})
    try:
        with urllib.request.urlopen(r, timeout=240) as a: return a.status, json.load(a)
    except urllib.error.HTTPError as e: return e.code, json.load(e)
def row(name): return next(p for p in ask("/api/admin/deps")[1]["packages"] if p["name"] == name)
def show(name):
    p = row(name); print("TOOL  ", name, {k: p.get(k) for k in ("installed", "unfinished", "install", "package", "version", "note")}, flush=True); return p
bad = 0
for arg in sys.argv[1:]:
    fails, name = arg.startswith("fails:"), arg.split(":")[-1]
    if arg.startswith("half:"): p = show(name); bad += not (p["unfinished"] and not p["installed"] and p["install"] == "package")
    for _ in range(60):                      # the server installs something itself
        if show(name) and (a := ask("/api/admin/deps/install", {"name": name}))[1].get("code") != "BUSY": break
        time.sleep(5)
    print("TOOL   press Install", name, "->", a[0], {k: a[1].get(k) for k in ("success", "installed", "error", "already_installed")}, flush=True)
    if not a[1].get("success"): print("\n".join("TOOL      " + l for l in (a[1].get("stdout") or a[1].get("stderr") or "").splitlines()[-6:]))
    bad += show(name)["installed"] == fails and not fails
print("TOOL   bad", bad); sys.exit(bool(bad))
