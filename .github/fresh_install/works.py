"""Does netgen work here? Real FRR, real packets, over the server's API.
usage: works.py protocols|scapy|dpdk PORT [KERNEL_DRIVER]"""
import json, os, subprocess, sys, time, uuid
import requests
WHAT, PORT = sys.argv[1], sys.argv[2]; URL = "http://localhost:5050"; FAILED = []; T0 = time.time()
def ssh(cmd, limit=120): return subprocess.run(["ssh", "-i", os.path.expanduser("~/key"), "-p", PORT, "root@localhost", cmd], capture_output=True, text=True, timeout=limit).stdout
def api(m, p, **k): return requests.request(m, URL + p, timeout=240, **k)
def check(name, ok, detail=""):
    print(f"[+{time.time()-T0:5.0f}s] {'PASS' if ok else 'FAIL'}  {name}  {str(detail)[:900]}", flush=True)
    if not ok: FAILED.append(name)
    return ok
def until(f, secs=120, every=3):
    end = time.time() + secs
    while time.time() < end:
        if f(): return True
        time.sleep(every)
    return bool(f())
def end():
    print("::error::" + "; ".join(FAILED) if FAILED else "all passed"); sys.exit(bool(FAILED))
def known(*ports):
    def seen():
        t = api("GET", "/api/interfaces").text; return all(p in t for p in ports)
    return until(seen, 60)

def stream(a, b, m0, m1, engine, pps, secs, size=128):
    sid = str(uuid.uuid4()); dp = engine == "dpdk"
    s = {"name": engine, "enabled": True, "stream_id": sid, "L2": "Ethernet", "L3": "IPv4", "L4": "UDP", "VLAN": "Untagged", "frame_size": size, "flow_tracking_enabled": True,
         "rx_port": f"TG 0 - Port: {b}", "engine": engine, "rx_engine": engine, "dpdk_enable": dp,
         "protocol_data": {"mac": {"mac_source_address": m0, "mac_destination_address": m1}, "ipv4": {"ipv4_source": "198.18.1.1", "ipv4_destination": "198.18.1.2", "ttl": 64}, "udp": {"udp_source_port": "50100", "udp_destination_port": "50101"}},
         "stream_rate_type": "Packets Per Second (PPS)", "stream_pps_rate": pps, "stream_duration_mode": "Seconds", "stream_duration_seconds": secs}
    r = api("POST", "/api/traffic/start", json={"streams": {f"TG 0 - Port: {a}": [s]}}); check(f"{engine}: start accepted", r.status_code == 200, r.text[:500]); last = {}
    def ended():
        for q in ("", "?status=all"):
            for x in api("GET", "/api/streams/stats" + q).json().get("active_streams", []):
                if x.get("stream_id") == sid: last.clear(); last.update(x); return x.get("status") == "Stopped"
    until(ended, secs + 45, 1); time.sleep(3); ended()
    tx, rx = (int(last.get(k) or 0) for k in ("tx_count", "rx_count")); want = pps * secs
    check(f"{engine}: about {want} packets sent", want * .97 <= tx <= want * 1.03, {k: last.get(k) for k in ("status", "tx_count", "rx_count", "tx_engine", "rx_engine", "engine", "error", "engine_reason")})
    check(f"{engine}: all of them received", tx and rx == tx, f"{tx} -> {rx}")

if WHAT == "scapy":
    m = ssh("ip link add ngt0 type veth peer name ngt1; ip link set ngt0 up; ip link set ngt1 up; cat /sys/class/net/ngt0/address /sys/class/net/ngt1/address").split()
    check("the server sees the test ports", known("ngt0", "ngt1")); stream("ngt0", "ngt1", *m, "scapy", 500, 20); end()

