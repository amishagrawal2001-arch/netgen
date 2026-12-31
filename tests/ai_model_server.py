"""A language model that says what a test wants: Ollama and a cloud AI at one
address, without a model. And the devices and streams of a netgen server that
Netgen AI is asked about."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Model:
    """says: a text, a dict (sent as JSON), or a function of the messages."""

    def __init__(self, says="Fine.", models=("llama3.2:latest",)):
        self.says, self.models, self.asked = says, list(models), []
        self.refuses = None         # (code, words)
        self.loaded = []            # [{"name", "size", "size_vram"}]: what is in memory
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def _send(self, said, code=200):
                data = said if isinstance(said, bytes) else json.dumps(said).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._send({"/api/version": {"version": "0.1"},
                            "/api/tags": {"models": [{"name": m, "size": n} for n, m in enumerate(outer.models)]},
                            "/api/ps": {"models": outer.loaded},
                            "/v1/models": {"data": [{"id": "gpt-4o"}]}}[self.path])

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.asked.append((self.path, body))
                if outer.refuses:
                    return self._send({"error": {"message": outer.refuses[1]}}, outer.refuses[0])
                says = outer.says(body["messages"]) if callable(outer.says) else outer.says
                text = says if isinstance(says, str) else json.dumps(says)
                half = len(text) // 2
                if self.path == "/api/chat":
                    lines = [{"message": {"content": p}} for p in (text[:half], text[half:])] + [{"done": True}]
                    return self._send(b"".join(json.dumps(x).encode() + b"\n" for x in lines))
                pieces = [{"choices": [{"delta": {"content": p}}]} for p in (text[:half], text[half:])]
                self._send(b"".join(b"data: " + json.dumps(p).encode() + b"\n\n" for p in pieces) + b"data: [DONE]\n\n")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def sent(self):
        """All the words of the last question"""
        return "\n".join(m["content"] for m in self.asked[-1][1]["messages"])

    def close(self):
        self.server.shutdown()


def device(name, up=True, gateway=True, **more):
    """A row of the database: a router with BGP"""
    n = sum(map(ord, name)) % 200
    return {"device_id": f"id-{name}", "device_name": name, "device_type": "frr_container", "status": "Running",
            "interface": "ens1f0", "vlan": "101", "ipv4_address": f"192.0.2.{n}", "ipv4_mask": "24",
            "ipv4_gateway": "192.0.2.254", "protocols": ["BGP"], "arp_gateway_resolved": gateway,
            "arp_ipv4_resolved": gateway, "arp_status": "Resolved" if gateway else "Failed",
            "last_arp_check": "2026-01-01T00:00:00+00:00",
            "bgp_config": {"bgp_asn": 65001, "bgp_neighbor_ipv4": "192.0.2.254", "bgp_remote_asn": 65100,
                           "ipv4_enabled": True},
            "bgp_ipv4_established": up, "bgp_established": up, "bgp_ipv4_state": "Established" if up else "Active",
            "bgp_neighbors": [{"neighbor_ip": "192.0.2.254", "neighbor_as": 65100,
                               "state": "Established" if up else "Active"}], **more}


def stream(name, sent=1000, received=1000, status="Stopped", **more):
    return {"stream_id": f"s-{name}", "stream_name": name, "interface": "ens1f0", "rx_interface": "ens1f1",
            "status": status, "tx_count": sent, "rx_count": received or 0, "tx_rate": 0, "rx_rate": 0,
            "flow_tracking_enabled": received is not None, **more}


PORTS = [{"name": "ens1f0", "operstate": "up", "status": "up", "speed": 100000},
         {"name": "ens1f1", "operstate": "up", "status": "up", "speed": 100000},
         {"name": "ens1f2", "operstate": "down", "status": "down", "speed": 100000}]
