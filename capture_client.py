import os

import requests

from utils.server_errors import request_error_reason, response_reason

# v0.5.361 (audit capture-client-no-timeout): every `requests.*`
# call needs an explicit timeout — pre-fix a wedged capture server
# (deadlocked sniffer, slow disk, network partition) hung the Qt
# slot / worker thread indefinitely. Split into (connect, read):
# connect = 5s (LAN, immediate ACK expected); read = 30s for
# start/stop (dnsmasq / tcpdump spawn is quick) and 60s for
# download (large pcap streaming). Callers already catch
# `requests.RequestException` and surface the error to the UI.
_CONNECT_TIMEOUT = 5
_READ_TIMEOUT_QUICK = 30
_READ_TIMEOUT_DOWNLOAD = 60


def _failed(exc) -> dict:
    # strerror: the file on this computer could not be written
    return {"error": getattr(exc, "strerror", None) or request_error_reason(exc)}


class PacketCaptureClient:
    def __init__(self, server_url="http://localhost:5000"):
        self.server_url = server_url

    def start_capture(self, interface: str, filename: str = None, **options):
        """Start a packet capture on the given interface. Without a filename
        the server chooses one with the time, so that no capture replaces the
        one before. ``options``: filter, max_packets, max_seconds,
        max_bytes_of_each. Servers up to 0.5.434 ignore them."""
        payload = {"interface": interface, **options}
        if filename:
            payload["filename"] = filename
        try:
            response = requests.post(
                f"{self.server_url}/api/capture/start",
                json=payload,
                timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT_QUICK),
            )
            if response.status_code >= 400:
                return {"error": response_reason(response)}
            return response.json()
        except requests.RequestException as e:
            return _failed(e)

    def stop_capture(self, interface: str):
        """Stop the packet capture on the given interface."""
        try:
            response = requests.post(
                f"{self.server_url}/api/capture/stop",
                json={"interface": interface},
                timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT_QUICK),
            )
            if response.status_code >= 400:
                return {"error": response_reason(response)}
            return response.json()
        except requests.RequestException as e:
            return _failed(e)

    def list_captures(self):
        """{"captures": [...], "free": bytes, "now": the server's time}, or
        {"error": reason, "older": True for a server that has no list}"""
        try:
            response = requests.get(f"{self.server_url}/api/capture/list",
                                    timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT_QUICK))
            if response.status_code >= 400:
                return {"error": response_reason(response),
                        "older": response.status_code in (404, 405)}
            return response.json()
        except (requests.RequestException, ValueError) as e:
            return _failed(e)

    def delete_captures(self, filepaths):
        """Delete captures from the server."""
        try:
            response = requests.post(f"{self.server_url}/api/capture/delete",
                                     json={"filepaths": list(filepaths)},
                                     timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT_QUICK))
            if response.status_code >= 400:
                return {"error": response_reason(response)}
            return response.json()
        except (requests.RequestException, ValueError) as e:
            return _failed(e)

    def download_capture(self, filepath: str, save_as: str, got=lambda percent: None):
        """Download the .pcap file from the server. A file that is there
        already is replaced only by a complete one."""
        # v0.5.361 (audit capture-client-stream-not-closed): use the
        # response as a context manager so the underlying TCP
        # connection is released even when `iter_content` raises
        # (server drops mid-transfer, `open(save_as)` throws on
        # disk-full, etc.). Pre-fix the socket was orphaned on
        # every exception path.
        part = save_as + ".part"
        try:
            with requests.get(
                f"{self.server_url}/api/capture/download",
                params={"filepath": filepath},
                stream=True,
                timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT_DOWNLOAD),
            ) as response:
                if response.status_code >= 400:
                    return {"error": response_reason(response)}
                whole = int(response.headers.get("Content-Length") or 0)
                size = 0
                with open(part, "wb") as f:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        f.write(chunk)
                        size += len(chunk)
                        got(100 * size // max(whole, size))
            if size < whole:
                raise OSError(0, "the connection ended before the file was complete")
            os.replace(part, save_as)
            return {"message": f"Saved to {save_as}"}
        except (requests.RequestException, OSError) as e:
            try:
                os.unlink(part)
            except OSError:
                pass
            return _failed(e)
