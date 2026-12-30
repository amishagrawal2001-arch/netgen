#!/usr/bin/env python3
"""What this server needs before DPDK, the RDMA tools, Docker, Ollama or the
telemetry collector can be installed.

The admin console and the client show the answer before an install can start,
and the installers work with the same one. Nothing here changes the server: apt
works on a temporary folder.

    python3 install_checks.py dpdk|rdma|docker|ollama|telemetry [--rebuild] [--json]
        The list of checks. Exit code 0: the install can start. --rebuild:
        DPDK shall be built again, or the RDMA tools installed again.
    python3 install_checks.py sources DIR
        For the installers: options that make apt use the NVIDIA packages of
        the version that is installed here. DIR has to stay while they are used.
    python3 install_checks.py packages DIR [--again]
        For install_rdma.sh, after apt-get update: what can be installed.
        --again: also what is here and can be installed once more.
    python3 install_checks.py proxy
        For install_tool.sh: the proxy of this server, if it has one.

Runs with the Python of the server, without any package: 3.8 and newer.
"""
import concurrent.futures
import glob
import http.client
import itertools
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = ""       # the tests look at a folder instead of the real server

NVIDIA = "0x15b3"

# RDMA tests need these.
RDMA_NEEDED = ("rdma-core", "ibverbs-utils", "perftest")
# DPDK needs these to be built for an NVIDIA/Mellanox card.
RDMA_FOR_DPDK = ("libibverbs-dev", "librdmacm-dev")
# Good to have. RDMA tests run without them.
RDMA_EXTRAS = ("rdmacm-utils", "numactl", "infiniband-diags", "libibumad-dev",
               "libibmad-dev", "libibnetdisc-dev", "python3-pyverbs", "opensm",
               "mstflint")
RDMA_MODULES = ("ib_uverbs", "rdma_cm", "rdma_ucm", "ib_umad")

# The same as missing_essentials() in install_dpdk.sh.
DPDK_NEEDED = ("build-essential", "meson", "ninja-build", "pkg-config",
               "libnuma-dev", "libelf-dev", "python3-pyelftools")
DPDK_ONLY_TO_BUILD_IT = ("libelf-dev", "python3-pyelftools")
DPDK_SITES = ("dpdk.org:443", "github.com:443")
DPDK_SOURCE = "/opt/dpdk-build"
DPDK_VERSION, DPDK_NEWER = "23.11", "23.11.8"

# Ollama comes from GitHub, its language model from its own site.
OLLAMA_SITES = ("github.com:443", "release-assets.githubusercontent.com:443",
                "registry.ollama.ai:443")
OLLAMA_TOOLS = ("curl", "zstd")

# Telegraf and Prometheus. The client can bring both files instead.
TELEMETRY_SITES = ("dl.influxdata.com:443", "github.com:443",
                   "release-assets.githubusercontent.com:443")
TELEMETRY_BROUGHT = "/var/tmp/netgen-telemetry-files"
TELEMETRY_PORT = 9090

# Linux drivers of cards that DPDK works with while Linux keeps them.
STAYS_WITH_LINUX = {"mlx4_core", "mlx5_core", "mana"}
RDMA_DRIVERS = {"mlx5_core", "mlx4_core", "bnxt_en", "ice", "cxgb4", "qede",
                "hns3", "ionic", "efa", "mana"}

# Packages of the card maker's network software. An install must not replace
# or remove one: that can take the cards of the server down.
CARD_SOFTWARE = re.compile(
    r"mlnx|mlx|mellanox|mofed|ofed|doca|nvidia|cuda|rdma|ibverbs|ibumad|"
    r"ibmad|ibnetdisc|infiniband|^ucx|dpdk|^librte")

# A new version of these restarts what runs all containers of a server.
CONTAINERS = ("containerd", "containerd.io", "runc")

DOCA_ADDRESS = re.compile(
    r"(https?://linux\.mellanox\.com/public/repo/doca/)([^/\s\]]+)"
    r"(/[^\s\]]*)?")


# ─── the server ──────────────────────────────────────────────────────────────

def _path(path):
    return ROOT + path


