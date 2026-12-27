"""loss.py ROUNDS: netgen's own DPDK programs between the two igb cards of the VM. What the sender says, what the
receiver says, and what a recording outside the machine saw leave the one card and reach the other."""
import collections, json, os, re, struct, subprocess, sys, time
SSH = ["ssh", "-i", os.path.expanduser("~/key"), "-p", "2222", "root@localhost"]
def ssh(c): return subprocess.run(SSH + [c], capture_output=True, text=True).stdout
A, B = "0000:03:00.0", "0000:04:00.0"; PPS, SECS = 20000, 10; RX = sys.argv[2] if len(sys.argv) > 2 else "/usr/local/bin/rx_worker"
print(ssh(f"modprobe vfio-pci; for p in {A} {B}; do echo $p > /sys/bus/pci/devices/$p/driver/unbind; echo vfio-pci > /sys/bus/pci/devices/$p/driver_override; echo $p > /sys/bus/pci/drivers_probe; readlink /sys/bus/pci/devices/$p/driver; done; cat /opt/dpdk-build/VERSION; grep HugePages_T /proc/meminfo"))
subprocess.run("sudo chmod a+r ~/vm/*.pcap", shell=True)
start = {s: os.path.getsize(f"{os.path.expanduser('~/vm')}/c2{s}.pcap") for s in "01"}
def recorded(side, since):
    """(position of the next, how many, the numbers in the packets)"""
    ids = []
    with open(os.path.expanduser(f"~/vm/c2{side}.pcap"), "rb") as f:
        f.seek(since)
        while True:
            h = f.read(16)
            if len(h) < 16: break
            sec, us, n, full = struct.unpack("<IIII", h); d = f.read(n)
            if len(d) < n: f.seek(-(len(d) + 16), 1); break
            since = f.tell()
            if n >= 60 and d[12:14] == b"\x08\x00" and d[23] == 17 and d[36:38] == struct.pack(">H", 50101): ids.append((sec + us / 1e6, d[14:]))
    return since, ids
for n in range(int(sys.argv[1])):
    ends = "" if n % 2 else "sleep 1; "
    out = ssh(f"""cd /tmp; {RX} -l 0,1 -n 4 --file-prefix r{n} --huge-unlink -a {B} -- --stream-id s --rx-queues 1 --dst-port 50101 --src-port 50100 --src-ip 198.18.1.1 --dst-ip 198.18.1.2 --frame-size 128 > rx.txt 2> rx.err & r=$!
for i in $(seq 100); do grep -q 'link=up' rx.err && break; sleep .1; done
/usr/local/bin/tx_worker -l 2,3 -n 4 --file-prefix t{n} --huge-unlink -a {A} -- --src-mac 52:54:00:aa:00:13 --dst-mac 52:54:00:aa:00:14 --src-ip 198.18.1.1 --dst-ip 198.18.1.2 --src-port 50100 --dst-port 50101 --size 124 --pps {PPS} --stream-id s --duration {SECS} > tx.txt 2> tx.err
{ends}sleep 1; kill -TERM $r; wait $r; grep STAT_FINAL tx.txt; grep final rx.txt; echo ---; cat rx.txt; echo +++; tail -25 rx.err; echo +++; tail -25 tx.err; tail -3 tx.txt""")
    tx = re.search(r"tx=(\d+) drop=(\d+)", out); rx = re.search(r'\{"final".*', out); time.sleep(1)
    if not tx or not rx: print(f"round {n+1}: a program ended early\n" + out[-6000:], flush=True); start["0"] = recorded("0", start["0"])[0]; start["1"] = recorded("1", start["1"])[0]; continue
    rx = json.loads(rx.group(0))
    start["0"], left = recorded("0", start["0"]); start["1"], came = recorded("1", start["1"])
    print(f"round {n+1}: sent {tx.group(1)} (refused {tx.group(2)}) | left the card {len(left)} | reached the other {len(came)} | the card gave {rx['rx_pkts']} | counted {rx['matched_pkts']} | card missed {rx['hw_imissed']} errors {rx['hw_ierrors']} no buffer {rx['hw_rx_nombuf']}", flush=True)
    beats = [json.loads(l) for l in out.split("---")[1].splitlines() if l.startswith('{"ts"')]
    if left: t0 = left[0][0]; print("   seconds of the receiver:", [b["rx_pkts"] for b in beats][:14], "| receiver:", [l for l in out.split("+++")[1].splitlines() if "ODD" in l or "rror" in l][:4], "| longest pause while sending: %.1f ms" % (1000 * max(b[0] - a[0] for a, b in zip(left, left[1:]))), "| different packets", len({d for _, d in left}))
