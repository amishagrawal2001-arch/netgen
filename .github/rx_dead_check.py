"""A receiver in its systemd scope, older than 3 seconds: killed, stopped, or with closed output."""
import os, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
fake = "/usr/local/bin/rx_worker"
open(fake, "w").write('''#!/usr/bin/python3
import json, os, signal, sys, time
run = [1]; signal.signal(signal.SIGTERM, lambda *a: run.clear()); n = 0; closed = False
open("/tmp/rx.pid", "w").write(str(os.getpid()))
while run:
    n += 1
    if os.path.exists("/tmp/rx.close") and not closed: os.close(1); closed = True
    if not closed: print(json.dumps({"ts": n / 10, "matched_pkts": n}), flush=True)
    time.sleep(.1)
if not closed: print(json.dumps({"matched_pkts": n, "final": True}), flush=True)
'''); os.chmod(fake, 0o755)
from utils.dpdk_rx_manager import registry
reg = registry(); CARD = "0000:01:00.0"
def scope(h): return subprocess.run(["systemctl", "is-active", f"{h.unit}.scope"], capture_output=True, text=True).stdout.strip()
def lives(): return os.path.exists(f"/proc/{open('/tmp/rx.pid').read()}")
def begin(name):
    if os.path.exists("/tmp/rx.close"): os.unlink("/tmp/rx.close")
    reg.start(stream_id=name, pci_bdf=CARD, lcores="0,1"); h = reg._handles[name]; time.sleep(4)
    print(f"{name}: unit {h.unit} {scope(h)}, wrapper ended {h.proc.poll() is not None}, count {h.latest().get('matched_pkts')}, card used by {reg.on_card(CARD)}"); return h
h = begin("killed"); os.kill(int(open("/tmp/rx.pid").read()), 9); time.sleep(1)
print(f"   after the kill: scope {scope(h)}, lives {lives()}, card used by {reg.on_card(CARD)}"); reg.stop("killed")
h = begin("stopped"); r = reg.stop("stopped"); print(f"   after Stop: {r['status']}, last count {r['final'].get('matched_pkts')}, lives {lives()}, card used by {reg.on_card(CARD)}")
h = begin("closed"); open("/tmp/rx.close", "w").close(); time.sleep(1)
print(f"   output closed: lives {lives()}, card used by {reg.on_card(CARD)}"); r = reg.stop("closed"); time.sleep(.5); print(f"   after Stop: {r['status']}, lives {lives()}")
