"""Locked packages: a server package or wheel that only opens with the key of
its release.

The release build locks them (the command at the end of this file), the license
server gives the key to a client with a license, and the client opens the
package before it sends it to a server. A netgen server never sees a locked
package or a key. No Qt and nothing else of netgen here, so the build can use
it alone.

The keys
    One secret, known to the release build and to the license server. The key
    of a release is made from it, so nothing has to be told to the license
    server for a new release:

        key = HMAC-SHA256(secret, "netgen package key v1:" + version)

    The secret is never part of netgen. Whoever gets the key of one release can
    open that release, and no other.

    The license server only gives the key of a package that the client has: the
    client tells it the salt and the key_check of the header, and nobody who
    does not have the key can make a key_check. So no license can collect the
    keys of later releases, to use them after it has ended.

The file, called like the package with ".locked" behind it
    "NGPKG1\\n", 4 bytes: length of the header, the header (JSON), the parts.

    The header says what is inside: name, version, size, sha256, a random salt,
    and key_check, which tells a wrong key from a damaged file. Each part is
    1 MB of the package, encrypted with AES-256-GCM. Its number, whether it is
    the last one, and the whole header are checked with it: no part can be
    changed, left out, put elsewhere or taken from another file.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import re
import struct
from dataclasses import dataclass
from typing import Callable, Optional

ENDING = ".locked"
SECRET_ENV = "NETGEN_PACKAGE_SECRET"

_MAGIC = b"NGPKG1\n"
_PART = 1024 * 1024
_TAG = 16
_MAX_HEADER = 4096
START = len(_MAGIC) + 4 + _MAX_HEADER       # the header is in the first so many bytes
_MAX_SIZE = 4 * 1024 ** 3
_VERSION_RX = re.compile(r"[0-9]+(?:\.[0-9]+)+")
# The name becomes a path on this computer and on a server.
_NAME_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,150}(?:\.whl|\.tar\.gz)")


class BadPackage(Exception):
    """str(error) is a short plain sentence for the user."""


class WrongKey(BadPackage):
    def __init__(self):
        super().__init__("The key does not belong to this package.")


class Stopped(Exception):
    """should_stop() said so."""


@dataclass(frozen=True)
class Header:
    name: str           # "netgen-server-0.5.448-linux-x86_64.tar.gz"
    version: str        # "0.5.448": whose key opens it
    size: int           # of the package itself, and its sha256
    sha256: str
    salt: bytes
    key_check: str
    raw: bytes          # as it is in the file, with all before it


def is_locked(path) -> bool:
    return str(path).lower().endswith(ENDING)


def plain_name(name: str) -> str:
    return name[:-len(ENDING)] if is_locked(name) else name


# ─────────────────────────────────────────────────────────────── keys


def release_key(secret: bytes, version: str) -> bytes:
    """The key of a release. The license server makes the same one."""
    if len(secret) < 32:
        raise ValueError("The secret is too short: it takes 32 bytes or more.")
    if not _VERSION_RX.fullmatch(version):
        raise ValueError(f"{version!r} is no version")
    return hmac.new(secret, b"netgen package key v1:" + version.encode(), hashlib.sha256).digest()


def secret_from_text(text: str) -> bytes:
    """A secret or a key as it is stored and sent: base64, both alphabets."""
    text = "".join(text.split()).replace("-", "+").replace("_", "/").rstrip("=")
    return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)


def key_text(key: bytes) -> str:
    return base64.urlsafe_b64encode(key).decode().rstrip("=")


def _key_check(key: bytes, salt: bytes) -> str:
    return hmac.new(key, b"netgen package check v1" + salt, hashlib.sha256).hexdigest()[:32]


def _cipher(key: bytes, salt: bytes):
    """Each file has a key of its own, so the parts can just be counted."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM(hmac.new(key, b"netgen package file v1" + salt, hashlib.sha256).digest())


def _nonce(number: int, last: bool) -> bytes:
    return b"\0" * 3 + struct.pack(">Q", number) + (b"\1" if last else b"\0")


# ─────────────────────────────────────────────────────────── lock, open


def version_of(path: str) -> str:
    """The version in the name of a package"""
    name = os.path.basename(path)
    found = re.search(r"-([0-9]+(?:\.[0-9]+)+)-", name)
    if not found or not _NAME_RX.fullmatch(name):
        raise BadPackage(f"{name} is not a netgen package.")
    return found[1]