def _read(path):
    try:
        with open(_path(path), encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def run(cmd, timeout=60, **more_env):
    """(exit code, everything it printed). (None, why) when it did not run."""
    env = dict(os.environ, LC_ALL="C", DEBIAN_FRONTEND="noninteractive")
    env.setdefault("HOME", "/root")
    env["PATH"] = env.get("PATH", "") + ":/usr/sbin:/usr/bin:/sbin:/bin"
    env.update(more_env)
    try:
        done = subprocess.run(cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout,
                              stdin=subprocess.DEVNULL, env=env)
    except subprocess.TimeoutExpired:
        return None, f"no answer within {timeout} seconds"
    except OSError as exc:
        return None, str(exc)
    return done.returncode, done.stdout.decode("utf-8", errors="replace")


def installed(names):
    """{package: version} of those that are installed. '*' works in a name."""
    _, out = run(["dpkg-query", "-W",
                  "-f=${Package}\t${Status}\t${Version}\n", *names])
    found = {}
    for line in out.splitlines():
        parts = line.split("\t")
        # "hold ok installed" is a package kept at its version.
        if len(parts) == 3 and parts[1].endswith(" ok installed"):
            found[parts[0]] = parts[2]
    return found


def _here_without_package(name):
    """Some tools can also come from pip or from a hand-made install."""
    program = {"meson": "meson", "ninja-build": "ninja",
               "pkg-config": "pkg-config", "git": "git", "curl": "curl",
               "zstd": "zstd"}.get(name)
    if program:
        return bool(shutil.which(program))
    if name == "python3-pyelftools":
        return run(["python3", "-c", "import elftools"], 20)[0] == 0
    return False


def missing_of(names):
    found = installed(names)
    return [n for n in names
            if n not in found and not _here_without_package(n)]


def pci_cards():
    """[{vendor, kind, driver}] of the network cards."""
    cards = []
    for folder in sorted(glob.glob(_path("/sys/bus/pci/devices/*"))):
        def value(name):
            try:
                with open(os.path.join(folder, name)) as f:
                    return f.read().strip().lower()
            except OSError:
                return ""
        kind = value("class")
        if not kind.startswith("0x02"):
            continue
        link = os.path.join(folder, "driver")
        cards.append({"vendor": value("vendor"), "kind": kind,
                      "driver": os.path.basename(os.path.realpath(link))
                      if os.path.exists(link) else ""})
    return cards


def free_mb(path):
    path = _path(path)
    while not os.path.isdir(path) and path not in ("", "/"):
        path = os.path.dirname(path)
    try:
        return shutil.disk_usage(path or "/").free // (1024 * 1024)
    except OSError:
        return None


def package_lock_holder():
    """Name of the program that installs packages right now, or ""."""
    try:
        nodes = {os.stat(_path(p)).st_ino for p in (
            "/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock",
            "/var/lib/apt/lists/lock", "/var/cache/apt/archives/lock")
                 if os.path.exists(_path(p))}
    except OSError:
        return ""
    for line in _read("/proc/locks").splitlines():
        parts = line.split()
        # "->" marks one that waits for the lock.
        if len(parts) > 5 and parts[1] != "->" and \
                parts[5].rsplit(":", 1)[-1].isdigit() and \
                int(parts[5].rsplit(":", 1)[-1]) in nodes:
            return _read(f"/proc/{parts[4]}/comm").strip() or "another program"
    return ""


# ─── network ─────────────────────────────────────────────────────────────────

def _apt_proxy():
    _, out = run(["apt-config", "dump"], 20)
    found = re.findall(r'^Acquire::https?::Proxy "([^"]+)";$', out or "", re.M)
    proxy = found[-1] if found else (os.environ.get("http_proxy")
                                     or os.environ.get("https_proxy") or "")
    return "" if proxy == "DIRECT" else proxy


def site_of(address):
    """host:port of a web address; "local" for packages on this server."""
    if re.match(r"(file|copy|cdrom|mirror\+file):", address):
        return "local"
    m = re.match(r"(?:[\w+]*?(https?|ftp))://(?:[^@/]*@)?(\[[^\]]+\]|[^:/]+)"
                 r"(?::(\d+))?", address)
    if not m:
        return ""
    port = m.group(3) or ("443" if m.group(1) == "https" else "80")
    return f"{m.group(2).strip('[]')}:{port}"


def _connects(host, port, family, seconds):
    try:
        found = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
    except OSError:
        return False
    for kind, how, proto, _, where in found[:3]:
        with socket.socket(kind, how, proto) as s:
            s.settimeout(seconds)
            try:
                s.connect(where)
                return True
            except OSError:
                continue
    return False


def sites_that_answer(sites, seconds=6):
    """Those of the host:port sites that take a connection. All are asked at
    once, over IPv4 and over IPv6: a server can have one that leads nowhere."""
    good, lock = set(), threading.Lock()

    def ask(site, family):
        host, port = site.rsplit(":", 1)
        if _connects(host, int(port), family, seconds - 1):
            with lock:
                good.add(site)

    threads = [threading.Thread(target=ask, args=(s, f), daemon=True)
               for s in set(sites) for f in (socket.AF_INET, socket.AF_INET6)]
    for t in threads:
        t.start()
    # Looking up a name can take much longer than allowed: don't wait for that.
    until = time.monotonic() + seconds
    while time.monotonic() < until and any(t.is_alive() for t in threads):
        with lock:
            if len(good) == len(set(sites)):
                break
        time.sleep(0.05)
    with lock:
        return set(good)


def _connect(address, timeout, source_address=None):
    """A connection to (host, port), IPv4 and IPv6 in turns, as apt does it.

    Python alone tries every IPv6 address first, each for the whole time: on a
    server whose IPv6 leads nowhere one file took minutes."""
    found = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
    turns = itertools.chain(*itertools.zip_longest(
        [f for f in found if f[0] == socket.AF_INET],
        [f for f in found if f[0] != socket.AF_INET]))
    until = time.monotonic() + timeout
    failed = OSError(f"{address[0]} has no address")
    for kind, how, proto, _, where in filter(None, turns):
        left = until - time.monotonic()
        if left <= 0:
            break
        s = None
        try:
            s = socket.socket(kind, how, proto)
            s.settimeout(min(3, left))
            s.connect(where)
            s.settimeout(timeout)
            return s
        except OSError as exc:
            failed = exc
            if s:
                s.close()
    raise failed


def _connecting(kind):
    """The class of http.client, with connections made by _connect."""
    def make(host, **settings):
        connection = kind(host, **settings)
        connection._create_connection = _connect
        return connection
    return make


class _Http(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_connecting(http.client.HTTPConnection), req)


class _Https(urllib.request.HTTPSHandler):
    def __init__(self, context):
        super().__init__(context=context)
        self.context = context

    def https_open(self, req):
        return self.do_open(_connecting(http.client.HTTPSConnection), req,
                            context=self.context)


def _open(url, first_byte_only, timeout=8):
    proxy = _apt_proxy_cached()
    # A Python that came with netgen may not know where Ubuntu keeps these.
    bundle = "/etc/ssl/certs/ca-certificates.crt"
    handlers = [
        urllib.request.ProxyHandler(
            {"http": proxy, "https": proxy} if proxy else {}),
        _Http(), _Https(ssl.create_default_context(
            cafile=bundle if os.path.isfile(bundle) else None))]
    headers = {"User-Agent": "netgen-install-check"}
    if first_byte_only:
        headers["Range"] = "bytes=0-0"
    return urllib.request.build_opener(*handlers).open(
        urllib.request.Request(url, headers=headers), timeout=timeout)


_PROXY = []


def _apt_proxy_cached():
    if not _PROXY:
        _PROXY.append(_apt_proxy())
    return _PROXY[0]


def file_there(url):
    """True, False when the site says that it has no such file, or None when
    nobody can tell."""
    try:
        with _open(url, True):
            return True
    except urllib.error.HTTPError as exc:
        return False if exc.code in (404, 410) else None
    except (OSError, ValueError):
        return None


def files_there(urls, seconds=20):
    """What file_there says about each. A site that keeps everybody waiting
    does not hold up the user: after some time the rest is "nobody can tell"."""
    urls = list(urls)
    if not urls:
        return {}
    until = time.monotonic() + seconds

    def ask(url):
        return file_there(url) if time.monotonic() < until else None

    with concurrent.futures.ThreadPoolExecutor(min(16, len(urls))) as pool:
        return dict(zip(urls, pool.map(ask, urls)))


# ─── package sources ─────────────────────────────────────────────────────────

def _quiet_settings(folder, only_releases):
    """Settings for an `apt-get update` that leaves the server as it is: no
    follow-up jobs, and on request only the signed summary of each source,
    which is small."""
    parts = os.path.join(folder, "apt.conf.d")
    os.makedirs(parts, exist_ok=True)
    for path in glob.glob(_path("/etc/apt/apt.conf.d/*")):
        if os.path.isfile(path):
            shutil.copy(path, parts)
    lines = [f"#clear APT::Update::{hook};" for hook in
             ("Pre-Invoke", "Post-Invoke", "Post-Invoke-Success")]
    if only_releases:
        _, out = run(["apt-config", "dump"], 20)
        kinds = set(re.findall(
            r"^Acquire::IndexTargets::(deb(?:-src)?::[\w-]+)", out or "", re.M))
        lines += [f'Acquire::IndexTargets::{k}::DefaultEnabled "false";'
                  for k in sorted(kinds)]
    with open(os.path.join(parts, "zzzz-netgen"), "w") as f:
        f.write("\n".join(lines) + "\n")
    config = os.path.join(folder, "apt.conf")
    with open(config, "w") as f:
        f.write(f'Dir::Etc::Parts "{parts}";\n')
    return {"APT_CONFIG": config}


def _update(folder, options=(), only_releases=False, lists="lists"):
    for name in (f"{lists}/partial", "cache/archives/partial"):
        os.makedirs(os.path.join(folder, name), exist_ok=True)
    return run(["apt-get", "update",
                "-o", f"Dir::State::Lists={folder}/{lists}",
                "-o", f"Dir::Cache={folder}/cache",
                "-o", "APT::Sandbox::User=root",
                "-o", "Acquire::Retries=0",
                "-o", "Acquire::http::Timeout=8",
                "-o", "Acquire::https::Timeout=8", *options],
               timeout=60, **_quiet_settings(folder, only_releases))


def _in_words(problem):
    key = re.search(r"NO_PUBKEY (\w+)", problem)
    if key:
        return f"its signing key {key.group(1)} is not on this server"
    if re.search(r"EXPKEYSIG|KEYEXPIRED|REVKEYSIG", problem):
        return "its signing key is no longer valid"
    if re.search(r"\b404\b|does not have a Release file", problem):
        return "it no longer exists at this address (404)"
    if re.search(r"resolv|onnect|timed out|timeout|unreachable", problem):
        return "it does not answer"
    if "is expired" in problem or "not valid yet" in problem:
        return "its list has the wrong date: check the clock of this server"
    if "is not signed" in problem or "no longer signed" in problem:
        return "it is not signed"
    return re.sub(r"\s+", " ", problem).strip()[:160] or "it does not work"


def broken_sources(update_output):
    """{address: what is wrong} from the output of apt-get update."""
    found, lines = {}, update_output.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"Err:\d+ (\S+)", line)
        if m:
            why = " ".join(l.strip() for l in _indented(lines[i + 1:]))
            found.setdefault(m.group(1).rstrip("/"), _in_words(why))
            continue
        m = (re.match(r"E: The repository '(\S+).*'( is .*| does .*)", line)
             or re.match(r"E: Release file for (\S+?)/dists/\S+( is .*)", line)
             or re.match(r"W: Failed to fetch (\S+?)/dists/\S+\s+(.*)", line))
        if m:
            found.setdefault(m.group(1).rstrip("/"), _in_words(m.group(2)))
    return found


