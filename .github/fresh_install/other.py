"""What the client's window does not do itself. usage: other.py device|remove|stream|stopped|api WHEEL [force]|ssh WHEEL KEY"""
import json, os, subprocess, sys, time, uuid
import requests
U = "http://localhost:5050"; WHAT = sys.argv[1]
def sudo(c): return subprocess.run(["sudo", "bash", "-c", c], capture_output=True, text=True).stdout.strip()
if WHAT in ("device", "stream"):
    PORT = "ngk" if WHAT == "device" else "ngt"
    sudo(f"ip link show {PORT}0 || ip link add {PORT}0 type veth peer name {PORT}1; ip link set {PORT}0 up; ip link set {PORT}1 up")
    for _ in range(20):
        if PORT + "1" in requests.get(U + "/api/interfaces").text: break
        time.sleep(2)
if WHAT == "device":
    d = {"device_id": str(uuid.uuid4()), "device_name": "keepme", "interface": "ngk0", "vlan": "0", "ipv4": "198.18.7.1", "ipv4_address": "198.18.7.1", "ipv4_mask": "30", "ipv6": "", "gateway": "198.18.7.2", "ipv4_gateway": "198.18.7.2", "loopback_ipv4": "198.18.254.1", "protocols": ["OSPF"], "protocol_data": {},
         "ospf_config": {"area_id": "0.0.0.0", "area_id_ipv4": "0.0.0.0", "ipv4_enabled": True, "ipv6_enabled": False, "hello_interval": "10", "dead_interval": "40", "router_id": "198.18.254.1"}, "bgp_config": {}, "isis_config": {}, "dhcp_config": {}, "vxlan_config": {}}
    r = requests.post(U + "/api/device/apply", json=d, timeout=240); print(r.status_code, r.text[:300]); print(sudo("docker ps")); sys.exit(r.status_code != 200)
if WHAT == "stream":
    m = [open(f"/sys/class/net/ngt{i}/address").read().strip() for i in (0, 1)]
    s = {"name": "long", "enabled": True, "stream_id": str(uuid.uuid4()), "L2": "Ethernet", "L3": "IPv4", "L4": "UDP", "VLAN": "Untagged", "frame_size": 128, "flow_tracking_enabled": True, "rx_port": "TG 0 - Port: ngt1", "engine": "scapy", "rx_engine": "scapy",
         "protocol_data": {"mac": {"mac_source_address": m[0], "mac_destination_address": m[1]}, "ipv4": {"ipv4_source": "198.18.1.1", "ipv4_destination": "198.18.1.2", "ttl": 64}, "udp": {"udp_source_port": "50100", "udp_destination_port": "50101"}},
         "stream_rate_type": "Packets Per Second (PPS)", "stream_pps_rate": 200, "stream_duration_mode": "Continuous"}
    r = requests.post(U + "/api/traffic/start", json={"streams": {"TG 0 - Port: ngt0": [s]}}, timeout=60); print(r.status_code, r.text[:300]); time.sleep(4)
    n = requests.get(U + "/api/streams/stats").json().get("active_streams", []); print("active:", [(x.get("name"), x.get("status"), x.get("tx_count")) for x in n]); sys.exit(not n)
if WHAT == "api":       # as the console does: the upload, then its log until the end
    r = requests.post(U + "/api/admin/upgrade_wheel", files={"wheel": (os.path.basename(sys.argv[2]), open(sys.argv[2], "rb"))}, data={"force": "true"}, timeout=120); print(r.status_code, r.text[:400]); T = time.time(); seen = ""
    while time.time() - T < 600:
        time.sleep(2)
        try: l = requests.get(U + "/api/admin/upgrade_wheel/log", timeout=5).json()
        except Exception as e: print(f"[+{time.time()-T:4.0f}s] no answer: {type(e).__name__}"); continue
        if l["log"] != seen: print(l["log"][len(seen):], end="", flush=True); seen = l["log"]
        if not l["running"]: break
    print(f"\nended after {time.time()-T:.0f}s", {k: l.get(k) for k in ("return_code", "reason", "restart_scheduled")}); sys.exit(l.get("return_code") or 0)
if WHAT == "ssh":       # the window's "SSH fallback"
    sys.path.insert(0, os.getcwd()); os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt5.QtCore import QCoreApplication
    app = QCoreApplication(["x"]); from widgets.install_server_dialog import SshUpgradeWorker
    w = SshUpgradeWorker("localhost", "root", None, sys.argv[3], sys.argv[2], int(sys.argv[4]) if len(sys.argv) > 4 else 22, U); end = []
    w.log_chunk.connect(lambda t: print(t, end="", flush=True)); w.finished_ok.connect(lambda ok: (end.append(ok), app.quit())); w.start(); app.exec_(); w.wait()
    left = sudo("ls /tmp/*.whl /root/*.whl"); print("ended:", end, "reason:", w.reason, "left in /tmp:", left); sys.exit(not end[0] or bool(left))
