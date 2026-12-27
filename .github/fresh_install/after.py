"""What is on the server after an upgrade. usage: after.py WHEEL|- version=V [marker=0|1] [dpdk=1] [devices=N] [newpid=OLD] [gone=module] [has=module]"""
import hashlib, json, os, subprocess, sys, urllib.request, zipfile
W = sys.argv[1]; OPT = dict(a.split("=", 1) for a in sys.argv[2:]); FAILED = []
def sh(c): return subprocess.run(["sudo", "bash", "-c", c], capture_output=True, text=True).stdout.strip()
def get(p):
    with urllib.request.urlopen("http://localhost:5050" + p, timeout=20) as r: return json.load(r)
def check(name, ok, detail=""):
    print(f"   {'PASS' if ok else 'FAIL'}  {name}  {str(detail)[:400]}", flush=True)
    if not ok: FAILED.append(name)
R = "/opt/netgen-server"; h = get("/api/health"); v = OPT["version"]
check("this version runs", h.get("running_version") == v and h.get("netgen_version") == v, {k: h.get(k) for k in ("running_version", "netgen_version")})
check("one version is installed", sh(f"ls -d {R}/netgen-venv/lib/python*/site-packages/ostg_trafficgen-*.dist-info | wc -l") == "1")
check("the VERSION file says so", sh(f"cat {R}/VERSION") == v, sh(f"cat {R}/VERSION"))
check("nothing is left over", sh(f"ls -d {R}/netgen-venv.* {R}/bin/*.new 2>/dev/null") == "", sh(f"ls {R} {R}/bin"))
pid = sh("systemctl show netgen-server -p MainPID --value"); print("   PID", pid, "restarts by systemd", sh("systemctl show netgen-server -p NRestarts --value"), "| started", sh("systemctl show netgen-server -p ExecMainStartTimestamp --value"))
if "newpid" in OPT: check("a new process runs", pid != OPT["newpid"], (OPT["newpid"], pid))
if "samepid" in OPT: check("the server was not restarted", pid == OPT["samepid"], (OPT["samepid"], pid))
if W != "-":
    z = zipfile.ZipFile(W)
    for n in ("install", "upgrade", "uninstall"):
        want = z.read(f"resources/tarball/netgen-{n}").split(b"\n", 1)[1][3:]; have = subprocess.run(["sudo", "cat", f"{R}/bin/netgen-{n}"], capture_output=True).stdout.split(b"\n", 2)
        check(f"netgen-{n} is the one of the wheel", have[0] == b"#!/bin/sh" and have[1].startswith(b'"""exec" ') and have[2] == want, have[:2])
    u = sh(f"{R}/netgen-venv/bin/python -c \"import runpy; m = runpy.run_path('{R}/bin/netgen-install'); import pathlib; print(m['_unit_text'](pathlib.Path('{R}')), end='')\""); check("the service file is the one of this version", u == sh("cat /etc/systemd/system/netgen-server.service"))
if "marker" in OPT: check("the build of the wheel is there", sh(f"grep -c SECOND_BUILD {R}/netgen-venv/lib/python*/site-packages/utils/server_errors.py") == OPT["marker"])
for word, want in (("has", "1"), ("gone", "")):
    if word in OPT: check(f"the package {OPT[word]}: {word}", sh(f"{R}/netgen-venv/bin/python -c 'import {OPT[word]}; print(1)'") == want)
if "devices" in OPT: n = get("/api/device/database/devices"); n = n.get("devices", n); check("the devices are still there", len(n) == int(OPT["devices"]), [x.get("device_name") for x in n])
if "dpdk" in OPT:
    print("  ", sh("ls -l --full-time /usr/local/bin/*_worker")); d = get("/api/dpdk/status"); print("  ", {k: d.get(k) for k in ("dpdk_installed", "dpdk_version", "tx_worker_exists")})
    rows = {r["name"]: r for r in get("/api/admin/deps")["packages"]}; check("DPDK is there", rows.get("DPDK", {}).get("installed"), rows.get("DPDK"))
print("   issues:", get("/api/admin/health").get("issues"))
if FAILED: print("::error::" + "; ".join(FAILED))
sys.exit(bool(FAILED))