def _indented(lines):
    for line in lines:
        if not line.startswith("  "):
            return
        yield line


def _source_of(url, sources):
    """The one of the sources that a file comes from, or ""."""
    return max((s for s in sources if url.startswith(s + "/")),
               key=len, default="")


def _source_files():
    return ([p for p in [_path("/etc/apt/sources.list")] if os.path.isfile(p)]
            + sorted(p for p in glob.glob(_path("/etc/apt/sources.list.d/*"))
                     if p.endswith((".list", ".sources"))))


def _doca_entries(path):
    """The parts of a file with package sources that name NVIDIA's DOCA."""
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    if path.endswith(".sources"):
        entries = [e for e in re.split(r"\n\s*\n", text)
                   if not re.search(r"^Enabled:\s*(no|false|0)", e, re.M | re.I)]
    else:
        entries = [line for line in text.splitlines()
                   if line.lstrip().startswith("deb")]
    return [e for e in entries
            if DOCA_ADDRESS.search(re.sub(r"(?m)^\s*#.*$", "", e))]


def _installed_doca():
    """The DOCA version of this server, like 3.3.0, or ""."""
    found = installed(["doca-*"])
    for name in ("doca-runtime", "doca-ofed", "doca-all", "doca-networking",
                 "doca-host"):
        m = re.match(r"(\d+\.\d+\.\d+)-", found.get(name, ""))
        if m:
            return m.group(1)
    for version in found.values():
        m = re.match(r"(\d+\.\d+\.\d)\d{3}-", version)
        if m:
            return m.group(1)
    return ""


def _doca_folders(base, rest):
    """Folders of NVIDIA's site that can have the packages of this server,
    the most likely one first."""
    known = _installed_doca()
    if known:
        yield known
    # Only a part of DOCA is installed. Find the folder by its rdma-core.
    version = installed(["rdma-core"]).get("rdma-core")
    if not version:
        return
    _, arch = run(["dpkg", "--print-architecture"], 10)
    try:
        with _open(base, False) as page:
            text = page.read(1024 * 1024).decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return
    names = sorted({n for n in re.findall(r'href="(\d+\.\d+\.\d+)/"', text)},
                   key=lambda n: [int(x) for x in n.split(".")], reverse=True)
    file = f"{rest.strip('/')}/rdma-core_{version.split(':')[-1]}_" \
           f"{(arch or '').strip()}.deb"
    there = files_there(f"{base}{n}/{file}" for n in names[:60] if n != known)
    for name in names:
        if there.get(f"{base}{name}/{file}"):
            yield name


def matching_nvidia(folder):
    """NVIDIA's packages of the version that is installed on this server.

    NVIDIA's folder "latest" gets a new version every few months, with another
    signing key. A server that points to it can then install nothing from it:
    its own version is gone there, and the new one would replace the network
    software in use. NVIDIA keeps every version in a folder of its own.

    Returns {"from", "to", "sources", "try"}: the names of the folders, options
    for apt to use, and further ones for a try without touching the server.
    None when there is nothing to change or it does not work.
    """
    entries = {p: _doca_entries(p) for p in _source_files()}
    entries = {p: found for p, found in entries.items() if found}
    if not entries:
        return None
    base, now, rest = DOCA_ADDRESS.search(
        next(iter(entries.values()))[0]).groups()
    for number, version in enumerate(_doca_folders(base, rest or "")):
        if version == now:
            return None
        work = os.path.join(folder, f"nvidia{number}")
        options = _with_other_doca(work, entries, version)
        if options:
            return {"from": now, "to": version, **options}
    return None


def _with_other_doca(work, entries, version):
    def moved(text):
        return DOCA_ADDRESS.sub(
            lambda m: f"{m.group(1)}{version}{m.group(3) or ''}", text)

    parts, alone = os.path.join(work, "parts"), os.path.join(work, "alone")
    lists = os.path.join(work, "lists")
    for name in (parts, alone, lists):
        os.makedirs(name)
    main = os.path.join(work, "sources.list")
    open(main, "w").close()
    for path in _source_files():
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
        target = main if path.endswith("/sources.list") else \
            os.path.join(parts, os.path.basename(path))
        with open(target, "w", encoding="utf-8") as f:
            f.write(moved(text) if path in entries else text)
    for path, found in entries.items():
        with open(os.path.join(alone, os.path.basename(path)), "w") as f:
            f.write(moved("\n\n".join(found)) + "\n")
    # The lists that are here, and the one of this folder. The server's own
    # signing key has to fit: nothing is trusted that was not trusted before.
    for path in glob.glob(_path("/var/lib/apt/lists/*")):
        if os.path.isfile(path) and os.path.basename(path) != "lock":
            os.symlink(os.path.abspath(path),
                       os.path.join(lists, os.path.basename(path)))
    code, out = _update(work, [
        "-o", "Dir::Etc::sourcelist=/dev/null",
        "-o", f"Dir::Etc::sourceparts={alone}",
        "-o", "APT::Get::List-Cleanup=0"])
    if code != 0 or broken_sources(out) or not glob.glob(
            os.path.join(lists, f"*_doca_{version}_*Packages*")):
        return None
    sources = ["-o", f"Dir::Etc::sourcelist={main}",
               "-o", f"Dir::Etc::sourceparts={parts}"]
    return {"sources": sources + ["-o", "APT::Get::List-Cleanup=0"],
            "try": sources + ["-o", f"Dir::State::Lists={lists}",
                              "-o", f"Dir::Cache={work}/cache"]}


# ─── what an install would do ────────────────────────────────────────────────

def _names_below(output, title):
    m = re.search(rf"^{re.escape(title)}\n((?:  .*\n?)+)", output, re.M)
    return [n.rstrip("*") for n in m.group(1).split()] if m else []


def offered(names, options=()):
    """Those of the packages that some source of this server has."""
    _, out = run(["apt-cache", *options, "policy", *names], 60)
    found = set()
    for block in re.split(r"^(?=\S)", out or "", flags=re.M):
        m = re.match(r"(\S+):\n", block)
        if m and re.search(r"^  Candidate: (?!\(none\))\S", block, re.M):
            found.add(m.group(1))
    return [n for n in names if n in found]


