"""Newest netgen-server package on GitHub: look it up, download it, and the
small shell scripts a server runs to download and check it itself.

Used by the client's "Fresh install via SSH" tab, and for the wheel by its
"Upgrade running server" tab. No Qt import, so it can be tested and reused
without a display.

Trust model: the package is unpacked and run as root on the server. The
file name, address, size and sha256 come from GitHub's release API over
verified https, and every one of them is checked against a strict pattern
here BEFORE it can reach a shell or a download. The server only unpacks a
file whose sha256 matches.

A release can have its package and its wheel locked (utils/package_lock.py).
This computer then downloads and opens them, with the key that the license
server gives to a licensed client. The server never downloads those itself.
"""
from __future__ import annotations

import errno
import hashlib
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from shlex import quote as _shquote
from typing import Callable, Optional
from urllib.parse import urljoin, urlsplit

from utils import package_lock

REPO = "amishagrawal2001-arch/netgen"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
DOWNLOAD_ROOT = f"https://github.com/{REPO}/releases/download"
USER_AGENT = "netgen-client"

# [0-9], not \d: \d also matches non-ASCII digits. Always fullmatch():
# "$" would accept a trailing newline.
_TAG_RX = re.compile(r"v?[0-9]+(?:\.[0-9]+)+")
_DIGEST_RX = re.compile(r"sha256:([0-9a-f]{64})")
_MAX_SIZE = 4 * 1024 ** 3
_MAX_REDIRECTS = 5

# The directory a server keeps the package in while installing. It is
# created by mktemp on the server and later removed with rm -rf, so the
# path the server reports back must look exactly like this.
REMOTE_DIR_TEMPLATE = "/tmp/netgen-install.XXXXXXXXXX"
REMOTE_DIR_GLOB = "netgen-install.??????????"
REMOTE_DIR_RX = re.compile(r"/tmp/netgen-install\.[A-Za-z0-9]{10}")

# Server-side download limits, in seconds. NO_DATA_LIMIT is what bounds
# "a firewall silently drops everything": DNS, connect, redirect and
# stalls all count, whatever tool the server has.
NO_DATA_LIMIT = 15
DOWNLOAD_LIMIT = 30 * 60

# A package directory of the same login user that is older than this, in
# minutes, was left behind by an attempt that lost its connection.
LEFTOVER_AGE = 60

# Unpacked, a package is about 3.3 times its download size (0.5.427: 199
# MB and 657 MB). Less space than AT_LEAST times is clearly too little;
# the user is told ABOUT.
UNPACKED_AT_LEAST = 2.5
UNPACKED_ABOUT = 3.5


# ───────────────────────────────────────────────────────────── errors


class ServerReleaseError(Exception):
    """str(error) is a short plain sentence for the user; ``detail`` is
    the technical cause for the log."""

    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail


class GitHubUnreachable(ServerReleaseError):
    def __init__(self, detail: str = ""):
        super().__init__(
            "Can't reach GitHub from this computer. Check its internet "
            "connection, or choose a file instead.", detail)


class GitHubRateLimited(ServerReleaseError):
    def __init__(self, detail: str = ""):
        super().__init__(
            "GitHub is refusing more requests from this network for now. "
            "Try again in an hour, or choose a file instead.", detail)


class NoServerPackage(ServerReleaseError):
    def __init__(self, version: str):
        super().__init__(
            f"v{version} has no server package yet. Choose a file instead.")
        self.version = version


class NoWheel(ServerReleaseError):
    def __init__(self, version: str):
        super().__init__(
            f"v{version} has no wheel to upgrade a server with. Choose a file instead.")


class BadReleaseData(ServerReleaseError):
    def __init__(self, detail: str = ""):
        super().__init__(
            "GitHub's answer about the newest release can't be used. "
            "Choose a file instead.", detail)


class DownloadFailed(ServerReleaseError):
    pass


class DownloadStopped(ServerReleaseError):
    def __init__(self):
        super().__init__("Download stopped.")


class CantOpen(ServerReleaseError):
    """The package is there, but it is locked and did not open. Another way to
    get the same file is no help."""


# ───────────────────────────────────────────────────────────── lookup


