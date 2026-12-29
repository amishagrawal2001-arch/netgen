"""tx_worker.c and rx_worker.c, compiled for this computer without DPDK and run
with the card of dpdk_standin/. For tests of what the two programs really do."""
import atexit
import functools
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCES = HERE.parent / "resources" / "dpdk"
COMPILER = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
OPTIONS = {"--src-mac": "02:00:00:00:00:01", "--dst-mac": "02:00:00:00:00:02",
           "--src-ip": "10.0.0.1", "--dst-ip": "10.0.0.2", "--src-port": 1234,
           "--dst-port": 4791, "--size": 64, "--pps": 1000, "--stream-id": "one"}

PCI = "0000:01:00.0"

if sys.platform == "win32":
    COMPILER = None


@functools.lru_cache(maxsize=None)
def program(name, flags=("-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=all")):
    """The path of the compiled tx_worker or rx_worker."""
    folder = Path(tempfile.mkdtemp(prefix="netgen-dpdk-"))
    atexit.register(shutil.rmtree, folder, True)
    source = SOURCES / name / f"{name}.c"
    for header in re.findall(r"<(rte_\w+\.h)>", source.read_text(encoding="utf-8")):
        (folder / header).write_text('#include "standin.h"\n')
    if sys.platform == "darwin":        # Linux has this file
        (folder / "endian.h").write_text(
            "#include <libkern/OSByteOrder.h>\n"
            "#define htobe32 OSSwapHostToBigInt32\n#define htobe64 OSSwapHostToBigInt64\n")
    command = [COMPILER, "-std=c11", "-Wall", "-Werror=implicit-function-declaration",
               "-Werror=unused-result", "-Werror=incompatible-pointer-types",
               "-Dioctl=standin_ioctl", "-DLINUX_IOCTL=standin_ioctl", "-DDRIVER_IOCTL=driver_ioctl",
               '-DMTU_NOTE="notes/mtu-"', "-Dif_indextoname=standin_if_indextoname",
               '-DSYS_NODES="node"', '-DSYS_PCI="pci"', '-DSYS_NET="net"',
               f"-I{folder}", f"-I{HERE / 'dpdk_standin'}", str(source),
               str(HERE / "dpdk_standin" / "standin.c"), "-lpthread", "-o", str(folder / name)]
    built = subprocess.run(command + list(flags), capture_output=True, text=True)
    if built.returncode:        # not every system has the sanitizers
        built = subprocess.run(command, capture_output=True, text=True)
    assert built.returncode == 0, built.stderr
    return str(folder / name)


class Run:
    """A run of one of the programs. ``card`` says what the card is like:
    see standin.c, without the CARD_ of the names."""

    def __init__(self, name, options, lcores, card, frames=None, binary=None):
        self.folder = Path(tempfile.mkdtemp(prefix="netgen-dpdk-run-"))
        env = {k: v for k, v in os.environ.items() if not k.startswith("CARD")}
        env.update(ASAN_OPTIONS="detect_leaks=0", CARD_LOG=str(self.folder / "log"),
                   CARD_TX=str(self.folder / "tx.pcap"))
        if frames is not None:
            write_pcap(self.folder / "rx.pcap", frames)
            env["CARD_RX"] = str(self.folder / "rx.pcap")
        for key, value in card.items():
            if value is None:
                continue
            env["CARD" if key == "card" else f"CARD_{key}".upper()] = str(value)
        if "memory_mb" in card:
            pages = self.folder / "node/node0/hugepages/hugepages-2048kB/free_hugepages"
            pages.parent.mkdir(parents=True)
            pages.write_text(f"{int(card['memory_mb'] / 2.1)}\n")
        if "vlan_mtu" in card:
            (self.folder / "net/ens1").mkdir(parents=True)
            (self.folder / "net/ens1/upper_vlan7").symlink_to("../vlan7")
        # What the programs of one server share
        shared = Path(card["mtu_file"]).parent if "mtu_file" in card else self.folder / "own"
        shared.mkdir(exist_ok=True)
        (self.folder / "notes").symlink_to(shared)
        eal = ["-l", ",".join(str(n) for n in range(lcores))]
        if "driver" in card:
            (self.folder / "pci" / PCI).mkdir(parents=True)
            (self.folder / "pci" / PCI / "driver").symlink_to(f"../../../bus/pci/drivers/{card['driver']}")
            eal += ["-a", PCI]
        words = [str(w) for pair in options.items() for w in pair if w is not None]
        self.process = subprocess.Popen(
            [binary or program(name), *eal, "--", *words],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=self.folder)

    def runs(self, seconds=0.0):
        """Waits until the port was started, and then so long."""
        log, give_up_at = self.folder / "log", time.monotonic() + 20
        while (self.process.poll() is None and time.monotonic() < give_up_at
               and not (log.exists() and "\nstart\n" in log.read_text())):
            time.sleep(0.01)
        time.sleep(seconds)

    def stop(self, after=0.0, sig=signal.SIGINT):
        self.runs(after)
        self.process.send_signal(sig)
        return self.end()

    def end(self):
        """Waits for the end, and reads what came of it."""
        try:
            self.out, self.err = self.process.communicate(timeout=30)
        finally:
            self.process.kill()
        self.rc = self.process.returncode
        log, tx = self.folder / "log", self.folder / "tx.pcap"
        self.log = log.read_text().splitlines() if log.exists() else []
        self.frames = read_pcap(tx) if tx.exists() else []
        shutil.rmtree(self.folder, True)
        return self

    @property
    def seconds(self):
        """from the start of the port to its stop"""
        return next(float(line.split()[1]) for line in self.log if line.startswith("ran "))

    # -- of tx_worker
    @property
    def final(self):
        """(sent, dropped) of the last line"""
        m = re.search(r"^STAT_FINAL stream=\S+ tx=(\d+) drop=(\d+) tx_cores=\d+", self.out, re.M)
        assert m, (self.rc, self.out, self.err, self.log)
        return int(m[1]), int(m[2])

    # -- of rx_worker
    @property
    def summary(self):
        lines = [json.loads(line) for line in self.out.splitlines() if line.startswith("{")]
        assert lines and lines[-1].get("final"), (self.rc, self.out, self.err, self.log)
        return lines[-1]


