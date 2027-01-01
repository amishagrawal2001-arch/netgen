#!/usr/bin/env python3
"""A switch for tests: it answers gNMI like a real one, as far as Telegraf asks.

    python3 gnmi_switch.py --port 32767 --user telemetry --password secret \
        --control 8901 --name switch-a

It needs Python and scapy (for the compressed headers of HTTP/2), no gRPC. Its
ports count what the control page says:

    curl 'localhost:8901/set?port=et-0/0/1&in_pps=1000000'
    curl 'localhost:8901/set?port=et-0/0/2&out_pps=997000&queue=3&drop_pps=3000'
    curl 'localhost:8901/set?silent=1'          sends nothing any more
    curl 'localhost:8901/set?hide=qos'          has no such data
    curl 'localhost:8901/set?refuse=qos'        ends a request that asks for it
    curl 'localhost:8901/set?late=12'           asked for more than 3 paths at once, it sends
                                                all but the ports only after 12 s
    curl 'localhost:8901/set?skip=2'            leaves the next two values out
    curl 'localhost:8901/set?on_change=0'       can't report a change by itself
    curl 'localhost:8901/set?slow=2.5'          reports a change of BGP only after 2.5 s
    curl 'localhost:8901/set?bgp=IDLE&neighbor_address=192.0.2.1'
    curl 'localhost:8901/add?port=et-0/0/1&in_pkts=1200000000'
    curl 'localhost:8901/state'
"""
import argparse
import json
import socket
import socketserver
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlparse

PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
DATA, HEADERS, RESET, SETTINGS, PING, GOAWAY, WINDOW, MORE = 0, 1, 3, 4, 6, 7, 8, 9


# ─── protobuf, only what gNMI needs ──────────────────────────────────────────

def varint(n):
    out = b""
    n &= (1 << 64) - 1
    while True:
        n, low = n >> 7, n & 0x7F
        out += bytes([low | (0x80 if n else 0)])
        if not n:
            return out


def number(field, n):
    return varint(field << 3) + varint(int(n))


def block(field, data):
    data = data.encode() if isinstance(data, str) else data
    return varint(field << 3 | 2) + varint(len(data)) + data


def read_varint(data, at):
    n = shift = 0
    while True:
        n |= (data[at] & 0x7F) << shift
        shift, at = shift + 7, at + 1
        if not data[at - 1] & 0x80:
            return n, at


def fields(data):
    """[(field, value)] of a message; a value is a number or bytes."""
    at, out = 0, []
    while at < len(data):
        key, at = read_varint(data, at)
        kind = key & 7
        if kind == 0:
            value, at = read_varint(data, at)
        elif kind == 2:
            size, at = read_varint(data, at)
            value, at = data[at:at + size], at + size
        else:
            size = {1: 8, 5: 4}[kind]
            value, at = data[at:at + size], at + size
        out.append((key >> 3, value))
    return out


def path_of(elements):
    """[(name, {key: value})] as a gNMI Path"""
    out = b""
    for name, keys in elements:
        elem = block(1, name) + b"".join(
            block(2, block(1, k) + block(2, v)) for k, v in keys.items())
        out += block(3, elem)
    return out


def typed(value):
    if isinstance(value, bool):
        return number(4, value)
    if isinstance(value, int):
        return number(3, value)
    if isinstance(value, float):
        return varint(14 << 3 | 1) + struct.pack("<d", value)
    return block(1, str(value))


# ─── what the switch has ─────────────────────────────────────────────────────