@dataclass(frozen=True)
class ServerRelease:
    version: str    # "0.5.428"
    name: str       # "netgen-server-0.5.428-linux-x86_64.tar.gz"
    size: int       # bytes
    sha256: str     # 64 lower-case hex digits
    url: str        # https://github.com/<repo>/releases/download/<tag>/<name>
    locked: bool = False    # name, size and sha256 are those of the locked file

    @property
    def label(self) -> str:
        return f"v{self.version}, {megabytes(self.size)} MB"

    @property
    def plain_name(self) -> str:
        return package_lock.plain_name(self.name)


def megabytes(n: int) -> int:
    return max(1, round(n / (1024 * 1024))) if n > 0 else 0


def release_tag(data) -> str:
    """The tag in GitHub's JSON for one release: "v0.5.428"."""
    if not isinstance(data, dict):
        raise BadReleaseData("answer is not an object")
    tag = data.get("tag_name")
    if not isinstance(tag, str) or not _TAG_RX.fullmatch(tag):
        raise BadReleaseData(f"unexpected tag {tag!r}")
    return tag


def parse_release(data, before="netgen-server-", after="-linux-x86_64.tar.gz",
                  missing=NoServerPackage) -> ServerRelease:
    """Turn GitHub's JSON for one release into a ServerRelease. The file is
    called ``before`` + its version + ``after``.

    Raises ``missing`` when the release simply has none (true for many
    releases: the server package is built separately), BadReleaseData when
    any field is not exactly what we expect. A locked file only counts when
    the release does not have it readable too.
    """
    tag = release_tag(data)
    assets = data.get("assets")
    if not isinstance(assets, list) or not all(isinstance(a, dict) for a in assets):
        raise BadReleaseData("unexpected asset list")

    version = tag.lstrip("v")
    found = [a for a in assets if _looks_like_package(a, before, after)]
    locked = not found
    if locked:
        after += package_lock.ENDING
        found = [a for a in assets if _looks_like_package(a, before, after)]
    if not found:
        raise missing(version)
    if len(found) > 1:
        raise BadReleaseData(f"{len(found)} files {before}*{after} in {tag}")
    asset = found[0]

    name = asset["name"]
    m = re.fullmatch(re.escape(before) + r"([0-9]+(?:\.[0-9]+)+)" + re.escape(after), name)
    if not m:
        raise BadReleaseData(f"unexpected package name {name!r}")
    if m.group(1) != version:
        raise BadReleaseData(f"package {name!r} does not belong to {tag}")
    url = asset.get("browser_download_url")
    if url != f"{DOWNLOAD_ROOT}/{tag}/{name}":
        raise BadReleaseData(f"unexpected download address {url!r}")
    digest = asset.get("digest")
    d = _DIGEST_RX.fullmatch(digest) if isinstance(digest, str) else None
    if not d:
        raise BadReleaseData(f"missing or unexpected checksum {digest!r}")
    size = asset.get("size")
    if type(size) is not int or not 0 < size <= _MAX_SIZE:
        raise BadReleaseData(f"unexpected size {size!r}")
    return ServerRelease(version=version, name=name, size=size,
                         sha256=d.group(1), url=url, locked=locked)


def _looks_like_package(asset: dict, before: str, after: str) -> bool:
    """Loose on purpose: a package with a broken name is reported as bad
    data, not as "no package"."""
    name = asset.get("name")
    if not isinstance(name, str):
        return False
    # GitHub lists an asset while it is still being uploaded.
    if asset.get("state", "uploaded") != "uploaded":
        return False
    return name.startswith(before) and name.endswith(after)


def _no_auth(request):
    """Passed as auth= so requests does not add a login from ~/.netrc."""
    return request


def fetch_latest(timeout=(5, 10)) -> ServerRelease:
    """Look up the newest server package. Blocks: call it off the UI thread."""
    return parse_release(ask_github(timeout))


def fetch_latest_wheel(timeout=(5, 10)) -> ServerRelease:
    """The same for the wheel, which upgrades a server that has netgen."""
    return parse_release(ask_github(timeout), "ostg_trafficgen-", "-py3-none-any.whl",
                         missing=NoWheel)