def send(card=None, cores=1, binary=None, **options):
    """Starts tx_worker. ``dst_port=5`` is --dst-port 5, None leaves it out,
    and True is for an option without a value. It has its own clock: to stop
    it, give ``stop_after`` with the card."""
    given = dict(OPTIONS)
    for key, value in options.items():
        given[f"--{key.replace('_', '-')}"] = value
    given = {k: None if v is True else v for k, v in given.items() if v is not None}
    if cores > 1:
        given["--tx-cores"] = cores
    return Run("tx_worker", given, cores + 1, {"clock": "own", **(card or {})}, binary=binary)


def receive(frames, card=None, queues=1, lcores=None, **options):
    given = {"--stream-id": "one", "--rx-queues": queues}
    given.update({f"--{key.replace('_', '-')}": value for key, value in options.items()})
    return Run("rx_worker", given, lcores or queues + 1, card or {}, frames=frames)


def read_pcap(path):
    """[(second, bytes)]"""
    data, at, frames = path.read_bytes(), 24, []
    while at + 16 <= len(data):
        s, ns, length, _ = struct.unpack_from("<IIII", data, at)
        frames.append((s + ns / 1e9, data[at + 16:at + 16 + length]))
        at += 16 + length
    return frames


def write_pcap(path, frames):
    with open(path, "wb") as f:
        f.write(struct.pack("<IHHiIII", 0xa1b23c4d, 2, 4, 0, 0, 65535, 1))
        for frame in frames:
            f.write(struct.pack("<IIII", 0, 0, len(frame), len(frame)) + frame)


def _sum(data):
    total = sum(struct.unpack(f"!{(len(data) + 1) // 2}H", data + b"\0" * (len(data) % 2)))
    while total >> 16:
        total = (total & 0xffff) + (total >> 16)
    return total


def checksums(frame):
    """What a receiver finds: (IP is right, UDP is right). None for UDP: not used."""
    ip = frame[18 if frame[12:14] == b"\x81\x00" else 14:]
    head, udp = ip[:20], ip[20:struct.unpack("!H", ip[2:4])[0]]
    if udp[6:8] == b"\0\0":
        return _sum(head) == 0xffff, None
    pseudo = ip[12:20] + b"\0\x11" + struct.pack("!H", len(udp))
    return _sum(head) == 0xffff, _sum(pseudo + udp) == 0xffff


def udp_frame(length, src_port=1234, dst_port=4791, vlan=None):
    """A frame of ``length`` bytes from 10.0.0.1 to 10.0.0.2."""
    head = bytes.fromhex("020000000002020000000001")
    if vlan is not None:
        head += struct.pack("!HH", 0x8100, vlan)
    head += b"\x08\x00"
    size = length - len(head)
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, size, 0, 0, 64, 17, 0, bytes([10, 0, 0, 1]), bytes([10, 0, 0, 2]))
    return head + ip + struct.pack("!HHHH", src_port, dst_port, size - 20, 0) + bytes(size - 28)