class Switch:
    def __init__(self, name, ports=8):
        self.name, self.lock = name, threading.Lock()
        self.silent, self.hide, self.refuse, self.late = False, set(), set(), 0.0
        self.skip, self.on_change, self.slow = 0, True, 0.0
        self.before = {}            # {neighbour: (its state of before, until when that is said)}
        self.asked, self.neighbors, self.bgp = [], {}, {"192.0.2.1": "ESTABLISHED"}
        self.addresses = {}         # {neighbour: its management address}
        self.at = time.time()
        self.ports = {f"et-0/0/{n}": {
            "ifindex": 500 + n, "up": True, "in_pps": 0.0, "out_pps": 0.0,
            "in_pkts": 0.0, "out_pkts": 0.0, "in_errors": 0.0, "size": 1000,
            "pause_pps": 0.0, "pause": 0.0,
            "queues": {q: {"drop_pps": 0.0, "drops": 0.0, "sent": 0.0}
                       for q in (0, 3, 4, 7)}} for n in range(ports)}

    def count_on(self):
        with self.lock:
            now = time.time()
            past, self.at = now - self.at, now
            for port in self.ports.values():
                port["in_pkts"] += port["in_pps"] * past
                port["out_pkts"] += port["out_pps"] * past
                port["pause"] += port["pause_pps"] * past
                port["queues"][0]["sent"] = port["out_pkts"]
                for queue in port["queues"].values():
                    queue["drops"] += queue["drop_pps"] * past

    def set(self, wanted):
        self.count_on()
        for key in ("hide", "refuse"):
            if key in wanted:
                setattr(self, key, set(filter(None, wanted[key].split(","))))
        for key in ("late", "slow"):
            if key in wanted:
                setattr(self, key, float(wanted[key]))
        if "skip" in wanted:
            self.skip = int(wanted["skip"])
        if "on_change" in wanted:
            self.on_change = wanted["on_change"] == "1"
        if "silent" in wanted:
            self.silent = wanted["silent"] == "1"
        if "bgp" in wanted:
            address = wanted.get("neighbor_address", "192.0.2.1")
            waits = self.before.get(address, ("", 0))[1] > time.time()
            if self.bgp.get(address) not in (None, wanted["bgp"]) and not waits:
                self.before[address] = self.bgp[address], time.time() + self.slow
            self.bgp[address] = wanted["bgp"]
        port = self.ports.get(wanted.get("port", ""))
        if port:
            queue = port["queues"].get(int(wanted.get("queue", 0)))
            if "neighbor" in wanted:
                self.neighbors[wanted["port"]] = (
                    wanted["neighbor"], wanted.get("neighbor_port", ""))
            for key, value in wanted.items():
                if key == "up":
                    port["up"] = value == "1"
                elif key in ("drop_pps", "drops"):
                    queue[key] = float(value)
                elif key in port and key != "queues":
                    port[key] = float(value)

    def add(self, wanted):
        """Counts that are there at once."""
        self.count_on()
        port = self.ports[wanted["port"]]
        for key, value in wanted.items():
            if key == "drops":
                port["queues"][int(wanted.get("queue", 0))]["drops"] += float(value)
            elif key in ("in_pkts", "out_pkts", "in_errors", "pause"):
                port[key] += float(value)

    def everything(self):
        """[(elements up to the parent, {leaf: value})]"""
        self.count_on()
        out = [([("system", {}), ("state", {})], {"hostname": self.name})]
        for name, p in self.ports.items():
            here = [("interfaces", {}), ("interface", {"name": name})]
            out.append((here + [("state", {})], {
                "ifindex": int(p["ifindex"]), "oper-status": "UP" if p["up"] else "DOWN",
                "name": name}))
            dropped = sum(q["drops"] for q in p["queues"].values())
            out.append((here + [("state", {}), ("counters", {})], {
                "in-pkts": int(p["in_pkts"]), "out-pkts": int(p["out_pkts"]),
                "in-octets": int(p["in_pkts"] * p["size"]),
                "out-octets": int(p["out_pkts"] * p["size"]),
                "in-errors": int(p["in_errors"]), "out-errors": 0,
                "in-discards": 0, "out-discards": int(dropped)}))
            out.append((here + [("ethernet", {}), ("state", {}), ("counters", {})], {
                "in-mac-pause-frames": int(p["pause"]), "out-mac-pause-frames": 0}))
            for q, queue in p["queues"].items():
                out.append(([("qos", {}), ("interfaces", {}),
                             ("interface", {"interface-id": name}), ("output", {}),
                             ("queues", {}), ("queue", {"name": str(q)}),
                             ("state", {})], {
                    "transmit-pkts": int(queue["sent"]),
                    "dropped-pkts": int(queue["drops"])}))
            if name in self.neighbors:
                who, port = self.neighbors[name]
                out.append(([("lldp", {}), ("interfaces", {}),
                             ("interface", {"name": name}), ("neighbors", {}),
                             ("neighbor", {"id": "1"}), ("state", {})], {
                    "system-name": who, "port-id": port,
                    "management-address": self.addresses.get(who, "192.0.2.250"),
                    "system-description": "A switch"}))
        for address, state in self.bgp.items():
            old, until = self.before.get(address, ("", 0))
            state = old if time.time() < until else state
            out.append(([("network-instances", {}),
                         ("network-instance", {"name": "default"}), ("protocols", {}),
                         ("protocol", {"identifier": "BGP", "name": "BGP"}), ("bgp", {}),
                         ("neighbors", {}), ("neighbor", {"neighbor-address": address}),
                         ("state", {})], {"session-state": state}))
        for n, busy in enumerate((12, 9)):
            out.append(([("components", {}), ("component", {"name": f"CPU{n}"}),
                         ("cpu", {}), ("utilization", {}), ("state", {})],
                        {"instant": busy}))
        return out

    def notifications(self, wanted, late=False):
        """The answers for the paths in `wanted`, each a list of names."""
        now = time.time_ns()
        for parent, leaves in self.everything():
            names = [name for name, _keys in parent]
            if names[0] in self.hide or "/".join(names) in self.hide:
                continue
            chosen = {leaf: value for leaf, value in leaves.items() if any(
                (names + [leaf])[:len(path)] == path for path in wanted)}
            if chosen and names[:2] == ["interfaces", "interface"] and "counters" in names:
                # A real one sends this too, under a path that nobody asked for.
                name = dict(parent)["interface"]
                yield block(1, number(1, now) + block(2, path_of(
                    [("interfaces", {}), ("interface", name), ("state", {})])) + block(
                        4, block(1, path_of([("high-speed", {})])) + block(3, typed(400000))))
            if chosen and not (late and names[0] != "interfaces"):
                yield block(1, number(1, now) + block(2, path_of(parent)) + b"".join(
                    block(4, block(1, path_of([(leaf, {})])) + block(3, typed(value)))
                    for leaf, value in chosen.items()))


