"""Bring both programs of telemetry to a server without internet: this
computer downloads them, checks them, and copies them there."""
from __future__ import annotations

import os
import tempfile
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit

import requests

from utils.server_errors import request_error_reason, response_reason
from utils.server_release import (
    DownloadStopped, GitHubUnreachable, ServerRelease, ServerReleaseError, download)


class NotBrought(Exception):
    """With the reason, for the user"""


class _Read:
    """A file for requests, which tells how much of it went out."""

    def __init__(self, f, size: int, told: Callable[[int], None], stop: Callable[[], bool]):
        self._f, self._told, self._stop, self._done, self.len = f, told, stop, 0, size

    def __len__(self) -> int:
        return self.len - self._done

    def read(self, size: int = -1) -> bytes:
        if self._stop():
            raise DownloadStopped()
        part = self._f.read(min(size, 1 << 18) if size and size > 0 else 1 << 18)
        self._done += len(part)
        self._told(self._done)
        return part


def bring(server: str, say: Callable[[str], None], progress: Callable[[int], None],
          stop: Callable[[], bool], files: Optional[List[Dict[str, Any]]] = None) -> None:
    """say(what is done now), progress(0 to 100). Raises NotBrought, or
    DownloadStopped when stop() is true."""
    server = server.rstrip("/")
    if files is None:
        try:
            said = requests.get(f"{server}/api/telemetry/files", timeout=(5, 15))
        except requests.RequestException as exc:
            raise NotBrought(f"The server gave no list of the files: "
                             f"{request_error_reason(exc)}.") from None
        if said.status_code != 200:
            raise NotBrought(f"The server gave no list of the files: {response_reason(said)}.")
        files = said.json().get("files") or []
    if not files:
        raise NotBrought("There is no telemetry for the processor of this server.")
    missing = [f for f in files if not f.get("here")]
    whole = 2 * sum(f["size"] for f in missing) or 1        # down, then up
    before = 0

    def part(done: int) -> None:
        progress(min(100, int(100 * (before + done) / whole)))

    with tempfile.TemporaryDirectory(prefix="netgen-telemetry-") as folder:
        for one in missing:
            name = one["program"].capitalize()
            path = os.path.join(folder, os.path.basename(one["name"]))
            host = urlsplit(one["url"]).hostname or ""
            say(f"Downloads {name} from {host}, {one['size'] // 1000000} MB")
            try:
                download(ServerRelease("", one["name"], one["size"], one["sha256"], one["url"]),
                         path, lambda done, _whole: part(done), stop)
            except DownloadStopped:
                raise
            except GitHubUnreachable:
                raise NotBrought(f"This computer can't reach {host}. Check its internet "
                                 "connection.") from None
            except ServerReleaseError as exc:
                raise NotBrought(f"{name}: " + str(exc).replace("GitHub", host)) from None
            before += one["size"]
            say(f"Copies {name} to the server")
            _put(server, one, path, part, stop)
            before += one["size"]
            os.unlink(path)
    progress(100)


def _put(server: str, one: Dict[str, Any], path: str, told, stop) -> None:
    try:
        with open(path, "rb") as f:
            said = requests.put(f"{server}/api/telemetry/files/{one['name']}",
                                data=_Read(f, one["size"], told, stop), timeout=(5, 120),
                                headers={"Content-Type": "application/octet-stream"})
    except requests.RequestException as exc:
        raise NotBrought(f"{one['name']} did not get to the server: "
                         f"{request_error_reason(exc)}.") from None
    except OSError as exc:
        raise NotBrought(f"{one['name']} can't be read: {exc.strerror or exc}.") from None
    if said.status_code != 200:
        raise NotBrought(f"The server did not take {one['name']}: {response_reason(said)}")