def lock(path: str, key: bytes, dest: Optional[str] = None) -> str:
    """Write ``path`` locked with the key of its version, by default beside
    it. Returns where."""
    name, version = os.path.basename(path), version_of(path)
    dest = dest or path + ENDING
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for part in iter(lambda: f.read(_PART), b""):
            digest.update(part)
    size, salt = os.path.getsize(path), os.urandom(32)
    if not 0 < size <= _MAX_SIZE:
        raise BadPackage(f"{name} has an unexpected size.")
    header = json.dumps({
        "name": name, "version": version, "size": size, "sha256": digest.hexdigest(),
        "salt": salt.hex(), "key_check": _key_check(key, salt)}, sort_keys=True).encode()
    raw = _MAGIC + struct.pack(">I", len(header)) + header
    cipher, left, number, again = _cipher(key, salt), size, 0, hashlib.sha256()
    try:
        with open(path, "rb") as f, open(dest, "wb") as out:
            out.write(raw)
            while left:
                part = f.read(min(_PART, left))
                if not part:
                    break
                left -= len(part)
                again.update(part)
                out.write(cipher.encrypt(_nonce(number, not left), part, raw))
                number += 1
        if left or again.digest() != digest.digest():
            raise BadPackage(f"{name} changed while it was locked.")
    except BaseException:
        _remove(dest)
        raise
    return dest


def read_header(path: str) -> Header:
    """What a locked package says about itself. Its name and version are
    checked again with the key, when it is opened."""
    with open(path, "rb") as f:
        return _header(f)


def header_in(start: bytes) -> Header:
    """The same from the first START bytes, while the rest is on its way."""
    return _header(io.BytesIO(start))


def _header(f) -> Header:
    start = f.read(len(_MAGIC) + 4)
    if len(start) != len(_MAGIC) + 4 or not start.startswith(_MAGIC):
        raise BadPackage("This is not a locked netgen package.")
    length = struct.unpack(">I", start[len(_MAGIC):])[0]
    text = f.read(length) if 0 < length <= _MAX_HEADER else b""
    if not text or len(text) != length:
        raise BadPackage("The package is damaged or incomplete.")
    try:
        said = json.loads(text)
        salt = bytes.fromhex(said["salt"])
        header = Header(said["name"], said["version"], said["size"], said["sha256"], salt,
                        said["key_check"], start + text)
        right = (_NAME_RX.fullmatch(header.name) and _VERSION_RX.fullmatch(header.version)
                 and f"-{header.version}-" in header.name
                 and type(header.size) is int and 0 < header.size <= _MAX_SIZE
                 and re.fullmatch("[0-9a-f]{64}", header.sha256) and len(salt) == 32
                 and re.fullmatch("[0-9a-f]{32}", header.key_check))
    except (ValueError, KeyError, TypeError) as e:
        raise BadPackage("The package is damaged or incomplete.") from e
    if not right:
        raise BadPackage("The package is damaged or incomplete.")
    return header


def unlock(path: str, key: bytes, dest: str,
           progress: Optional[Callable[[int, int], None]] = None,
           should_stop: Optional[Callable[[], bool]] = None) -> Header:
    """Write the package itself to ``dest``, readable only for this user. It
    is removed when anything goes wrong: what is there is complete and right."""
    from cryptography.exceptions import InvalidTag
    with open(path, "rb") as f:
        header = _header(f)
        if not hmac.compare_digest(_key_check(key, header.salt), header.key_check):
            raise WrongKey()
        cipher, left, number, digest = _cipher(key, header.salt), header.size, 0, hashlib.sha256()
        _remove(dest)
        out = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            with os.fdopen(out, "wb") as to:
                while left:
                    if should_stop is not None and should_stop():
                        raise Stopped()
                    n = min(_PART, left)
                    left -= n
                    try:
                        part = cipher.decrypt(_nonce(number, not left), f.read(n + _TAG), header.raw)
                    except (InvalidTag, ValueError) as e:
                        raise BadPackage("The package is damaged or incomplete.") from e
                    to.write(part)
                    digest.update(part)
                    number += 1
                    if progress is not None:
                        progress(header.size - left, header.size)
            if f.read(1) or digest.hexdigest() != header.sha256:
                raise BadPackage("The package is damaged or incomplete.")
        except BaseException:
            _remove(dest)
            raise
    return header


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


# ─────────────────────────────────────────────── for the release build


def main(argv=None) -> int:
    """python3 package_lock.py new-secret
    python3 package_lock.py key VERSION
    python3 package_lock.py lock FILE...

    "key" and "lock" take the secret from NETGEN_PACKAGE_SECRET. "lock" opens
    each file again before it deletes the readable one."""
    import sys
    args = list(sys.argv[1:] if argv is None else argv)
    what = args.pop(0) if args else ""
    if what == "new-secret" and not args:
        print(key_text(os.urandom(32)))
        return 0
    if (what, len(args)) != ("key", 1) and not (what == "lock" and args):
        print(main.__doc__, file=sys.stderr)
        return 2
    try:
        text = os.environ.get(SECRET_ENV, "")
        if not text.strip():
            raise ValueError(f"{SECRET_ENV} is not set.")
        secret = secret_from_text(text)
        if what == "key":
            print(key_text(release_key(secret, args[0])))
            return 0
        for path in args:
            key = release_key(secret, version_of(path))
            locked = lock(path, key)
            check = path + ".check"
            try:
                unlock(locked, key, check)
            finally:
                _remove(check)
            os.unlink(path)
            print(f"locked: {os.path.basename(locked)}, {os.path.getsize(locked)} bytes")
    except (BadPackage, ValueError, OSError) as e:
        print(f"Not locked: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
