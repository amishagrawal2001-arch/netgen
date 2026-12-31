#!/usr/bin/env python3
"""netgen from Python: send packets from one port to another and tell the loss.

It needs Python 3.8 or newer and nothing else. Nothing has to be installed.

  Look at a server. This changes nothing:
      python3 netgen_example.py http://tgen-1:5050

  Send 1000 packets per second for 10 seconds from ens1f0 to ens1f1:
      python3 netgen_example.py http://tgen-1:5050 --send ens1f0 --receive ens1f1

  The same with a VLAN, larger packets and a result for another program:
      python3 netgen_example.py http://tgen-1:5050 --send ens1f0 --receive ens1f1 \\
          --vlan 100 --size 1500 --pps 20000 --seconds 30 --json

  Receive on another netgen server, for example across a switch:
      python3 netgen_example.py http://tgen-1:5050 --send ens1f0 \\
          --receive-on http://tgen-2:5050 --receive ens1f0

  A server with a login: set NETGEN_AUTH_TOKEN, or give --token.

The exit code is 0 when every packet arrived, 1 when packets were lost, and 2
when the test could not run. So it can be a step of a CI job.

In a program of your own:

    from netgen_example import Netgen
    netgen = Netgen("http://tgen-1:5050")
    stream = netgen.start("ens1f0", "ens1f1", pps=1000, seconds=10)
    print(netgen.wait(stream))

A router with BGP on a port, for as long as the program needs it:

    router = netgen.add_router("ens1f0", "192.0.2.10/24", "192.0.2.1", vlan=100, bgp=(65001, 65100))
    print("BGP is up" if netgen.wait_for(router, "bgp") else "BGP is down")
    netgen.remove_router(router)
"""
import argparse
import ipaddress
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid


class NetgenError(Exception):
    """The server said no, or it can't be reached. The text says why."""