# ─── gRPC over HTTP/2 ────────────────────────────────────────────────────────

def plain(name, value):
    """A header that needs no compression table."""
    return b"\x10" + bytes([len(name)]) + name.encode() + \
        bytes([len(value)]) + value.encode()


class Session(socketserver.BaseRequestHandler):
    def exactly(self, size):
        data = b""
        while len(data) < size:
            more = self.request.recv(size - len(data))
            if not more:
                raise ConnectionError
            data += more
        return data

    def send(self, kind, flags, stream, data=b""):
        with self.sending:
            self.request.sendall(struct.pack(">I", len(data))[1:] + bytes([kind, flags])
                                 + struct.pack(">I", stream) + data)

    def message(self, stream, data):
        data = b"\0" + struct.pack(">I", len(data)) + data
        with self.room:
            while self.window < len(data) and not self.over.is_set():
                self.room.wait(1)
            self.window -= len(data)
        for at in range(0, len(data), 16384):
            self.send(DATA, 0, stream, data[at:at + 16384])

    def end(self, stream, code, text):
        head = b"" if stream in self.answered else \
            b"\x88" + plain("content-type", "application/grpc")
        self.answered.add(stream)
        self.send(HEADERS, 5, stream, head + plain("grpc-status", str(code))
                  + plain("grpc-message", text))

    def handle(self):
        from scapy.contrib import http2
        self.sending, self.over = threading.Lock(), threading.Event()
        self.room, self.window = threading.Condition(), 65535
        self.answered, self.streams = set(), {}
        table = http2.HPackHdrTable()
        self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            if self.exactly(len(PREFACE)) != PREFACE:
                return
            self.send(SETTINGS, 0, 0)
            while True:
                head = self.exactly(9)
                size, kind, flags = int.from_bytes(head[:3], "big"), head[3], head[4]
                stream = int.from_bytes(head[5:], "big") & 0x7FFFFFFF
                data = self.exactly(size)
                if kind == SETTINGS and not flags & 1:
                    for at in range(0, size, 6):
                        key, value = struct.unpack(">HI", data[at:at + 6])
                        if key == 4:
                            with self.room:
                                self.window += value - 65535
                                self.room.notify_all()
                    self.send(SETTINGS, 1, 0)
                elif kind == PING and not flags & 1:
                    self.send(PING, 1, 0, data)
                elif kind == WINDOW:
                    with self.room:
                        # One stream has nearly all of it: count them as one.
                        if stream:
                            self.window += struct.unpack(">I", data)[0]
                        self.room.notify_all()
                elif kind == HEADERS:
                    frame = http2.H2Frame(head + data)
                    said = table.gen_txt_repr(frame.payload.hdrs)
                    self.streams[stream] = {
                        "headers": dict(line.split(": ", 1) if not line.startswith(":")
                                        else line.split(" ", 1)
                                        for line in said.splitlines() if " " in line),
                        "data": b"", "began": False}
                elif kind == DATA and stream in self.streams:
                    call = self.streams[stream]
                    call["data"] += data
                    self.send(WINDOW, 0, 0, struct.pack(">I", max(1, size)))
                    if len(call["data"]) >= 5 and not call["began"]:
                        size = struct.unpack(">I", call["data"][1:5])[0]
                        if len(call["data"]) >= 5 + size:
                            call["began"] = True
                            threading.Thread(target=self.answer, daemon=True, args=(
                                stream, call, call["data"][5:5 + size])).start()
                elif kind == RESET:
                    self.streams.pop(stream, None)
                elif kind == GOAWAY:
                    return
        except (ConnectionError, OSError):
            pass
        finally:
            self.over.set()

    def answer(self, stream, call, request):
        switch, wanted = self.server.switch, []
        said = {k.lower(): v for k, v in call["headers"].items()}
        try:
            if (said.get("username"), said.get("password")) != self.server.login:
                return self.end(stream, 16, "authentication failed")
            asked = dict(fields(request)).get(1)
            every, modes = 10.0, set()
            for field, value in fields(asked or b""):
                if field == 2:
                    one = dict(fields(value))
                    wanted.append([dict(fields(elem))[1].decode() for f, elem in
                                   fields(one.get(1, b"")) if f == 3])
                    modes.add(one.get(2, 0))
                    every = min(every, one.get(3, 10 ** 10) / 1e9) or 1.0
            switch.asked.append(["/" + "/".join(path) for path in wanted])
            wrong = [path for path in wanted if path and path[0] in switch.refuse]
            if wrong:
                return self.end(stream, 3, "Unsupported subscription path, /" + "/".join(wrong[0]))
            if 1 in modes and not switch.on_change:
                return self.end(stream, 3, "ON_CHANGE is not supported for this path")
            self.answered.add(stream)
            self.send(HEADERS, 4, stream, b"\x88" + plain("content-type", "application/grpc"))
            if modes == {1}:
                return self.changes(stream, switch, wanted)
            first, began = True, time.monotonic()
            while not self.over.is_set() and stream in self.streams:
                counts = any("counters" in path for path in wanted)
                if counts and switch.skip > 0:
                    switch.skip -= 1
                elif not switch.silent:
                    late = len(wanted) > 3 and time.monotonic() - began < switch.late
                    for one in switch.notifications(wanted, late):
                        self.message(stream, one)
                if first:
                    self.message(stream, number(3, 1))
                    first = False
                self.over.wait(every)
        except (ConnectionError, OSError):
            pass


    def changes(self, stream, switch, wanted):
        """All values once, then each when it changes."""
        known = {}
        while not self.over.is_set() and stream in self.streams:
            for one in switch.notifications(wanted):
                what = fields(fields(one)[0][1])[1:]        # without the time
                key = what[0][1]                            # the path up to the values
                if known.get(key) != what and not switch.silent:
                    self.message(stream, one)
                known[key] = what
            if not known.get("synced"):
                self.message(stream, number(3, 1))
                known["synced"] = True
            self.over.wait(0.02)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True