def ask_github(timeout=(5, 10)):
    """What GitHub says about the newest release."""
    import requests
    try:
        r = requests.get(
            LATEST_URL, timeout=timeout, auth=_no_auth, allow_redirects=False,
            headers={"User-Agent": USER_AGENT,
                     "Accept": "application/vnd.github+json"},
        )
    except requests.exceptions.RequestException as e:
        raise GitHubUnreachable(str(e)) from e
    if r.status_code in (403, 429):
        raise GitHubRateLimited(f"HTTP {r.status_code}")
    if r.status_code != 200:
        raise BadReleaseData(f"HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError as e:
        raise BadReleaseData(f"not JSON: {e}") from e


# ───────────────────────────────────────────────── download to this computer


def download(release: ServerRelease, dest: str,
             progress: Optional[Callable[[int, int], None]] = None,
             should_stop: Optional[Callable[[], bool]] = None,
             timeout=(10, 15),
             started: Optional[Callable[[bytes], None]] = None) -> None:
    """Download the package to ``dest`` and check its size and sha256.

    Follows redirects itself so that every hop is https. ``dest`` is
    removed when anything goes wrong or ``should_stop()`` turns true.
    ``started`` gets the start of a locked package, and can end the download.
    """
    try:
        _download(release, dest, progress, should_stop or (lambda: False), timeout, started)
    except BaseException:
        try:
            os.unlink(dest)
        except OSError:
            pass
        raise


def _download(release, dest, progress, should_stop, timeout, started) -> None:
    import requests
    response = None
    try:
        url = release.url
        for _hop in range(_MAX_REDIRECTS + 1):
            if should_stop():
                raise DownloadStopped()
            if urlsplit(url).scheme != "https":
                raise DownloadFailed(
                    "The download was sent to an address that is not secure.", url)
            response = requests.get(
                url, stream=True, timeout=timeout, auth=_no_auth,
                allow_redirects=False,
                headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
            )
            if response.status_code not in (301, 302, 303, 307, 308):
                break
            url = urljoin(url, response.headers.get("Location") or "")
            response.close()
        else:
            raise DownloadFailed("GitHub sent the download in circles.")
        if should_stop():
            raise DownloadStopped()  # the caller may have removed dest by now
        if response.status_code != 200:
            raise DownloadFailed(
                f"GitHub did not give the package (HTTP {response.status_code}).")

        digest = hashlib.sha256()
        done, start = 0, b""
        with open(dest, "wb") as f:
            for chunk in response.iter_content(256 * 1024):
                if should_stop():
                    raise DownloadStopped()
                done += len(chunk)
                if done > release.size:
                    break
                f.write(chunk)
                digest.update(chunk)
                if started is not None:
                    start += chunk
                    if len(start) >= package_lock.START or done == release.size:
                        started(start)
                        started = None
                if progress:
                    progress(done, release.size)
        if done != release.size or digest.hexdigest() != release.sha256:
            raise DownloadFailed(
                "The downloaded package is damaged or incomplete.",
                f"{done} of {release.size} bytes, sha256 {digest.hexdigest()}")
    except requests.exceptions.RequestException as e:
        if response is not None and response.status_code == 200:
            raise DownloadFailed(
                "The connection to GitHub was lost during the download.",
                str(e)) from e
        raise GitHubUnreachable(str(e)) from e
    except OSError as e:
        if e.errno == errno.ENOSPC:
            raise DownloadFailed(
                "This computer has no disk space left for the package.", str(e)) from e
        raise DownloadFailed(
            "This computer could not save the package.", str(e)) from e
    finally:
        if response is not None:
            response.close()


def fetch(release: ServerRelease, dest: str,
          progress: Optional[Callable[[int, int], None]] = None,
          should_stop: Optional[Callable[[], bool]] = None) -> ServerRelease:
    """Download to ``dest``, and open it when it is locked. Returns what is at
    ``dest`` now: for a locked release another name, size and sha256."""
    if not release.locked:
        download(release, dest, progress, should_stop)
        return release
    from utils import license_online
    if not license_online.has_session():
        raise CantOpen(license_online.SIGN_IN_FIRST)
    key = []

    def started(start: bytes) -> None:      # without the key the rest is for nothing
        try:
            header = package_lock.header_in(start)
        except package_lock.BadPackage as e:
            raise CantOpen(str(e)) from e
        if (header.version, header.name) != (release.version, release.plain_name):
            raise CantOpen("The package does not contain what its name says.",
                           f"{release.name}: {header.name}")
        key.append(_key_for(header))

    locked = dest + package_lock.ENDING
    try:
        download(release, locked, progress, should_stop, started=started)
        return _open(locked, key[0], dest, release, None, should_stop)
    finally:
        try:
            os.unlink(locked)
        except OSError:
            pass


def _key_for(header: package_lock.Header) -> bytes:
    from utils import license_online
    key, why = license_online.package_key(header)
    if key is None:
        raise CantOpen(why)
    return key


def _open(locked: str, key: bytes, dest: str, release: ServerRelease,
          progress, should_stop) -> ServerRelease:
    try:
        said = package_lock.unlock(locked, key, dest, progress, should_stop)
    except package_lock.Stopped as e:
        raise DownloadStopped() from e
    except package_lock.WrongKey as e:
        raise CantOpen("The license server gave a key that does not open this package. "
                       "Try again later, or ask for help.", str(e)) from e
    except package_lock.BadPackage as e:
        raise CantOpen(str(e)) from e
    except OSError as e:
        raise CantOpen("This computer has no disk space left for the package."
                       if e.errno == errno.ENOSPC else
                       "This computer could not save the package.", str(e)) from e
    return ServerRelease(version=said.version, name=said.name, size=said.size,
                         sha256=said.sha256, url=release.url)


class SharedDownload:
    """One file for several servers: the first that needs it downloads it, the
    others wait for that. It stays on this computer as long as this object.
    The calls block."""

    chosen = False      # the user picked a file, nothing comes from GitHub

    def __init__(self, release: Optional[ServerRelease] = None):
        self.release = release
        self.path = ""
        self.got: Optional[ServerRelease] = None    # what is at path
        self._folder = None
        self._there = 0         # bytes, for those who wait
        self._looks, self._loads = _Turn(), _Turn()

    def look_up(self) -> ServerRelease:
        return self.release

    def download(self, progress=None, should_stop=None) -> str:
        """Where it is now. A server takes a wheel only under its own name."""
        release = self.look_up()

        def told(done: int, total: int) -> None:
            self._there = done
            if progress is not None:
                progress(done, total)

        def waits() -> None:
            if should_stop is not None and should_stop():
                raise DownloadStopped()
            if progress is not None:
                progress(self._there, release.size)

        def work() -> str:
            if not self.path:
                try:
                    self._folder = self._folder or tempfile.TemporaryDirectory(prefix="netgen-download-")
                except OSError as e:
                    raise DownloadFailed("This computer could not save the package.", str(e)) from e
                path = os.path.join(self._folder.name, release.plain_name)
                self.got = self._get(path, told, should_stop)
                self.path = path
            return self.path
        return self._loads.take(work, waits)

    def _get(self, path: str, told, should_stop) -> ServerRelease:
        return fetch(self.release, path, told, should_stop)


class NewestWheel(SharedDownload):
    """The wheel of the newest release, for an upgrade. It is looked up and
    downloaded once: the upgrade can go on after a question, or over SSH, and
    several servers can be upgraded with it at the same time."""

    def look_up(self) -> ServerRelease:
        def work() -> ServerRelease:
            if self.release is None:
                self.release = fetch_latest_wheel()
            return self.release
        return self._looks.take(work)


class LockedFile(SharedDownload):
    """A locked package that the user picked on this computer. It is opened
    once, also for several servers."""

    chosen = True

    def __init__(self, path: str):
        super().__init__()
        self._file = path
        self._said: Optional[package_lock.Header] = None

    def look_up(self) -> ServerRelease:
        if self.release is None:
            try:
                said = self._said = package_lock.read_header(self._file)
            except package_lock.BadPackage as e:
                raise CantOpen(str(e)) from e
            except OSError as e:
                raise CantOpen("This computer can't read the package.", str(e)) from e
            self.release = ServerRelease(
                version=said.version, name=said.name + package_lock.ENDING, size=said.size,
                sha256=said.sha256, url="", locked=True)
        return self.release

    def _get(self, path: str, told, should_stop) -> ServerRelease:
        return _open(self._file, _key_for(self._said), path, self.release, told, should_stop)


class _Turn:
    """One at a time does the work. Whoever waited while that failed gets the
    same answer: five servers don't wait five times for a GitHub that is not
    there."""

    def __init__(self):
        self._lock = threading.Lock()
        self._failed = (0.0, None)

    def take(self, work, waits=lambda: None):
        since = time.monotonic()
        while not self._lock.acquire(timeout=.2):
            waits()
        try:
            when, error = self._failed
            if error is not None and when >= since:
                raise error
            try:
                return work()
            except ServerReleaseError as e:
                if not isinstance(e, DownloadStopped):      # that is the wish of one only
                    self._failed = (time.monotonic(), e)
                raise
        finally:
            self._lock.release()


# ───────────────────────────────────────────────── scripts for the server
#
# POSIX sh (dash on Ubuntu). Run them as: sh -c <_shquote(script)>. They
# answer with lines starting "ng-" so that anything a login shell prints
# is ignored.

_SUM_FN = r"""
sum256() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum <"$1"
  elif command -v shasum >/dev/null 2>&1; then shasum -a 256 <"$1"
  else openssl dgst -sha256 <"$1"
  fi | sed -n 's/^.*\([0-9a-f]\{64\}\).*$/\1/p'
}
"""


def prepare_script(need_sudo: bool) -> str:
    """Check the server and create the private package directory.

    Answers "ng-arch <machine>", then "ng-need sudo|sum" when something
    is missing, else "ng-dir <path>" and the free space as "ng-free <KB>
    <mount point>" for the directory and "ng-opt <KB> <mount point>" for
    /opt.

    First removes this user's old package directories, which an attempt
    that lost its connection leaves behind. Only call it while no install
    is running: that one still needs its own.
    """
    sudo = ("sudo -n sh -c : >/dev/null 2>&1 || { echo 'ng-need sudo'; exit 0; }\n"
            if need_sudo else "")
    return (
        'arch=$(uname -m)\n'
        'echo "ng-arch $arch"\n'
        '[ "$arch" = x86_64 ] || exit 0\n'
        + sudo +
        'command -v sha256sum >/dev/null 2>&1 || command -v shasum >/dev/null 2>&1 ||\n'
        '  command -v openssl >/dev/null 2>&1 || { echo "ng-need sum"; exit 0; }\n'
        # "/tmp/": find does not enter /tmp itself where that is a symlink.
        f"find /tmp/ -maxdepth 1 -type d -name {_shquote(REMOTE_DIR_GLOB)} \\\n"
        f'  -user "$(id -u)" -mmin +{int(LEFTOVER_AGE)} -exec rm -rf {{}} + 2>/dev/null\n'
        f'd=$(mktemp -d {REMOTE_DIR_TEMPLATE}) || exit 0\n'
        'echo "ng-dir $d"\n'
        # printf: some awks print large numbers as 2.1e+09.
        """space() { df -Pk "$1" 2>/dev/null |\n"""
        """  awk -v more="$2" 'NR==2 && $4 ~ /^[0-9]+$/ {printf "%.0f %s\\n", $4 + more, $6}'; }\n"""
        'echo "ng-free $(space "$d" 0)"\n'
        # An unpack that failed earlier may still fill /opt. The install
        # removes it before it unpacks again, so that space counts as free.
        "old=$(du -sk /opt/netgen-server.new /opt/netgen-server.failed 2>/dev/null "
        "| awk '{n += $1} END {print n + 0}')\n"
        '[ -d /opt ] && o=/opt || o=/\n'
        'echo "ng-opt $(space "$o" "${old:-0}")"\n'
    )


def download_script(release: ServerRelease, remote_dir: str) -> str:
    """Download the package on the server itself and check its sha256.

    Answers "ng-bytes <n>" about once a second, then "ng-ok" or
    "ng-fail <reason> [detail]". When the client goes away the next
    answer hits a closed pipe and the script stops the download and
    removes the directory.

    The wget branch follows redirects by hand: wget has no option that
    keeps them on https. Proxy settings are the server's own.
    """
    return (
        f"d={_shquote(remote_dir)}\n"
        f"f={_shquote(remote_dir + '/' + release.name)}\n"
        f"url={_shquote(release.url)}\n"
        f"want={_shquote(release.sha256)}\n"
        f"size={int(release.size)}\n"
        f"idle_max={int(NO_DATA_LIMIT)}\n"
        f"time_max={int(DOWNLOAD_LIMIT)}\n"
        + _SUM_FN + r"""
pid=; last=0; idle=0; secs=0
end() {
  if [ -n "$pid" ]; then kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null; pid=; fi
}
gone() { trap '' HUP INT TERM PIPE; end; rm -rf "$d"; exit 1; }
trap gone HUP INT TERM PIPE
say() { printf '%s\n' "$*" || gone; }
fail() { end; rm -f "$f" "$d/pid"; say "ng-fail $*"; exit 0; }
run() {
  "$@" </dev/null >"$d/out" 2>&1 &
  pid=$!
  echo "$pid" >"$d/pid"
  while kill -0 "$pid" 2>/dev/null; do
    sleep 1
    [ -d "$d" ] || gone
    n=0
    if [ -f "$f" ]; then n=$(wc -c <"$f" | tr -d ' '); fi
    say "ng-bytes $n"
    if [ "$n" -gt "$last" ]; then last=$n; idle=0; else idle=$((idle + 1)); fi
    secs=$((secs + 1))
    if [ "$n" -gt "$size" ]; then fail checksum; fi
    if [ "$idle" -ge "$idle_max" ] && kill -0 "$pid" 2>/dev/null; then fail silent; fi
    if [ "$secs" -ge "$time_max" ]; then fail slow; fi
  done
  wait "$pid"
  rc=$?
  pid=
  rm -f "$d/pid"
  return "$rc"
}
if command -v curl >/dev/null 2>&1; then
  run curl -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 10 \
    --max-time "$time_max" -o "$f" "$url" || fail curl "$rc"
elif command -v wget >/dev/null 2>&1; then
  hops=0
  until run wget -q -S --tries=1 --timeout=10 --max-redirect=0 -O "$f" "$url"; do
    next=$(sed -n 's/^ *[Ll]ocation: *\([^ ]*\).*$/\1/p' "$d/out" | tr -d '\r' | tail -n 1)
    [ -n "$next" ] || fail wget "$rc"
    case $next in https://*) url=$next ;; *) fail insecure ;; esac
    hops=$((hops + 1))
    if [ "$hops" -gt 5 ]; then fail wget "$rc"; fi
  done
else
  fail notool
fi
[ "$(sum256 "$f")" = "$want" ] || fail checksum
rm -f "$d/out"
say ng-ok
""")


def verify_script(release: ServerRelease, remote_dir: str) -> str:
    """Check the copied package: answers "ng-ok" or "ng-fail checksum"."""
    return (
        f"f={_shquote(remote_dir + '/' + release.name)}\n"
        f"want={_shquote(release.sha256)}\n"
        + _SUM_FN +
        'if [ "$(sum256 "$f")" = "$want" ]; then echo ng-ok; '
        'else rm -f "$f"; echo "ng-fail checksum"; fi\n'
    )


def cleanup_script(remote_dir: str) -> str:
    """Stop a download still running in the directory, then remove it.

    The directory may be hours old and its process number in use by
    something else by now, so only a command line that names the
    directory (its name is random) is stopped."""
    return (
        f"d={_shquote(remote_dir)}\n"
        'p=$(cat "$d/pid" 2>/dev/null)\n'
        'if [ -n "$p" ]; then\n'
        '  args=$({ ps -o args= -p "$p" || tr "\\0" " " <"/proc/$p/cmdline"; } 2>/dev/null)\n'
        '  case "$args" in *"$d"*) kill "$p" 2>/dev/null ;; esac\n'
        'fi\n'
        'rm -rf "$d"\n'
    )


def server_download_problem(answer: str) -> str:
    """"ng-fail ..." from download_script as a phrase that completes
    "The server could not download the package: ..."."""
    word, _, detail = answer.partition(" ")
    if word in ("curl", "wget"):
        # curl 5/6/7/28/35: name lookup, connect, timeout, TLS. wget 4/5:
        # network, TLS.
        if (word, detail) in {("curl", "5"), ("curl", "6"), ("curl", "7"),
                              ("curl", "28"), ("curl", "35"),
                              ("wget", "4"), ("wget", "5")}:
            return f"it can't reach GitHub ({word} code {detail})"
        return f"the download stopped ({word} code {detail})"
    return {
        "notool": "it has no curl or wget",
        "silent": "it got no answer from GitHub",
        "slow": "it took too long",
        "checksum": "the file it got did not match the checksum",
        "insecure": "it was sent to an address that is not https",
    }.get(word, "the download stopped")
