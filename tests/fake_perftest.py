"""A stand-in for perftest, with the order and the texts of the real one: it
waits on its port for one client, errors come before the banner, the table at
the end. And a made-up /sys with two RDMA cards.

    def test_it(perftest):          # from tests.fake_perftest import perftest
        perftest.starts()           # the command lines that were run
"""
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from utils import rdma_perf

TOOL = r'''#!%(python)s -S
import os, socket, sys, time
home = %(home)r
args = sys.argv[1:]
with open(home + "/starts", "a") as f:
    f.write(repr([os.path.basename(sys.argv[0])] + args) + "\n")
def err(*lines, code=1):
    sys.stderr.write("\n".join(lines) + "\n"); banner(); sys.exit(code)
values, flags, peer = {}, set(), None
WITH = {"-p", "-d", "-i", "-x", "-s", "-q", "-D", "-n", "-m", "-t", "--rx-depth", "-I", "-Q", "-S"}
ALONE = {"-F", "-a", "-b", "-e", "--report_gbits", "--cpu_util", "--ipv6-addr"}
mtu, qps = 1024, 1
def banner():
    print("-" * 87)
    for line in ("                    Send BW Test", " Number of qps   : %%d\t\tTransport type : IB" %% qps,
                 " Mtu             : %%d[B]" %% mtu, " Link type       : Ethernet", "-" * 87): print(line)
    for n in range(qps): print(" local address: LID 0000 QPN 0x%%04x PSN 0x499f4e" %% (0x11 + n))
    for n in range(qps): print(" remote address: LID 0000 QPN 0x%%04x PSN 0x7afa0e" %% (0x91 + n))
    print("-" * 87)
rest = list(args)
while rest:
    a = rest.pop(0)
    if a in WITH: values[a] = rest.pop(0)
    elif a in ALONE or a.startswith("--rate_limit="): flags.add(a)
    elif a.startswith("-"):
        sys.stderr.write("ib_send_bw: unrecognized option '%%s'\n Invalid Command or flag.\n" %% a)
        print("Usage:\n  ib_send_bw            start a server\n  -m  invalid or not found"); sys.exit(1)
    else: peer = a
port, qps = int(values["-p"]), int(values.get("-q", 1))
card = values.get("-d", "")
bad = os.path.join(home, "bad-" + card + ("-client" if peer else ""))
if os.path.exists(bad):
    seconds, *said = open(bad).read().splitlines(); time.sleep(float(seconds)); err(*said)
asked = int(values.get("-m", 1024))
if asked not in (256, 512, 1024, 2048, 4096):
    sys.stderr.write(" Invalid MTU - %%d \n Please choose mtu from {256,512,1024,2048,4096}\n Will run with the port active mtu - 3\n" %% asked)
elif asked > 1024: print("Requested mtu is higher than active mtu \nChanging to active mtu - 3")
else: mtu = asked
family = socket.AF_INET6 if "--ipv6-addr" in flags else socket.AF_INET
marker = home + "/listens-%%d" %% port
s = socket.socket(family)
if peer is None:
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try: s.bind(("", port)); s.listen(1)
    except OSError: err("Couldn't listen to port %%d" %% port, "Unable to open file descriptor for socket connection", " Unable to init the socket connection")
    print("* Waiting for client to connect... *"); open(marker, "w").close()
    c, _ = s.accept(); s.close(); os.unlink(marker); c.recv(1)
else:
    try: s.connect((peer, port))
    except OSError: err("Couldn't connect to %%s:%%d" %% (peer, port), "Unable to open file descriptor for socket connection", " Unable to init the socket connection")
    secs = 0 if os.path.basename(sys.argv[0]).endswith("_lat") else float(values.get("-D", 0))
    time.sleep(0.3 if os.path.exists(home + "/quick") else secs)
banner()
if os.path.basename(sys.argv[0]).endswith("_lat"):
    print(" #bytes #iterations    t_min[usec]    t_max[usec]  t_typical[usec]    t_avg[usec]    t_stdev[usec]   99%% percentile[usec]   99.9%% percentile[usec] ")
    print(" 2       %%s          2.54           6.15         2.78     	       2.79        	0.21   		5.11    		6.15   " %% values["-n"])
else:
    unit = "Gb" if "--report_gbits" in flags else "MB"
    print(" #bytes     #iterations    BW peak[%%s/sec]    BW average[%%s/sec]   MsgRate[Mpps]" %% (unit, unit))
    print(" 65536      5000             %%s              %%s   		   0.176" %% (("96.4", "95.4") if unit == "Gb" else ("1000.00", "1000.00")))
print("-" * 87)
'''


