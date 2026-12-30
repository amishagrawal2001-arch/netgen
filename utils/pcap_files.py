"""Where the server keeps the PCAP files: those that it captured, and those that
users sent for PCAP Replay."""
import hashlib
import logging
import os
import re
import shutil
import tempfile
import time

GB = 1024 ** 3
LARGEST = 2 * GB + 64 * 1024 ** 2   # a capture ends at 2 GB, a bit more is in it then
KEEP_FREE = 2 * GB
KEEP_SENT = 8 * GB      # of the files for PCAP Replay
IN_USE_S = 3600         # one that was used a moment ago stays


def captures(data):
    return _made(data, "captures")


def sent(data):
    return _made(data, "uploads", "pcaps")


def _made(*parts):
    folder = os.path.realpath(os.path.join(*parts))
    os.makedirs(folder, exist_ok=True)
    return folder


def free(folder):
    """In bytes, None when it can't be read"""
    try:
        return shutil.disk_usage(folder).free
    except OSError:
        return None


def why_no_room(folder, size=0):
    """Why a file of this size can't be kept, or None"""
    left = free(folder)
    if left is None or left - size >= KEEP_FREE:
        return None
    return (f"the server's disk has less than {KEEP_FREE // GB} GB free"
            + (" with this file" if left >= KEEP_FREE else ""))


def _place(data, digest):
    if not re.fullmatch("[0-9a-f]{64}", digest or ""):
        raise ValueError("this is no SHA-256")
    return os.path.join(sent(data), digest[:32])


def find(data, digest, name):
    """The path of a file that is there already, "" when it is not. Files with
    the same name in two folders of the user are two files here."""
    folder = _place(data, digest)
    path = os.path.join(folder, name)
    if not os.path.isfile(path):
        return ""
    _used(folder)
    return path


def _used(folder):
    try:
        os.utime(folder)
    except OSError:
        pass


def keep(data, stream, name):
    """Store what comes from the user. Its path."""
    root, digest = sent(data), hashlib.sha256()
    part = tempfile.NamedTemporaryFile(dir=root, prefix=".", suffix=".part", delete=False)
    try:
        with part:
            while block := stream.read(1 << 20):
                digest.update(block)
                part.write(block)
        os.chmod(part.name, 0o644)
        folder = _made(_place(data, digest.hexdigest()))
        path = os.path.join(folder, name)
        os.replace(part.name, path)
    except BaseException:
        os.unlink(part.name)
        raise
    _used(folder)
    try:
        _tidy(root, folder)
    except OSError as error:
        logging.warning(f"[PCAP] old files not removed: {error}")
    return path


def _tidy(root, but):
    """Remove files that nobody used for the longest time, when there are too
    many. Start sends them again."""
    now, entries = time.time(), []
    for entry in os.scandir(root):
        if entry.name.endswith(".part"):
            if now - entry.stat().st_mtime > 86400:
                os.unlink(entry.path)
            continue
        entries.append((entry.stat().st_mtime, entry.path, _size_of(entry)))
    total = sum(size for *_, size in entries)
    for used, path, size in sorted(entries):
        if total <= KEEP_SENT or now - used < IN_USE_S or path == but:
            continue
        shutil.rmtree(path) if os.path.isdir(path) else os.unlink(path)
        total -= size


def _size_of(entry):
    if entry.is_file():
        return entry.stat().st_size
    return sum(one.stat().st_size for one in os.scandir(entry.path) if one.is_file())


def take_over(data, before="/"):
    """The service works in "/", and up to 0.5.434 it kept both there. An
    upgrade looks for them in the data folder."""
    if os.path.realpath(data) == os.path.realpath(before):
        return
    # Anybody can have a folder /captures: only the names that netgen gave.
    for name, make, ours in (("captures", captures, r".+_(capture|\d{10})\.pcap"),
                             ("uploads/pcaps", sent, r".+\.(pcap|pcapng|cap)")):
        old = os.path.join(before, name)
        if not os.path.isdir(old) or os.path.islink(old):
            continue
        for file in os.listdir(old):
            path, new = os.path.join(old, file), os.path.join(make(data), file)
            if re.fullmatch(ours, file) and os.path.isfile(path) and not os.path.exists(new):
                shutil.move(path, new)
        while old != before:        # the folders too, unless something else is there
            try:
                os.rmdir(old)
            except OSError:
                break
            old = os.path.dirname(old)
