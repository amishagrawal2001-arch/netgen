"""Installs KIND the way the admin console does: its checks, start, log, end.
usage: console.py dpdk|rdma [refused=text]"""
import json, sys, time, urllib.error, urllib.request
KIND, OPT = sys.argv[1], dict(a.partition("=")[::2] for a in sys.argv[2:])
def ask(path, post=False):
    q = urllib.request.Request("http://localhost:5050" + path, data=b"{}" if post else None, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(q, timeout=90) as r: return r.status, json.load(r)
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")
T0 = time.time()
while True:      # right after its first start the server installs packages by itself: wait for it, as the console says
    _, c = ask(f"/api/admin/install_checks/{KIND}?fresh=1"); busy = [r["text"] for r in c["checks"] if r["id"] == "busy" and r["state"] == "stop"]
    others = [r["name"] for r in c["checks"] if r["state"] == "stop" and r["id"] != "busy"]
    if not busy or others or time.time() - T0 > 300: break
    print(f"[{time.time()-T0:4.0f}s] busy: {busy}", flush=True); time.sleep(4)
print("can_start", c["can_start"], f"after {time.time()-T0:.0f}s")
if "onlywait" in OPT: sys.exit(bool(busy))
for r in c["checks"]: print("  ", r["state"], r["name"], "|", r["text"], "|", r["fix"])
if any(r["text"].rstrip(".").endswith(":") or ": ." in r["text"] for r in c["checks"]): sys.exit("::error::a message without its list")
if "refused" in OPT:
    said = json.dumps(c); ok = not c["can_start"] and OPT["refused"] in said; print("refused as it should" if ok else "::error::not refused"); sys.exit(not ok)
if not c["can_start"]: sys.exit("::error::the console refuses to install " + KIND)
for turn in range(40):      # the server may still install something by itself: ask again, as a person would
    code, a = ask(f"/api/admin/install_{KIND}", True); print("start", code, {k: a[k] for k in a if k in ("error", "status", "log_path")}, flush=True)
    if code != 409: break
    time.sleep(8)
if code != 200: sys.exit("::error::the install was not started")
T = time.time(); time.sleep(3)
while time.time() - T < 2400:
    _, l = ask(f"/api/admin/install_{KIND}/log")
    if not l["running"] and l.get("return_code") is not None: break
    time.sleep(5)
print(f"ended after {time.time()-T:.0f}s with {l.get('return_code')}"); print("\n".join(l["log"].splitlines()[-12:]))
_, s = ask("/api/admin/health"); print("the console says:", json.dumps((s.get("last_installs") or {}).get(KIND) or s.get("last_install"))[:600])
sys.exit(l.get("return_code") != 0)