class Perftest:
    def __init__(self, home: Path):
        self.home = home

    def starts(self):
        """The command line of each perftest that was started."""
        try:
            return [eval(line) for line in (self.home / "starts").read_text().splitlines()]
        except OSError:
            return []

    def breaks(self, card, *lines, only_client=False, after=0):
        """perftest on this card ends, at once or later, and says these lines."""
        name = f"bad-{card}" + ("-client" if only_client else "")
        (self.home / name).write_text("\n".join((str(after), *lines)))

    def quick(self):
        (self.home / "quick").touch()

    def add_card(self, name, netdev, gids):
        """``gids`` {index: (gid, type)}; the other places are empty."""
        root = Path(rdma_perf._IB_SYSFS_ROOT) / name
        (root / "device/net" / netdev).mkdir(parents=True)
        port = root / "ports/1"
        for part in ("gids", "gid_attrs/types", "gid_attrs/ndevs"):
            (port / part).mkdir(parents=True)
        (port / "state").write_text("4: ACTIVE\n")
        for index in range(max(gids) + 2):
            gid, kind = gids.get(index, ("0000:" * 7 + "0000", None))
            (port / "gids" / str(index)).write_text(gid + "\n")
            if kind:
                (port / "gid_attrs/types" / str(index)).write_text(kind + "\n")
                (port / "gid_attrs/ndevs" / str(index)).write_text(netdev + "\n")


GIDS = {0: ("fe80:0000:0000:0000:0000:0000:0000:0001", "IB/RoCE v1"),
        1: ("fe80:0000:0000:0000:0000:0000:0000:0001", "RoCE v2"),
        3: ("0000:0000:0000:0000:0000:ffff:c000:020a", "RoCE v2")}


@pytest.fixture
def perftest(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in rdma_perf._SUPPORTED_TESTS.values():
        path = bin_dir / tool
        path.write_text(TOOL % {"python": sys.executable, "home": str(tmp_path)})
        path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setattr(rdma_perf, "_IB_SYSFS_ROOT", str(tmp_path / "sys"))
    monkeypatch.setattr(rdma_perf, "_is_listening",
                        lambda port: (tmp_path / f"listens-{port}").exists())
    monkeypatch.setattr(rdma_perf, "_query_ibv_devinfo", lambda name: {"port_mtus": {1: 1024}})
    monkeypatch.setattr(rdma_perf, "_jobs", {})
    monkeypatch.setattr(rdma_perf, "_versions", {
        (str(bin_dir / "ib_send_bw"), os.path.getmtime(bin_dir / "ib_send_bw")): "6.20"})
    fake = Perftest(tmp_path)
    fake.add_card("mlx5_0", "ens1f0np0", GIDS)
    fake.add_card("mlx5_1", "ens1f1np1", GIDS)
    yield fake
    for job_id in list(rdma_perf._jobs):
        rdma_perf.stop_perftest(job_id)


def ended(job_id, seconds=10):
    """The job when it has ended."""
    assert rdma_perf._jobs[job_id].ended.wait(seconds), "the test did not end"
    return rdma_perf.get_perftest_job(job_id)


def free_port():
    return rdma_perf._allocate_port()


def wait(what, seconds=5):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if what():
            return True
        time.sleep(.02)
    return False


def threads(prefix):
    return [t for t in threading.enumerate() if t.name.startswith(prefix)]