def plan(names, options=()):
    """What apt would do to install the packages, without doing it.

    files: {address: package}, bytes, harm: what would happen to other
    software of the server, error: why apt can't do it."""
    code, out = run(["apt-get", "install", "-y", "--print-uris",
                     "-o", "Debug::NoLocking=1", *options, *names], 90)
    files, size = {}, 0
    for url, _, length in re.findall(r"^'([^']+)' (\S+) (\d+)", out, re.M):
        files[url] = url.rsplit("/", 1)[-1].split("_")[0]
        size += int(length)
    harm = [f"remove {n}" for n in
            _names_below(out, "The following packages will be REMOVED:")]
    harm += [f"downgrade {n}" for n in
             _names_below(out, "The following packages will be DOWNGRADED:")]
    harm += [f"replace {n}" for n in
             _names_below(out, "The following packages will be upgraded:")
             if CARD_SOFTWARE.search(n) or n in CONTAINERS]
    error = ""
    if code != 0:
        details = _names_and_reasons(out)
        errors = [line[3:] for line in out.splitlines()
                  if line.startswith("E: ")]
        error = "; ".join(details or errors[-2:]) or out.strip()[-200:]
    return {"files": files, "bytes": size, "harm": harm, "error": error}


def _names_and_reasons(output):
    """Lines like " libibverbs-dev : Depends: libibverbs1 (= 50) but 2601 ..."
    """
    return [re.sub(r"\s+", " ", m).strip() for m in re.findall(
        r"^ (\S+ : Depends: .*)$", output, re.M)][:3]


def look_at(names, options, broken):
    """Can the packages be had? broken: {source: what is wrong}.

    Returns {"ok": [...], "bytes", "not": {package: why}, "sources": the
    broken ones that packages would come from, "no_lists": True when it is
    not known yet}."""
    result = {"ok": [], "bytes": 0, "not": {}, "sources": set(),
              "no_lists": False}
    names = list(names)
    if not names:
        return result
    known = offered(names, options)
    have_lists = bool(glob.glob(_path("/var/lib/apt/lists/*Packages*"))
                      or glob.glob(_path("/var/lib/apt/lists/*Release")))
    for name in names:
        if name not in known and have_lists:
            result["not"][name] = "no package source of this server has it"
        elif name not in known:
            # A fresh server. The install gets the lists first.
            result["ok"].append(name)
            result["no_lists"] = True
    if not known:
        return result
    all_at_once = plan(known, options)
    groups = [(known, all_at_once)]
    if all_at_once["error"] or all_at_once["harm"]:
        groups = [([n], plan([n], options)) for n in known]
    wanted = {}
    for group, p in groups:
        for url in p["files"]:
            source = _source_of(url, broken)
            if source:
                wanted[url] = source
    there = files_there(wanted)
    for group, p in groups:
        # apt can still use the old list of a broken source. That only helps
        # as long as the files in it are there.
        gone = {u for u in p["files"] if there.get(u, True) is not True}
        if p["harm"] or p["error"]:
            why = ("it would " + ", ".join(p["harm"][:4])) if p["harm"] \
                else p["error"]
            result["not"].update({n: why for n in group})
            continue
        lost = {}
        for url in gone:
            result["sources"].add(wanted[url])
            lost[p["files"][url]] = (
                f"{site_of(url).split(':')[0]} no longer has this file"
                if there[url] is False else
                f"{site_of(url).split(':')[0]} does not deliver it")
        result["sources"].update(wanted[u] for u in p["files"] if u in wanted)
        for name in group:
            if name in lost:
                result["not"][name] = lost[name]
            elif lost and len(group) == 1:
                # One of the packages it needs is gone.
                result["not"][name] = next(iter(lost.values()))
            else:
                result["ok"].append(name)
        result["bytes"] += p["bytes"]
    if len(groups) == 1 and result["ok"] and \
            any(there.get(u, True) is not True for u in all_at_once["files"]):
        # Together with a lost file. Which of these packages need it?
        for name in [n for n in result["ok"] if n in known]:
            p = plan([name], options)
            if any(there.get(u, True) is not True for u in p["files"]):
                result["ok"].remove(name)
                result["not"][name] = "a package that it needs is gone"
    return result


def look_again(names, options, broken):
    """Which of the installed packages can be installed once more, in the
    version that is here: ({package: version}, {package: why not})."""
    here = installed(names)
    names = [n for n in names if n in here]
    if not names:
        return {}, {}
    # With its version: else apt takes a newer one, and that can replace the
    # network software of the card maker.
    code, out = run(["apt-get", "install", "-y", "--reinstall", "--print-uris",
                     "-o", "Debug::NoLocking=1", *options,
                     *(f"{n}={here[n]}" for n in names)], 90)
    if code != 0:
        why = next((line[3:] for line in (out or "").splitlines()
                    if line.startswith("E: ")), "apt can't do it")
        return {}, dict.fromkeys(names, why)
    lost = {n.split(":")[0]: "no package source has this version" for n in
            re.findall(r"^Reinstallation of (\S+) is not possible", out, re.M)}
    files = {url: url.rsplit("/", 1)[-1].split("_")[0] for url in
             re.findall(r"^'([^']+)' \S+ \d+", out, re.M)}
    for url, there in files_there(files).items():
        # Not sure is good enough for a source that works.
        if there is False or (there is None and _source_of(url, broken)):
            host = site_of(url).split(":")[0]
            lost[files[url]] = (f"{host} no longer has this file" if
                                there is False else f"{host} does not deliver it")
    return ({n: here[n] for n in names if n not in lost},
            {n: why for n, why in lost.items() if n in here})


# ─── the list of checks ──────────────────────────────────────────────────────

class Checks:
    """The rows for the user. state: ok, note (good to know), warn (the
    install works, but something will be missing), stop (it can't work)."""

    def __init__(self):
        self.rows = []

    def add(self, id, name, state, text, fix="", **more):
        self.rows.append({"id": id, "name": name, "state": state,
                          "text": text, "fix": fix, **more})


def _sentence(names, most=6):
    names = list(names)
    text = ", ".join(names[:most])
    return text + (f" and {len(names) - most} more" if len(names) > most else "")