class Netgen:
    def __init__(self, server, token=""):
        if "://" not in server:
            server = "http://" + server
        self.server = server.rstrip("/")
        self.token = token or os.environ.get("NETGEN_AUTH_TOKEN", "")

    def call(self, method, path, body=None, timeout=30):
        """Any call of the API, with the answer as Python objects."""
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.server + path, data, headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as answer:
                return json.load(answer)
        except urllib.error.HTTPError as error:
            text = error.read().decode(errors="replace")
            try:        # the server says why in "error"
                why = json.loads(text).get("error") or text
            except (ValueError, AttributeError):
                why = "HTTP %s %s" % (error.code, error.reason)
            if error.code == 401:
                why += "\nThis server needs a login: set NETGEN_AUTH_TOKEN, or give --token."
            raise NetgenError(why) from None
        except ValueError:
            raise NetgenError("%s does not answer like a netgen server." % self.server) from None
        except OSError as error:
            raise NetgenError("%s can't be reached: %s"
                              % (self.server, getattr(error, "reason", error))) from None

    def ports(self):
        """The ports of the server by their names."""
        return {port["name"]: port for port in self.call("GET", "/api/interfaces")}

    def port(self, name):
        """One port, which has to be there and up."""
        ports = self.ports()
        if name not in ports:
            raise NetgenError("%s has no port %s. It has: %s"
                              % (self.server, name, ", ".join(sorted(ports))))
        if ports[name]["status"] != "up":
            raise NetgenError("Port %s of %s is down." % (name, self.server))
        return ports[name]

    def streams(self):
        """The streams that run, and those that ended in the last 5 minutes."""
        return self.call("GET", "/api/streams/stats")["active_streams"]

    def start(self, send, receive, pps=1000, seconds=10, size=512, vlan=None,
              source="198.18.0.1", destination="198.18.0.2", destination_mac=None,
              receive_on=None, name="python-example"):
        """Start a UDP stream. It ends by itself. Returns what wait() and stop()
        take. receive_on: the Netgen that has the receiving port, if it is
        another server. Behind a router, destination_mac is the MAC address of
        the router."""
        for address in (source, destination):
            try:
                ipaddress.IPv4Address(address)
            except ValueError:
                raise NetgenError("%s is not an IPv4 address." % address) from None
        if vlan is not None and not 1 <= vlan <= 4094:
            raise NetgenError("A VLAN is a number from 1 to 4094, not %s." % vlan)
        receiver = receive_on or self
        sending, receiving = self.port(send), receiver.port(receive)
        if send == receive and receiver is self:
            raise NetgenError("A port does not count its own packets. Take two ports.")
        stream = {
            "stream_id": str(uuid.uuid4()),
            "name": name,
            "enabled": True,                    # without this, it does not start
            "L3": "IPv4", "L4": "UDP",
            "VLAN": "Tagged" if vlan else "Untagged",
            "frame_type": "Fixed", "frame_size": size,
            "stream_rate_type": "Packets Per Second (PPS)", "stream_pps_rate": pps,
            "stream_duration_mode": "Seconds", "stream_duration_seconds": seconds,
            "flow_tracking_enabled": True,      # count what arrives
            "rx_port": receive,
            "protocol_data": {
                "mac": {"mac_source_address": sending["mac_address"],
                        "mac_destination_address":
                            destination_mac or receiving["mac_address"]},
                "ipv4": {"ipv4_source": source, "ipv4_destination": destination},
                "udp": {"udp_source_port": 5000, "udp_destination_port": 5001},
            },
        }
        if vlan:
            stream["protocol_data"]["vlan"] = {"vlan_id": vlan}
        if receiver is not self:                # a ticket lets this server count there
            stream["rx_elsewhere"] = {"url": receiver.server, "interface": receive,
                                      **receiver.call("POST", "/api/receive/ticket", {})}
        self.call("POST", "/api/traffic/start", {"streams": {send: [stream]}})
        return {"interface": send, "stream_id": stream["stream_id"]}

    def stop(self, stream):
        """End a stream before its time."""
        return self.call("POST", "/api/traffic/stop", {"streams": [stream]})

    def wait(self, stream, show=None):
        """Wait for the end of a stream. Returns its counts. "lost" is None when
        nobody could count, and "trouble" says why. show: called with the
        counts once a second."""
        while True:
            now = next((row for row in self.streams()
                        if row["stream_id"] == stream["stream_id"]), None)
            if now is None:
                raise NetgenError("The server does not know the stream any more.")
            if now["status"] == "Running" and now.get("last_error") and not now["tx_count"]:
                self.stop(stream)       # it can't send, and the server says why
            elif now["status"] != "Running":
                sent, received = now["tx_count"], now["rx_count"]
                not_counted = now.get("loss_not_measured") or now.get("loss_not_known")
                if not_counted or not sent:
                    received = lost = percent = None
                else:
                    lost = max(sent - received, 0)
                    percent = round(100 * lost / sent, 4)
                return {"sent": sent, "received": received, "lost": lost, "loss_percent": percent,
                        "receiver_too_slow": bool(now.get("rx_too_slow")),
                        "trouble": now.get("last_error") or not_counted}
            elif show:
                show(now)
            time.sleep(1)

    def add_router(self, port, address, gateway, vlan=None, bgp=None, ospf_area=None,
                   name="python-router"):
        """Put an emulated router on a port. address: like "192.0.2.10/24".
        bgp: (its AS, the AS of the gateway), and the gateway is its neighbor.
        ospf_area: like "0.0.0.0". Returns what wait_for() and
        remove_router() take."""
        try:
            if "/" not in address:
                raise ValueError
            own = ipaddress.IPv4Interface(address)
        except ValueError:
            raise NetgenError("%s is not an IPv4 address with a mask, "
                              "like 192.0.2.10/24." % address) from None
        router = {"device_id": str(uuid.uuid4()), "device_name": name,
                  "interface": port, "vlan": str(vlan or 0),
                  "ipv4": str(own.ip), "ipv4_mask": str(own.network.prefixlen),
                  "ipv4_gateway": gateway, "protocols": []}
        if bgp:
            router["protocols"].append("BGP")
            router["bgp_config"] = {"bgp_asn": bgp[0], "bgp_remote_asn": bgp[1],
                                    "bgp_neighbor_ipv4": gateway,
                                    "bgp_update_source_ipv4": str(own.ip), "ipv4_enabled": True}
        if ospf_area is not None:
            router["protocols"].append("OSPF")
            router["ospf_config"] = {"area_id": ospf_area, "ipv4_enabled": True}
        self.call("POST", "/api/device/apply", router, timeout=180)
        return router["device_id"]

    def wait_for(self, router, protocol="bgp", seconds=90):
        """Wait until "bgp", "ospf" or "isis" of a router has a neighbor.
        Returns False when it has none after this time."""
        end = time.time() + seconds
        while True:
            now = self.call("GET", "/api/%s/status/%s" % (protocol, router), timeout=60)
            now = now.get(protocol + "_status") if protocol != "bgp" else now
            if now and now.get(protocol + "_established"):
                return True
            if time.time() > end:
                return False
            time.sleep(2)

    def remove_router(self, router):
        return self.call("POST", "/api/device/remove", {"device_id": router}, timeout=180)


