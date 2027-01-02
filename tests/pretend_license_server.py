"""A small license server for tests: sign-in, check-in, and the keys of locked
packages. It answers like the real one, over real http on this computer."""
from __future__ import annotations

import datetime
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from utils import package_lock

SECRET = bytes(range(32))
EMAIL, PASSWORD = "pat@example.com", "pretend"


class LicenseServer:
    def __init__(self, **state):
        self.secret = SECRET            # of the release build
        self.refuse = ""                # a reason_code, for every key
        self.answer = None              # (status, body) instead of a key
        self.tokens = 0                 # the newest access token is acc-<tokens>
        self.asked = []                 # (path, body, token) of every request
        self.keys = 0                   # how many it gave out
        self.__dict__.update(state)
        me = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                token = (self.headers.get("Authorization") or "").replace("Bearer ", "", 1)
                path = self.path.rsplit("/", 1)[-1]
                me.asked.append((path, body, token))
                status, said = getattr(me, "_" + path.replace("-", "_"), lambda *_: (404, {}))(body, token)
                data = json.dumps(said).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args):
                pass

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._http.server_port}"
        threading.Thread(target=self._http.serve_forever, daemon=True).start()

    def close(self):
        self._http.shutdown()
        self._http.server_close()

    def paths(self):
        return [path for path, _body, _token in self.asked]

    def _new_tokens(self):
        self.tokens += 1
        return {"access_token": f"acc-{self.tokens}", "refresh_token": f"ref-{self.tokens}"}

    def _validate(self, body, _token):
        good = (body.get("password") == PASSWORD and body.get("email") == EMAIL
                or body.get("refresh_token") == f"ref-{self.tokens}")
        if not good:
            return 200, {"license_status": "INVALID", "reason_code": (
                "SESSION_EXPIRED" if body.get("refresh_token") else "INVALID_CREDENTIALS")}
        today = datetime.date.today()
        return 200, {"license_status": "VALID", "license_id": "LIC-1", "device_id": "dev-1",
                     "license_type": "INDIVIDUAL", "billing_type": "PAID", "start_date": today.isoformat(),
                     "end_date": (today + datetime.timedelta(days=200)).isoformat(), **self._new_tokens()}

    def _heartbeat(self, _body, _token):
        return 200, {"status": "VALID", **self._new_tokens()}

    def _package_key(self, body, token):
        if self.answer:
            return self.answer
        if token != f"acc-{self.tokens}":
            return 200, {"status": "INVALID", "reason_code": "SESSION_EXPIRED", "key": None}
        if body.get("license_id") != "LIC-1" or body.get("device_id") != "dev-1":
            return 200, {"status": "INVALID", "reason_code": "DEVICE_MISMATCH", "key": None}
        if self.refuse:
            return 200, {"status": "INVALID", "reason_code": self.refuse, "key": None}
        key = package_lock.release_key(self.secret, body["version"])
        if package_lock._key_check(key, bytes.fromhex(body["salt"])) != body["key_check"]:
            return 200, {"status": "INVALID", "reason_code": "PACKAGE_NOT_FOUND", "key": None}
        self.keys += 1
        return 200, {"status": "VALID", "reason_code": None, "key": package_lock.key_text(key)}