def control(switch):
    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlparse(self.path)
            wanted = dict(parse_qsl(url.query, keep_blank_values=True))
            try:
                if url.path in ("/set", "/add"):
                    getattr(switch, url.path[1:])(wanted)
                switch.count_on()
                said, code = {"ports": switch.ports, "asked": switch.asked[-5:]}, 200
            except (KeyError, ValueError) as exc:
                said, code = {"error": repr(exc)}, 400
            body = json.dumps(said).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass
    return Page


def start(port=0, user="telemetry", password="secret", name="switch-a", control_port=None,
          listen="127.0.0.1"):
    """(server, switch): it runs in threads of this program."""
    server = Server((listen, port), Session)
    server.switch, server.login = Switch(name), (user, password)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if control_port is not None:
        page = ThreadingHTTPServer(("127.0.0.1", control_port), control(server.switch))
        threading.Thread(target=page.serve_forever, daemon=True).start()
    return server, server.switch


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--port", type=int, default=32767)
    args.add_argument("--listen", default="127.0.0.1")
    args.add_argument("--user", default="telemetry")
    args.add_argument("--password", default="secret")
    args.add_argument("--name", default="switch-a")
    args.add_argument("--control", type=int, default=8901)
    given = args.parse_args()
    start(given.port, given.user, given.password, given.name, given.control, given.listen)
    print(f"{given.name} answers gNMI on {given.listen}:{given.port}", flush=True)
    while True:
        time.sleep(3600)