if WHAT == "protocols":
    ssh("ip link show ngt0 >/dev/null 2>&1 || ip link add ngt0 type veth peer name ngt1; ip link set ngt0 up; ip link set ngt1 up"); check("the server sees the test ports", known("ngt0", "ngt1"))
    def device(n, port, me, peer, asn, pasn):
        lo, p6 = f"198.18.255.{n}", "2001:db8:77::"
        return {"device_id": str(uuid.uuid4()), "device_name": f"dev{n}", "interface": port, "vlan": "0", "ipv4": me, "ipv4_address": me, "ipv4_mask": "30", "ipv6": f"{p6}{n}", "ipv6_address": f"{p6}{n}", "ipv6_mask": "64",
            "gateway": peer, "ipv4_gateway": peer, "ipv6_gateway": "", "loopback_ipv4": lo, "loopback_ipv6": "", "mac_address": "", "protocols": ["BGP", "OSPF", "IS-IS"], "protocol_data": {},
            "bgp_config": {"bgp_asn": asn, "bgp_remote_asn": pasn, "bgp_neighbor_ipv4": peer, "bgp_update_source_ipv4": me, "ipv4_enabled": True, "ipv6_enabled": True, "bgp_neighbor_ipv6": f"{p6}{3-n}", "bgp_update_source_ipv6": f"{p6}{n}", "mode": "eBGP", "protocol": "ipv4", "bgp_keepalive": "10", "bgp_hold_time": "30"},
            "ospf_config": {"area_id": "0.0.0.0", "area_id_ipv4": "0.0.0.0", "area_id_ipv6": "0.0.0.0", "ipv4_enabled": True, "ipv6_enabled": True, "hello_interval": "10", "dead_interval": "40", "graceful_restart": False, "p2p_ipv4": True, "p2p_ipv6": True, "router_id": lo},
            "isis_config": {"area_id": "49.0001", "system_id": f"0000.0000.000{n}", "level": "level-2", "ipv4_enabled": True, "ipv6_enabled": True, "interface": port, "hello_interval": "10", "hello_multiplier": "3", "metric": "10"}, "dhcp_config": {}, "dhcp_mode": "", "vxlan_config": {}}
    A, B = device(1, "ngt0", "198.18.2.1", "198.18.2.2", "65101", "65102"), device(2, "ngt1", "198.18.2.2", "198.18.2.1", "65102", "65101")
    for d in (A, B):
        r = api("POST", "/api/device/apply", json=d); check(f"{d['device_name']} applied", r.status_code == 200, r.text[:300])
    def vty(d, c): return ssh(f"docker exec ostg-frr-{d['device_id']} vtysh -c '{c}' 2>&1")
    def vrf(d): return "vrf-" + d["device_id"].replace("-", "")[:11]
    def bgp(d, af):
        try: j = json.loads(vty(d, f"show bgp vrf {vrf(d)} {af} unicast summary json"))
        except ValueError: return []
        return [v.get("state") for v in (j.get(f"{af}Unicast", j).get("peers") or {}).values()]
    for af in ("ipv4", "ipv6"): check(f"BGP {af} Established", until(lambda: all(set(bgp(d, af)) == {"Established"} for d in (A, B)), 150), (bgp(A, af), bgp(B, af)))
    check("OSPFv2 Full", until(lambda: all("Full" in vty(d, f"show ip ospf vrf {vrf(d)} neighbor") for d in (A, B)))); check("OSPFv3 Full", until(lambda: all("Full" in vty(d, f"show ipv6 ospf6 vrf {vrf(d)} neighbor") for d in (A, B))))
    check("IS-IS Up", until(lambda: all(" Up " in vty(d, f"show isis vrf {vrf(d)} neighbor") for d in (A, B))))
    if FAILED: print(ssh("docker ps -a; docker logs --tail 40 $(docker ps -aq | head -1) 2>&1; journalctl -u netgen-server -o cat | tail -40"))
    p = f"ip vrf exec {vrf(A)} ping -c 3 -W 2 198.18.2.2"; out = ssh(f"docker exec ostg-frr-{A['device_id']} sh -c '{p} 2>&1' || {p} 2>&1"); print("ping:", out.strip().splitlines()[-2:])
    for d in (A, B): r = api("POST", "/api/device/remove", json={"device_id": d["device_id"], "device_name": d["device_name"]}); check(f"{d['device_name']} removed", r.status_code == 200, r.text[:200])
    check("nothing of them is left", until(lambda: len(ssh("docker ps -aq --filter name=ostg-frr; ip -br link show type vrf").split("\n")) - 1 == 2 * int(os.environ.get("OTHERS", 0)), 30), ssh("docker ps -a; ip -br link show type vrf")); end()

if WHAT == "dpdk":
    drv = sys.argv[3]; rows = [l.split() for l in ssh(f"for i in /sys/class/net/*; do d=$(readlink -f $i/device/driver 2>/dev/null); [ \"${{d##*/}}\" = {drv} ] && echo ${{i##*/}} $(basename $(readlink -f $i/device)) $(cat $i/address); done").splitlines()]
    if not check(f"a pair of {drv} cards", len(rows) == 2, rows): end()
    for name, pci, _ in rows:
        r = api("POST", "/api/dpdk/bind", json={"interface": name, "pci": pci}); check(f"{name} given to DPDK", r.status_code == 200 and "error" not in r.json(), r.text[:500])
    print(ssh("ls -l /sys/bus/pci/drivers/vfio-pci | grep 0000; cat /sys/module/vfio/parameters/enable_unsafe_noiommu_mode"))
    stream(rows[0][0], rows[1][0], rows[0][2], rows[1][2], "dpdk", 20000, 20)
    if FAILED: print(ssh("journalctl -u netgen-server -o cat | grep -iE 'dpdk|worker|EAL' | tail -50"))
    for name, pci, _ in rows:
        r = api("POST", "/api/dpdk/unbind", json={"interface": name, "pci": pci}); check(f"{name} back to Linux", r.status_code == 200, r.text[:300])
    check("Linux has both cards again", until(lambda: known(rows[0][0], rows[1][0]), 30)); end()