def look(netgen):
    health = netgen.call("GET", "/api/health")
    print("netgen %s on %s\n" % (health.get("netgen_version", "?"), netgen.server))
    print("%-18s %-6s %10s  %s" % ("Port", "Link", "Speed", "MAC address"))
    for name, port in sorted(netgen.ports().items()):
        speed = port.get("speed") or 0
        print("%-18s %-6s %10s  %s" % (name, port["status"], "%g Gbit/s" % (speed / 1000)
                                       if speed > 0 else "-", port["mac_address"]))
    streams = [row for row in netgen.streams() if row["status"] == "Running"]
    print("\nStreams that run: %d" % len(streams))
    for row in streams:
        print("  %s on %s: %s sent" % (row["stream_name"], row["interface"], row["tx_count"]))
    print("\nTo send packets, add --send PORT --receive PORT.")


def main():
    parser = argparse.ArgumentParser(description="Send packets with netgen and tell the loss.")
    parser.add_argument("server", help="for example http://tgen-1:5050")
    parser.add_argument("--send", metavar="PORT", help="port that sends")
    parser.add_argument("--receive", metavar="PORT", help="port that receives")
    parser.add_argument("--receive-on", metavar="SERVER", help="the server of that port, if it is another one")
    parser.add_argument("--pps", type=int, default=1000, help="packets per second (1000)")
    parser.add_argument("--seconds", type=int, default=10, help="how long (10)")
    parser.add_argument("--size", type=int, default=512, help="bytes of a packet (512)")
    parser.add_argument("--vlan", type=int, help="VLAN tag, 1 to 4094")
    parser.add_argument("--source", default="198.18.0.1", help="IPv4 address that sends")
    parser.add_argument("--destination", default="198.18.0.2", help="IPv4 address that receives")
    parser.add_argument("--destination-mac", help="MAC address of the router, if there is one between the ports")
    parser.add_argument("--token", default="", help="login token of the server or servers")
    parser.add_argument("--json", action="store_true", help="print only the result, as JSON")
    asked = parser.parse_args()
    if bool(asked.send) != bool(asked.receive):
        parser.error("--send and --receive go together")
    if asked.pps < 1 or asked.seconds < 1:
        parser.error("--pps and --seconds start at 1")

    netgen = Netgen(asked.server, asked.token)
    if not asked.send:
        look(netgen)
        return 0

    def say(text):
        if not asked.json:
            print(text, flush=True)

    stream = netgen.start(asked.send, asked.receive, asked.pps, asked.seconds, asked.size,
                          asked.vlan, asked.source, asked.destination, asked.destination_mac,
                          Netgen(asked.receive_on, asked.token) if asked.receive_on else None)
    say("Sending %d packets per second from %s to %s for %d seconds. Ctrl+C ends it."
        % (asked.pps, asked.send, asked.receive, asked.seconds))
    try:
        result = netgen.wait(stream, lambda now: say(
            "  sent %-10d received %d" % (now["tx_count"], now["rx_count"])))
    except KeyboardInterrupt:
        netgen.stop(stream)
        result = netgen.wait(stream)

    if asked.json:
        print(json.dumps(result))
    elif not result["sent"]:
        say("\nNothing was sent.")
    elif result["lost"] is None:
        say("\nSent %d. What arrived is not known." % result["sent"])
    else:
        say("\nSent %(sent)d, received %(received)d, lost %(lost)d (%(loss_percent)s %%)" % result)
    if result["trouble"]:
        print(result["trouble"], file=sys.stderr)
    if result["receiver_too_slow"]:
        print("The server was too slow to count all of them: not each of these was "
              "lost on the way. Send fewer packets per second.", file=sys.stderr)
    if result["lost"] is None:
        return 2
    return 1 if result["lost"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except NetgenError as error:
        print("netgen: %s" % error, file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(2)