def _count(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def _mb(size):
    return f"{max(1, round(size / 1e6))} MB"


def _gb(mb):
    return f"{mb / 1024:.1f} GB" if mb < 10240 else f"{mb // 1024} GB"


def _check_system(checks):
    values = dict(re.findall(r'^(\w+)="?([^"\n]*)"?$',
                             _read("/etc/os-release"), re.M))
    name = values.get("PRETTY_NAME") or values.get("ID") or "Linux"
    family = f"{values.get('ID', '')} {values.get('ID_LIKE', '')}"
    if values and not re.search(r"ubuntu|debian", family):
        checks.add("system", "Operating system", "stop",
                   f"{name}. This install works on Ubuntu and Debian only.")
    elif os.geteuid() != 0:
        checks.add("system", "Operating system", "stop",
                   f"{name}, but netgen does not run as root here, so it "
                   f"can't install packages.")
    else:
        checks.add("system", "Operating system", "ok", name)


def _check_busy(checks):
    half_done = [p for p in glob.glob(_path("/var/lib/dpkg/updates/*"))
                 if os.path.basename(p).isdigit()]
    holder = package_lock_holder()
    if holder:
        checks.add("busy", "Package system", "warn",
                   f"Busy: {holder} is installing packages on this server.",
                   "The install waits for it, up to 10 minutes.")
    elif half_done:
        checks.add("busy", "Package system", "stop",
                   "An earlier package install on this server was cut off.",
                   "Run this on the server: sudo dpkg --configure -a")
    else:
        checks.add("busy", "Package system", "ok",
                   "Free, no other install is running.")


def _package_sites():
    proxy = _apt_proxy_cached()
    if proxy:
        return {site_of(proxy)} - {""}
    _, out = run(["apt-get", "indextargets", "--format", "$(URI)"], 30)
    found = {site_of(line) for line in (out or "").splitlines()} - {""}
    if not found:
        # A new server has no package lists yet, and indextargets then prints
        # nothing. This only prints what an update would get: 'address' name 0
        _, out = run(["apt-get", "update", "-o", "APT::Sandbox::User=root",
                      "--print-uris"], 30)
        found = {site_of(address) for address in re.findall(
            r"^'([^']+)'", out or "", re.M)} - {""}
    return found


def _check_internet(checks, sites, good, more, good_more, needed):
    """sites: for packages. more: for DPDK itself, one of them is enough."""
    remote = {s for s in sites if s != "local"}
    names = sorted(s.split(":")[0] for s in good)
    silent = sorted(s.split(":")[0] for s in remote - good)
    if not needed:
        checks.add("internet", "Internet", "ok" if names else "note",
                   "Reachable." if names else
                   "Not reachable, but everything needed is already here.")
        return
    if not remote and not more:
        if sites:
            checks.add("internet", "Internet", "ok",
                       "Not needed: the package sources are on this server.")
        else:
            checks.add("internet", "Internet", "stop",
                       "This server has no package sources, so nothing can be "
                       "installed.",
                       "Add the package sources of Ubuntu in /etc/apt, then "
                       "check again.")
    elif not names and not good_more:
        checks.add(
            "internet", "Internet", "stop",
            "This server can't reach the internet. None of these answers: "
            f"{_sentence(silent + sorted(s.split(':')[0] for s in more))}.",
            "Give the server internet access, or set your proxy in "
            "/etc/apt/apt.conf.d, then check again.")
    elif more and not good_more:
        checks.add(
            "internet", "Internet", "stop",
            "The package servers answer, but not the sites that have DPDK: "
            + " or ".join(sorted(s.split(":")[0] for s in more)) + ".",
            "Allow one of the two in your firewall, or unpack "
            f"https://fast.dpdk.org/rel/dpdk-{dpdk_version()}.tar.xz into {DPDK_SOURCE} "
            "on this server.")
    elif silent:
        checks.add("internet", "Internet", "note",
                   f"Reachable. No answer from {_sentence(silent)}.")
    else:
        also = sorted(s.split(":")[0] for s in good_more)
        checks.add("internet", "Internet", "ok",
                   "Reachable. All package servers answer"
                   + (f", and {' and '.join(also)}." if also else "."))


def _repair_hint(result, broken):
    """What to do about the source that is in the way."""
    for source in sorted(result["sources"]):
        host = site_of(source).split(":")[0]
        return (f"The package source {source} does not work: "
                f"{broken.get(source, 'it does not deliver its files')}. "
                f"Repair or remove it in /etc/apt/sources.list.d"
                + (" (NVIDIA describes how to add its DOCA source and key)"
                   if "mellanox" in host else "") + ", then check again.")
    if any("no package source" in why for why in result["not"].values()):
        return ("On Ubuntu they are in \"universe\". Turn it on with: "
                "sudo add-apt-repository universe")
    return ""


def _check_packages(checks, id, name, needed, extras, options, broken, ready,
                    first=""):
    """One row about packages. ready: text when nothing is missing. first:
    words about when they are installed."""
    result = look_at([*needed, *extras], options, broken)
    lost = [n for n in needed if n in result["not"]]
    lost_extras = [n for n in extras if n in result["not"]]
    if not needed and not extras:
        checks.add(id, name, "ok", ready)
    elif lost:
        # The same reason for all of them is said once.
        whys = {}
        for n in lost:
            whys.setdefault(result["not"][n], []).append(n)
        checks.add(id, name, "stop", "Can't be installed: " + "; ".join(
            f"{_sentence(names)} ({why})" for why, names in whys.items()) + ".",
            _repair_hint(result, broken))
    else:
        text = (f"{_count(len(result['ok']), 'package')} to install"
                + (f" ({_mb(result['bytes'])})" if result["bytes"] else "")
                + (". This server has no package lists yet, the install gets "
                   "them first." if result["no_lists"] else
                   ", all can be downloaded.") + first)
        if lost_extras:
            text = (f"{_count(len(result['ok']), 'package')} to install. "
                    f"Not available: {_sentence(lost_extras)}. "
                    f"They are extras, tests work without them.{first}")
        checks.add(id, name, "warn" if lost_extras else
                   "note" if first else "ok", text)
    return result


def _check_sources(checks, broken, used, nvidia):
    """What the user should know about the package sources of the server."""
    if nvidia:
        why = next((why for s, why in broken.items() if DOCA_ADDRESS.match(s)),
                   "it has another version than this server")
        checks.add("nvidia", "NVIDIA packages", "note",
                   f"The NVIDIA package source of this server (folder "
                   f"\"{nvidia['from']}\") can't be used: {why}. The install "
                   f"takes the files from NVIDIA's folder for {nvidia['to']}, "
                   f"the version that is installed here. No setting of the "
                   f"server changes.")
    rest = {s: why for s, why in broken.items() if s not in used
            and not (nvidia and DOCA_ADDRESS.match(s))}
    if rest:
        checks.add("sources", "Package sources", "note",
                   "Not needed for this, but broken: " + "; ".join(
                       f"{s} ({why})" for s, why in sorted(rest.items())) + ".")


def _missing_modules(names):
    """Kernel modules that this kernel does not have."""
    if not shutil.which("modinfo"):
        return []
    return [n for n in names if run(["modinfo", "-n", n], 10)[0] != 0]


def _check_disk(checks, needed_mb, places):
    low = []
    least = None
    for place in places:
        free = free_mb(place)
        if free is None:
            continue
        least = free if least is None else min(least, free)
        if free < needed_mb:
            low.append(f"{_gb(free)} free for {place}")
    if low:
        checks.add("disk", "Disk space", "stop",
                   f"Not enough: {low[0]}, {_gb(needed_mb)} needed.",
                   "Free some space on the server, then check again.")
    elif least is not None:
        checks.add("disk", "Disk space", "ok",
                   f"{_gb(least)} free, {_gb(needed_mb)} needed.")


def dpdk_here():
    """(folder of the DPDK that install_dpdk.sh would keep, or "", can it
    drive an NVIDIA card)."""
    arch = os.uname().machine + "-linux-gnu"
    nvidia = any(c["vendor"] == NVIDIA and c["kind"].startswith("0x0200")
                 for c in pci_cards())
    fallback = ""
    for d in (f"/opt/netgen-dpdk/lib/{arch}", "/opt/netgen-dpdk/lib64",
              f"/usr/local/lib/{arch}", "/usr/local/lib", "/usr/local/lib64",
              f"/usr/lib/{arch}", "/usr/lib64",
              f"/opt/mellanox/dpdk/lib/{arch}", "/opt/mellanox/dpdk/lib64"):
        if not os.path.isfile(_path(f"{d}/pkgconfig/libdpdk.pc")):
            continue
        drives = bool(glob.glob(_path(f"{d}/librte_net_mlx5.*")) or glob.glob(
            _path(f"{d}/dpdk/pmds-*/librte_net_mlx5.*")))
        if not nvidia or drives:
            return d, drives
        fallback = fallback or d
    if fallback and not rdma_build_files():
        return fallback, False
    return "", False


def rdma_build_files():
    return os.path.isfile(_path("/usr/include/infiniband/mlx5dv.h"))


def _apt_picture(folder, wanted):
    """(what is wrong with the package sources, the matching NVIDIA folder).
    Nothing is asked when there is nothing to install."""
    if not wanted:
        return {}, None, ""
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        releases = pool.submit(_update, os.path.join(folder, "check"),
                               (), True)
        nvidia = pool.submit(matching_nvidia, folder)
        code, out = releases.result()
        broken = broken_sources(out)
        # A mistake in the settings of apt stops everything.
        errors = [line[3:] for line in out.splitlines()
                  if line.startswith("E: ")]
        wrong = "" if code == 0 or broken else \
            (errors[-1] if errors else out.strip()[-200:])
        return broken, nvidia.result(), wrong


def _check_again(checks, options, broken):
    """One row about the packages that a repair installs once more."""
    good, lost = look_again([*RDMA_NEEDED, *RDMA_FOR_DPDK, *RDMA_EXTRAS],
                            options, broken)
    whys = {}
    for name, why in lost.items():
        whys.setdefault(why, []).append(name)
    stay = "; ".join(f"{_sentence(names)} ({why})"
                     for why, names in whys.items())
    if good:
        checks.add("again", "Install again", "note" if lost else "ok",
                   f"{_count(len(good), 'package')} can be installed again, in "
                   f"the version that is here."
                   + (f" As they are: {stay}." if lost else ""))
    elif lost:
        checks.add("again", "Install again", "warn",
                   f"No package can be installed again: {stay}. The install "
                   f"only loads the kernel modules and checks the tools.")


def check_rdma(checks, folder, again=False):
    needed = missing_of(RDMA_NEEDED)
    for_dpdk, extras = missing_of(RDMA_FOR_DPDK), missing_of(RDMA_EXTRAS)
    wanted = [*needed, *for_dpdk, *extras]
    _check_system(checks)
    sites = _package_sites()
    good = sites_that_answer({s for s in sites if s != "local"})
    _check_internet(checks, sites, good, (), (), bool(needed or again))
    if not good and "local" not in sites:
        if wanted and not needed:
            checks.add("packages", "Packages", "warn",
                       f"The test tools are here. Missing: "
                       f"{_sentence(for_dpdk + extras)}.")
    else:
        broken, nvidia, wrong = _apt_picture(folder, wanted or again)
        options = nvidia["try"] if nvidia else ()
        if wrong:
            checks.add("packages", "Packages", "stop",
                       f"The package system of this server reports: {wrong}",
                       "Run this on the server to see more: sudo apt-get update")
        else:
            result = _check_packages(
                checks, "packages", "Packages", needed, for_dpdk + extras,
                options, broken,
                "The test tools and all their packages are already here.")
            if again:
                _check_again(checks, options, broken)
            _check_sources(checks, broken, result["sources"], nvidia)
    _check_disk(checks, 200, ("/usr", "/var"))

    cards = pci_cards()
    seen = len(glob.glob(_path("/sys/class/infiniband/*")))
    if seen:
        checks.add("cards", "RDMA cards", "ok",
                   f"{_count(seen, 'RDMA device')} found.")
    elif any(c["kind"].startswith("0x0207") or c["driver"] in RDMA_DRIVERS
             for c in cards):
        checks.add("cards", "RDMA cards", "ok",
                   "This server has a card for RDMA. The install loads the "
                   "kernel modules that it needs.")
    else:
        checks.add("cards", "RDMA cards", "warn",
                   "No card for RDMA was found. The tools can be installed, "
                   "but there is nothing to test with them.")
    lost = _missing_modules(RDMA_MODULES)
    if lost:
        checks.add("kernel", "Kernel modules", "warn",
                   f"The kernel of this server does not have: {_sentence(lost)}.",
                   "On cloud images they are in a package of their own: sudo "
                   "apt-get install linux-modules-extra-$(uname -r)")
    _check_busy(checks)


def dpdk_version():
    """The DPDK that install_dpdk.sh gets here: 23.11, and its maintenance
    version on Ubuntu after 24.04, where 23.11 itself can't be compiled."""
    release = _read("/etc/os-release")
    newer = re.search(r'^ID="?ubuntu"?$', release, re.M) and re.search(
        r'^VERSION_ID="?(\d+)\.', release, re.M)
    return DPDK_NEWER if newer and int(newer.group(1)) > 24 else DPDK_VERSION


def _dpdk_source_here():
    """One that can be compiled here: a failed install can have left another."""
    return os.path.isfile(_path(f"{DPDK_SOURCE}/meson.build")) and not (
        dpdk_version() != DPDK_VERSION
        and _read(f"{DPDK_SOURCE}/VERSION").strip() == "23.11.0")


def check_dpdk(checks, folder, rebuild=False, no_dpdk_drivers=()):
    cards = pci_cards()
    here, _ = ("", False) if rebuild else dpdk_here()
    names = [n for n in DPDK_NEEDED
             if not here or n not in DPDK_ONLY_TO_BUILD_IT]
    source_here = bool(here) or _dpdk_source_here()
    if not source_here:
        names.append("git")
    needed = missing_of(names)
    ethernet = [c for c in cards if c["kind"].startswith("0x0200")]
    nvidia_cards = [c for c in ethernet if c["vendor"] == NVIDIA]
    rdma = missing_of(RDMA_FOR_DPDK) if nvidia_cards and not here \
        and not rdma_build_files() else []

    _check_system(checks)
    sites = _package_sites()
    more = () if source_here else DPDK_SITES
    good = sites_that_answer({s for s in sites if s != "local"} | set(more))
    good_more = good & set(more)
    _check_internet(checks, sites, good - set(more), more, good_more,
                    bool(needed or rdma or more))
    if (good - set(more)) or "local" in sites:
        broken, nvidia, wrong = _apt_picture(folder, [*needed, *rdma])
        options = nvidia["try"] if nvidia else ()
        if wrong:
            checks.add("packages", "Packages", "stop",
                       f"The package system of this server reports: {wrong}",
                       "Run this on the server to see more: sudo apt-get update")
        else:
            used = _check_packages(
                checks, "packages", "Building tools", needed, [], options,
                broken,
                "All packages for the build are already here.")["sources"]
            if nvidia_cards and not here:
                used |= _check_packages(
                    checks, "rdma", "RDMA files for the NVIDIA cards", rdma,
                    [], options, broken,
                    "Here. DPDK will be able to use the NVIDIA cards.",
                    " This install sets up RDMA first, that takes 1 to 3 "
                    "minutes more.")["sources"]
            _check_sources(checks, broken, used, nvidia)
    elif needed or rdma:
        checks.add("packages", "Packages", "stop",
                   f"Missing, and no package server answers: "
                   f"{_sentence([*needed, *rdma])}.")
    if not here:
        _check_disk(checks, 2048, ("/", "/usr/local", DPDK_SOURCE))
    _check_memory(checks)
    _check_dpdk_cards(checks, ethernet, no_dpdk_drivers)
    _check_busy(checks)


def _check_memory(checks):
    info = dict(re.findall(r"^(\w+):\s+(\d+)", _read("/proc/meminfo"), re.M))
    if "MemAvailable" not in info:
        return
    free = int(info["MemAvailable"]) // 1024
    if int(info.get("HugePages_Total", 0)):
        checks.add("memory", "Memory", "ok",
                   f"Memory for DPDK is already set aside. {_gb(free)} free.")
    elif free < 4096:
        checks.add("memory", "Memory", "warn",
                   f"Only {_gb(free)} free. The build is slow, and DPDK gets "
                   f"less than the 2 GB that suit most tests.")
    else:
        checks.add("memory", "Memory", "ok",
                   f"{_gb(free)} free. The install sets 2 GB of it aside for "
                   f"DPDK." if free >= 8192 else
                   f"{_gb(free)} free. The install sets a quarter of it aside "
                   f"for DPDK.")


def _check_dpdk_cards(checks, cards, no_dpdk_drivers):
    ready = [c for c in cards if c["driver"] in STAYS_WITH_LINUX
             or c["vendor"] == NVIDIA]
    others = [c for c in cards if c not in ready
              and c["driver"] not in no_dpdk_drivers]
    iommu = bool(glob.glob(_path("/sys/kernel/iommu_groups/*")))
    if ready:
        text = f"{_count(len(ready), 'card')} can use DPDK right after the install."
    elif others:
        text = ""
    else:
        checks.add("cards", "Network cards", "warn",
                   "No network card of this server is known to work with DPDK.")
        return
    if not others:
        checks.add("cards", "Network cards", "ok", text)
        return
    lost = _missing_modules(("vfio-pci",))
    if lost:
        checks.add("cards", "Network cards", "note" if ready else "warn",
                   f"{text} {_count(len(others), 'other card')} would need the "
                   f"driver vfio-pci, which this kernel does not have.".strip())
    elif iommu:
        checks.add("cards", "Network cards", "ok",
                   (text + f" {_count(len(others), 'other card')} after you "
                    f"bind them to DPDK (IOMMU is on).").strip())
    else:
        checks.add("cards", "Network cards", "note",
                   (text + f" {_count(len(others), 'other card')} also "
                    f"{'needs' if len(others) == 1 else 'need'} IOMMU, which "
                    f"is off.").strip(),
                   "Turn IOMMU on after the install and reboot the server, if "
                   "you want to use them with DPDK.")


def _check_simple_packages(checks, folder, sites, good, name, packages, ready):
    """The row about a few packages, when a package server answers."""
    if packages and not good and "local" not in sites:
        checks.add("packages", name, "stop",
                   f"Missing, and no package server answers: "
                   f"{_sentence(packages)}.")
        return
    broken, _, wrong = _apt_picture(folder, packages)
    if wrong:
        checks.add("packages", name, "stop",
                   f"The package system of this server reports: {wrong}",
                   "Run this on the server to see more: sudo apt-get update")
        return
    result = _check_packages(checks, "packages", name, packages, [], (),
                             broken, ready)
    _check_sources(checks, broken, result["sources"], None)


def docker_packages():
    """(packages of Docker for this server, the version of a containerd that
    has to stay). containerd.io is from Docker's own package source and can't
    be there together with docker.io of the distribution. Servers of a
    Kubernetes cluster often have it, without Docker."""
    theirs = installed(["containerd.io"]).get("containerd.io", "")
    return (["docker-ce", "docker-ce-cli"] if theirs else ["docker.io"]), theirs


def check_docker(checks, folder):
    names, theirs = docker_packages()
    needed = [] if shutil.which("docker") else names
    _check_system(checks)
    sites = _package_sites()
    good = sites_that_answer({s for s in sites if s != "local"})
    _check_internet(checks, sites, good, (), (), bool(needed))
    if good or "local" in sites or not needed:
        _check_simple_packages(checks, folder, sites, good, "Docker", needed,
                               "Docker is already here.")
        row = next(r for r in checks.rows if r["id"] == "packages")
        if needed and theirs and row["state"] == "ok":
            row["text"] += (f" They come from Docker's own package source, "
                            f"like containerd.io {theirs}, which stays as it "
                            f"is.")
        elif needed and theirs and "no package source" in row["text"]:
            row["fix"] = ("This server has containerd.io from Docker's own "
                          "package source, but not the source itself. How to "
                          "add it: docs.docker.com/engine/install")
        elif needed and theirs and "containerd.io" in row["text"]:
            row["fix"] = (f"Docker needs a newer containerd.io than {theirs}. "
                          f"An upgrade restarts it, so netgen leaves that to "
                          f"you: sudo apt-get install containerd.io")
    if shutil.which("kubelet"):
        checks.add("kubernetes", "Kubernetes", "warn",
                   "This server is part of a Kubernetes cluster. Docker adds "
                   "its own firewall rules, which can cut off some pods.",
                   "Ask who runs the cluster first.")
    _check_disk(checks, 2048, ("/usr", "/var/lib"))
    _check_busy(checks)


def _has_nvidia_gpu():
    for folder in glob.glob(_path("/sys/bus/pci/devices/*")):
        try:
            with open(os.path.join(folder, "vendor")) as v, \
                    open(os.path.join(folder, "class")) as c:
                if v.read().strip() == "0x10de" and \
                        c.read().startswith("0x03"):
                    return True
        except OSError:
            continue
    return False


def check_ollama(checks, folder):
    here = bool(shutil.which("ollama"))
    _check_system(checks)
    if os.uname().machine not in ("x86_64", "aarch64"):
        checks.add("processor", "Processor", "stop",
                   f"There is no Ollama for {os.uname().machine}.")
    needed = [] if here else missing_of(OLLAMA_TOOLS)
    sites = _package_sites() if needed else set()
    proxy = {site_of(_apt_proxy_cached())} - {""}
    from_here = proxy or set(OLLAMA_SITES[2:] if here else OLLAMA_SITES)
    good = sites_that_answer({s for s in sites if s != "local"} | from_here)
    silent = sorted(s.split(":")[0] for s in from_here - good)
    if silent:
        sites_word = "this site" if len(silent) == 1 else "these sites"
        checks.add("internet", "Internet", "stop",
                   f"No answer from {_sentence(silent)}. Ollama and its "
                   f"language model come from there."
                   if not proxy else
                   f"The proxy of this server ({silent[0]}) does not answer.",
                   # Others answer, so it is not the whole internet.
                   f"Allow {sites_word} in the firewall of your network, then "
                   f"check again." if from_here & good else
                   f"Give the server internet access, allow {sites_word} in the "
                   f"firewall of your network, or set your proxy in "
                   f"/etc/apt/apt.conf.d, then check again."
                   if not proxy else
                   "Correct it in /etc/apt/apt.conf.d, then check again.")
    else:
        checks.add("internet", "Internet", "ok", "Reachable. The sites that "
                   "have Ollama and its language model answer." if not proxy
                   else "Through the proxy of this server.")
    if needed:
        _check_simple_packages(checks, folder, sites, good & sites,
                               "Tools for the download", needed, "")
    # The download, what is in it, and the language model.
    _check_disk(checks, 3072 if here else 8192,
                ("/usr/share",) if here else
                ("/usr/local", "/usr/share", "/var/tmp"))
    info = dict(re.findall(r"^(\w+):\s+(\d+)", _read("/proc/meminfo"), re.M))
    free = int(info.get("MemAvailable", 0)) // 1024
    if free:
        checks.add("memory", "Memory", "ok" if free >= 4096 else "warn",
                   f"{_gb(free)} free." + ("" if free >= 4096 else
                                           " The language model needs about 4 GB "
                                           "while it answers."))
    if _has_nvidia_gpu():
        checks.add("gpu", "GPU", "ok", "An NVIDIA GPU is here. Ollama uses it "
                   "when its driver is installed.")
    else:
        checks.add("gpu", "GPU", "note", "No NVIDIA GPU. The processor does the "
                   "work: an answer can take a minute.")
    if needed:
        _check_busy(checks)


def _port_user(port):
    """The program that listens on a TCP port, "" when nobody does, and
    "another program" when it can't be told."""
    _, out = run(["ss", "-Hltnp", f"sport = :{port}"], 10)
    if not out.strip().startswith("LISTEN"):
        return ""
    found = re.search(r'users:\(\("([^"]+)"', out)
    # A socket of systemd: its service starts with the first caller.
    return "another program" if not found else \
        "a service of systemd" if found[1] == "systemd" else found[1]


def telemetry_files_here():
    """Did the client bring both programs?"""
    return all(glob.glob(_path(f"{TELEMETRY_BROUGHT}/{name}-*.tar.gz"))
               for name in ("telegraf", "prometheus"))


def check_telemetry(checks, folder):
    _check_system(checks)
    if os.uname().machine not in ("x86_64", "aarch64"):
        checks.add("processor", "Processor", "stop",
                   f"There is no telemetry for {os.uname().machine}.")
    needed = [] if telemetry_files_here() else missing_of(["curl"])
    if telemetry_files_here():
        checks.add("internet", "Internet", "ok",
                   "Not needed. The client has brought both programs.")
    else:
        proxy = {site_of(_apt_proxy_cached())} - {""}
        wanted = proxy or set(TELEMETRY_SITES)
        silent = sorted(s.split(":")[0] for s in wanted - sites_that_answer(wanted))
        if silent:
            checks.add("internet", "Internet", "stop",
                       f"No answer from {_sentence(silent)}. Telegraf and "
                       f"Prometheus come from there." if not proxy else
                       f"The proxy of this server ({silent[0]}) does not answer.",
                       "Install telemetry from the netgen client instead, in "
                       "its Telemetry tab: it downloads both programs and "
                       "copies them to this server.", can_bring=True)
        else:
            checks.add("internet", "Internet", "ok",
                       "Telegraf and Prometheus can be downloaded (210 MB)."
                       if not proxy else "Through the proxy of this server.")
    if needed:
        sites = _package_sites()
        _check_simple_packages(
            checks, folder, sites,
            sites_that_answer({s for s in sites if s != "local"}),
            "Tools for the download", needed, "")
    _check_disk(checks, 3072, ("/opt", "/var/lib", "/var/tmp"))
    free = free_mb("/var/lib")
    if free is not None and 3072 <= free < 12 * 1024:
        checks.add("storage", "Stored data", "note",
                   f"At most {_gb(max(free - 2048, 512))} of data can be kept, "
                   f"because 2 GB of the disk stay free. The oldest goes first.")
    if run(["systemctl", "is-active", "netgen-prometheus.service"], 10)[0] == 0:
        checks.add("port", "Port for queries", "ok", "Telemetry runs here "
                   "already. It is installed again, the data stays.")
    else:
        user = _port_user(TELEMETRY_PORT)
        checks.add("port", "Port for queries", "note" if user else "ok",
                   f"Port {TELEMETRY_PORT} is used by {user}. netgen takes the "
                   f"next free one." if user else
                   f"Port {TELEMETRY_PORT} is free.")
    info = dict(re.findall(r"^(\w+):\s+(\d+)", _read("/proc/meminfo"), re.M))
    free = int(info.get("MemAvailable", 0)) // 1024
    if free:
        checks.add("memory", "Memory", "ok" if free >= 1024 else "warn",
                   f"{_gb(free)} free." + ("" if free >= 1024 else
                                           " Telemetry needs about 1 GB."))
    if needed:
        _check_busy(checks)


def check(kind, rebuild=False, no_dpdk_drivers=()):
    """The answer for the console: {kind, can_start, summary, checks, ...}."""
    started = time.time()
    del _PROXY[:]
    checks = Checks()
    folder = tempfile.mkdtemp(prefix="netgen_check_")
    try:
        if kind == "rdma":
            check_rdma(checks, folder, rebuild)
        elif kind == "docker":
            check_docker(checks, folder)
        elif kind == "ollama":
            check_ollama(checks, folder)
        elif kind == "telemetry":
            check_telemetry(checks, folder)
        else:
            check_dpdk(checks, folder, rebuild, no_dpdk_drivers)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return {
        "kind": kind, **verdict(checks.rows),
        "checked_at": started, "took_sec": round(time.time() - started, 1)}


def verdict(rows):
    stops = [c for c in rows if c["state"] == "stop"]
    return {
        "can_start": not stops,
        "summary": "Everything needed is there. The install can start."
        if not stops else
        f"The install can't work yet: {_count(len(stops), 'thing')} to fix "
        f"first.",
        "checks": rows}


# ─── for the installers ──────────────────────────────────────────────────────

def tell_sources(folder):
    nvidia = matching_nvidia(folder)
    if not nvidia:
        return
    print(f"SAY NVIDIA's package folder \"{nvidia['from']}\" has another "
          f"version than this server. Using NVIDIA's folder for "
          f"{nvidia['to']} during this install.")
    print("OPTIONS " + " ".join(nvidia["sources"]))


def tell_packages(folder, again=False):
    """After apt-get update: INSTALL lists what is missing and can be had,
    LEAVE says why something can't. AGAIN and KEEP say the same of what is
    here."""
    options = []
    parts = glob.glob(os.path.join(folder, "nvidia*", "parts"))
    for path in parts[-1:]:
        options = ["-o", f"Dir::Etc::sourceparts={path}", "-o",
                   f"Dir::Etc::sourcelist={os.path.dirname(path)}/sources.list"]
    wanted = missing_of([*RDMA_NEEDED, *RDMA_FOR_DPDK, *RDMA_EXTRAS])
    broken = broken_sources(_update(os.path.join(folder, "check"), options,
                                    True)[1]) if wanted or again else {}
    result = look_at(wanted, options, broken)
    print("INSTALL " + " ".join(n for n in wanted if n in result["ok"]))
    for name, why in result["not"].items():
        print(f"LEAVE {name} {why}")
    if again:
        good, lost = look_again([*RDMA_NEEDED, *RDMA_FOR_DPDK, *RDMA_EXTRAS],
                                options, broken)
        print("AGAIN " + " ".join(f"{n}={v}" for n, v in good.items()))
        for name, why in lost.items():
            print(f"KEEP {name} {why}")


def main(args):
    if len(args) == 2 and args[0] == "sources":
        return tell_sources(args[1])
    if len(args) in (2, 3) and args[0] == "packages":
        return tell_packages(args[1], "--again" in args)
    if args == ["proxy"]:
        return print(_apt_proxy())
    if args == ["docker-packages"]:
        names, theirs = docker_packages()
        return print(*names, *([f"containerd.io={theirs}"] if theirs else []))
    if not args or args[0] not in ("dpdk", "rdma", "docker", "ollama",
                                   "telemetry"):
        print(__doc__)
        return 2
    answer = check(args[0], "--rebuild" in args)
    if "--json" in args:
        print(json.dumps(answer))
    else:
        for row in answer["checks"]:
            mark = {"ok": "[✓]", "note": "[i]", "warn": "[!]",
                    "stop": "[✗]"}[row["state"]]
            print(f"{mark} {row['name']}: {row['text']}")
            if row["fix"]:
                print(f"      {row['fix']}")
        print(answer["summary"])
    return 0 if answer["can_start"] else 1


if __name__ == "__main__":
    # Stopped from outside: still remove the folder of the check.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    sys.exit(main(sys.argv[1:]) or 0)
