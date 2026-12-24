"""Read and write a session file without losing what is in it."""
from __future__ import annotations

import errno
import json
import os
import stat
import uuid

_LISTS = ("servers", "removed_interfaces", "removed_servers", "selected_servers",
          "removed_devices", "bgp_route_pools")
_DICTS = ("streams", "devices", "protocols")
_NO_SESSION = "it is not a session file, or it is damaged"


def reason(exc: BaseException) -> str:
    """Why it did not work, for people: no number and no name of our own
    temporary file."""
    if isinstance(exc, (OSError, ValueError)):
        return getattr(exc, "strerror", None) or str(exc)
    return f"the client can't use what is in it ({type(exc).__name__}: {exc})"


def read_session(path: str) -> dict:
    """What is in the file. ValueError when that is no session, so that the
    caller finds out before it gives up the session that is open."""
    with open(path, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"the file is damaged ({exc})") from exc
    if not isinstance(data, dict) or (
            data and not {"servers", "streams", "devices"} & set(data)):
        raise ValueError(_NO_SESSION)
    for keys, kind in ((_LISTS, list), (_DICTS, dict)):
        for key in keys:
            if not data.get(key):
                data.pop(key, None)     # null, or [] where {} is meant
            elif not isinstance(data[key], kind):
                raise ValueError(_NO_SESSION)
    good = (
        all(isinstance(s, dict) and isinstance(s.get("address"), str)
            for s in data.get("servers", []))
        and all(isinstance(d, dict) for d in data.get("devices", {}).values())
        and all(isinstance(on_port, list)
                and all(isinstance(s, dict) for s in on_port)
                for on_port in data.get("streams", {}).values()))
    if not good:
        raise ValueError(_NO_SESSION)
    return data


def write_text(path: str, text: str) -> None:
    """Put the text into the file, or leave the file as it was: a full disk
    or a crash must not cut it off."""
    path = os.path.realpath(path)       # a link still leads to its file
    try:
        rights = stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        rights = None
    if rights is not None and not os.access(path, os.W_OK):
        raise PermissionError(errno.EACCES, "the file is read-only", path)
    beside = os.path.join(os.path.dirname(path),
                          f".netgen-{uuid.uuid4().hex[:12]}.tmp")
    try:
        fd = os.open(beside, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                     0o666 if rights is None else rights | stat.S_IWUSR)
    except PermissionError:
        if rights is None:
            raise
        _write_in_place(path, text)     # only the file may be written
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            _to_disk(f.fileno())
        if rights is not None:
            os.chmod(beside, rights)
        os.replace(beside, path)
    except BaseException:
        try:
            os.unlink(beside)
        except OSError:
            pass
        raise


def _to_disk(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP):
            raise       # some network folders only do not know fsync


def _write_in_place(path: str, text: str) -> None:
    with open(path, "rb") as f:
        before = f.read()
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        with open(path, "wb") as f:
            f.write(before)
        raise


def set_aside(path: str) -> str:
    """Give a file that can't be read another name, and return that name."""
    n, kept = 1, path + ".broken"
    while os.path.lexists(kept):
        n += 1
        kept = f"{path}.broken-{n}"
    os.rename(path, kept)
    return kept
