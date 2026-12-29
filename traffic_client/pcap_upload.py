"""Brings the PCAP file of a stream to the server that sends it."""
import hashlib
import os

import requests
from PyQt5.QtCore import QThread, pyqtSignal

from utils.server_errors import request_error_reason, response_reason

OLD_LIMIT = 200 * 1024 ** 2     # of servers up to 0.5.434

_digests = {}       # {(path, changed, size): SHA-256}


def _digest_of(file):
    about = os.fstat(file.fileno())
    key = os.path.abspath(file.name), about.st_mtime_ns, about.st_size
    if key not in _digests:
        digest = hashlib.sha256()
        while block := file.read(1 << 20):
            digest.update(block)
        _digests[key] = digest.hexdigest()
    return _digests[key]


class _Body:
    """An open file that says how much of it is sent. requests reads one that
    is not like this into the memory as a whole."""

    def __init__(self, file, size, sent):
        self._file, self._size, self._sent, self._done = file, size, sent, 0

    def __len__(self):
        return self._size

    def __iter__(self):     # it is asked for, and not used
        return iter(lambda: self.read(1 << 16), b"")

    def read(self, amount=-1):
        block = self._file.read(amount)
        self._done += len(block)
        self._sent(self._done)
        return block


def bring(server_url, path, sent=lambda size: None, needs=""):
    """The path of this file on the server, which gets it only when it does not
    have it. ``needs``: what only a server of today can do with it. Raises
    OSError with the reason."""
    url, name, size = server_url.rstrip("/"), os.path.basename(path), os.path.getsize(path)
    with open(path, "rb") as file:
        about = {"name": name, "sha256": _digest_of(file), "size": size}
        file.seek(0)
        answer = requests.get(f"{url}/api/pcap/file", params=about, timeout=(5, 15))
        if answer.ok and answer.json().get("filepath"):
            return answer.json()["filepath"]
        if answer.ok:
            answer = requests.post(
                f"{url}/api/pcap/upload", params={"name": name}, data=_Body(file, size, sent),
                headers={"Content-Type": "application/octet-stream"}, timeout=(5, 120))
        elif answer.status_code in (404, 405):
            if needs:
                raise OSError(f"it runs an older netgen, which can't {needs}. Upgrade it")
            if size > OLD_LIMIT:
                raise OSError(f"it runs an older netgen, which takes files of up to "
                              f"{OLD_LIMIT // 1024 ** 2} MB. Upgrade it")
            answer = requests.post(f"{url}/api/pcap/upload", files={"file": (name, file)}, timeout=(5, 120))
        if not answer.ok:
            raise OSError(response_reason(answer))
        there = answer.json().get("filepath")
        if not there:
            raise OSError("the server does not say where it is")
        return there


class PcapUpload(QThread):
    """``path``: where the server has the file, or ``why`` not."""
    percent = pyqtSignal(int)

    def __init__(self, server_url, local_path, needs=""):
        super().__init__()
        self._url, self._local, self._needs, self._last = server_url, local_path, needs, -1
        self.path = self.why = ""

    def _sent(self, size):
        percent = size * 100 // max(os.path.getsize(self._local), 1)
        if percent != self._last:
            self._last = percent
            self.percent.emit(percent)

    def run(self):
        try:
            self.path = bring(self._url, self._local, self._sent, self._needs)
        except requests.RequestException as error:
            self.why = request_error_reason(error)
        except (OSError, ValueError) as error:
            self.why = getattr(error, "strerror", None) or str(error)
