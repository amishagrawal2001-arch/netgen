"""The installs of "Basic tools" and the RDMA card, the way the admin page does them.
usage: installs.py docker|ollama|rdma|dpdk|image|table [reinstall] [refused=text] [reason=text]"""
import json, sys, time, urllib.error, urllib.request
KIND, OPT = sys.argv[1], dict(a.split("=", 1) if "=" in a else (a, "1") for a in sys.argv[2:])
def ask(path, body=None, limit=900):
    q = urllib.request.Request("http://localhost:5050" + path, data=None if body is None else json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(q, timeout=limit) as r: return r.status, json.load(r)
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")
def table():
    rows = ask("/api/admin/deps")[1]["packages"]
    for r in rows: print(f"   {r['name']:16} {'there  ' if r['installed'] else 'MISSING' if r.get('known', True) else 'unknown'} {r['version']:24} button={r['install'] or '-':8} {r['note']}")
    return {r["name"]: r for r in rows}
if KIND == "table": table(); sys.exit()
if KIND == "image":
    T = time.time(); code, a = ask("/api/admin/deps/install", {"name": "FRR image"}); print(code, f"{time.time()-T:.0f}s", json.dumps({k: v for k, v in a.items() if k != "stdout"})); print(a.get("stdout", "")[-1500:])
    row = table()["FRR image"]; sys.exit(not (a.get("success") and row["installed"] and not row["install"]))
again = "reinstall" in OPT
tool = KIND in ("docker", "ollama"); START = f"/api/admin/install_{'tool/' if tool else ''}{KIND}"
for _ in range(30):     # as a user: wait, then "Check again"
    _, c = ask(f"/api/admin/install_checks/{KIND}?fresh=1{'&rebuild=1' if again else ''}")
    if "package install is running" not in json.dumps(c): break
    print("netgen still installs a small tool:", c["can_start"], [r["text"] + " " + r["fix"] for r in c["checks"] if r["id"] == "busy"]); time.sleep(3)
_, c = ask(f"/api/admin/install_checks/{KIND}?fresh=1{'&rebuild=1' if again else ''}"); print("can_start", c["can_start"], "|", c.get("summary"))
for r in c["checks"]: print("  ", r["state"], r["name"], "|", r["text"], "|", r["fix"])
if "refused" in OPT:
    ok = not c["can_start"] and OPT["refused"] in json.dumps(c); print("refused as it should" if ok else "::error::not refused"); sys.exit(not ok)
if not c["can_start"]: sys.exit("::error::the console refuses to install " + KIND)
code, a = ask(START, ({"rebuild": True} if KIND == "dpdk" else {"reinstall": True}) if again else {}); print("start", code, a, flush=True)
if code != 200: sys.exit("::error::the install was not started")
code2, a2 = ask("/api/admin/install_tool/docker", {}); print("another one meanwhile:", code2, a2.get("error"), flush=True)
T = time.time(); seen = 0; time.sleep(2)
while time.time() - T < 2400:
    _, l = ask(START + "/log"); lines = l["log"].splitlines()
    for x in lines[seen:]: print(f"   [{time.time()-T:4.0f}s] {x[:220]}", flush=True)
    seen = len(lines)
    if not l["running"] and l.get("return_code") is not None: break
    time.sleep(3)
print(f"ended after {time.time()-T:.0f}s with {l.get('return_code')}")
_, s = ask("/api/admin/health"); last = (s.get("last_installs") or {}).get(KIND); print("the console says:", json.dumps(last)); print("issues:", s.get("issues")); table()
bad = l.get("return_code") != 0 or code2 != 409 or not last["ok"] or OPT.get("reason", "") not in (last["reason"] or last["text"])
if bad: print("::error::not as expected")
sys.exit(bad)
