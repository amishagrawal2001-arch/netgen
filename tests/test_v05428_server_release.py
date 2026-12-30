"""v0.5.428 — utils/server_release.py: the newest server package on GitHub.

The package ends up unpacked and run as root on a server, so everything
GitHub's answer contributes to a shell command (name, address, checksum,
size) must be refused unless it looks exactly right. The shell scripts
are executed here with a fake curl/wget, not compared as text.
"""
from __future__ import annotations

import copy
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
import requests

from utils import server_release as sr

REPO_URL = "https://github.com/amishagrawal2001-arch/netgen/releases/download"
PAYLOAD = b"netgen server package\n" * 20000
SHA = hashlib.sha256(PAYLOAD).hexdigest()
NAME = "netgen-server-0.5.428-linux-x86_64.tar.gz"


def _asset(name, tag, size, digest):
    """One asset with the fields GitHub really sends."""
    return {
        "url": "https://api.github.com/repos/amishagrawal2001-arch/netgen/releases/assets/875849851",
        "id": 875849851, "name": name, "label": "",
        "content_type": "application/octet-stream", "state": "uploaded",
        "size": size, "digest": digest, "download_count": 1,
        "browser_download_url": f"{REPO_URL}/{tag}/{name}",
    }


def _release(tag, *assets):
    return {
        "url": "https://api.github.com/repos/amishagrawal2001-arch/netgen/releases/480691307",
        "tag_name": tag, "name": tag, "draft": False, "prerelease": False,
        "published_at": "2026-12-13T18:31:19Z", "assets": list(assets),
        "body": "notes",
    }


# The real answer for v0.5.427: client files and the wheel, no server package.
V427 = _release(
    "v0.5.427",
    _asset("Netgen-Client-0.5.427-linux-x86_64.AppImage", "v0.5.427", 111219904,
           "sha256:98c53fd9ff81aa39da5fe30eed2953c32744c28903273a4b2640d5c11be3d374"),
    _asset("Netgen-Client-0.5.427-windows.exe", "v0.5.427", 80244406,
           "sha256:4128361caae5e2a35610e35372957d24cb3ff933d67989f2396e11a7971fe700"),
    _asset("Netgen-TrafficGenerator-0.5.427.dmg", "v0.5.427", 70622659,
           "sha256:c06aeb9222e7e09cf52192c8e209ebedfbeb16002367c82548050affbfa3265b"),
    _asset("ostg_trafficgen-0.5.427-py3-none-any.whl", "v0.5.427", 4100998,
           "sha256:9322b7b2c3eb854a37c16dceacd5e1c563dd59dbeffddc1a129f16e76673503f"),
)


def _v428(**changes):
    pkg = _asset(NAME, "v0.5.428", 205520896, "sha256:" + SHA)
    pkg.update(changes)
    return _release("v0.5.428", _asset(
        "Netgen-Client-0.5.428-windows.exe", "v0.5.428", 80244406, "sha256:" + "a" * 64), pkg)


# ─────────────────────────────────────────────── reading GitHub's answer


def test_release_with_a_server_package():
    rel = sr.parse_release(_v428())
    assert rel == sr.ServerRelease(
        version="0.5.428", name=NAME, size=205520896, sha256=SHA,
        url=f"{REPO_URL}/v0.5.428/{NAME}")
    assert rel.label == "v0.5.428, 196 MB"


def test_release_without_a_server_package_names_the_version():
    with pytest.raises(sr.NoServerPackage) as e:
        sr.parse_release(V427)
    assert e.value.version == "0.5.427"
    assert str(e.value) == "v0.5.427 has no server package yet. Choose a file instead."


def test_the_wheel_of_a_release(monkeypatch, tmp_path):
    monkeypatch.setattr(sr, "ask_github", lambda *_a: V427)
    newest = sr.NewestWheel()
    rel = newest.look_up()
    assert (rel.version, rel.name) == ("0.5.427", "ostg_trafficgen-0.5.427-py3-none-any.whl")
    got = []
    monkeypatch.setattr(sr, "download", lambda r, path, *_a: got.append((r, path)))
    path = newest.download()
    assert path.endswith("/" + rel.name) and newest.download() == path and got == [(rel, path)]
    # A release without one, as while it is being published
    monkeypatch.setattr(sr, "ask_github", lambda *_a: _v428())
    with pytest.raises(sr.NoWheel) as e:
        sr.fetch_latest_wheel()
    assert str(e.value) == "v0.5.428 has no wheel to upgrade a server with. Choose a file instead."


def test_package_still_uploading_counts_as_missing():
    with pytest.raises(sr.NoServerPackage):
        sr.parse_release(_v428(state="starter"))


def test_side_files_and_other_machines_do_not_confuse_it():
    data = _v428()
    data["assets"] += [
        _asset(NAME + ".sha256", "v0.5.428", 100, "sha256:" + "b" * 64),
        _asset("netgen-server-0.5.428-linux-aarch64.tar.gz", "v0.5.428", 100,
               "sha256:" + "c" * 64),
    ]
    assert sr.parse_release(data).name == NAME


BAD_NAMES = [
    "netgen-server-0.5.428;reboot;-linux-x86_64.tar.gz",
    "netgen-server-$(id)-linux-x86_64.tar.gz",
    "netgen-server-`id`-linux-x86_64.tar.gz",
    "netgen-server-0.5.428 -linux-x86_64.tar.gz",
    "netgen-server-0.5.428\n-linux-x86_64.tar.gz",
    "netgen-server-0.5.428'-linux-x86_64.tar.gz",
    "netgen-server-../../etc/passwd-linux-x86_64.tar.gz",
    "netgen-server-0.5.428/../x-linux-x86_64.tar.gz",
    "netgen-server--rf-linux-x86_64.tar.gz",
    "netgen-server-5-linux-x86_64.tar.gz",
    "netgen-server-0.5.٤٢٨-linux-x86_64.tar.gz",   # non-ASCII digits
    NAME + "\n",
    "x" + NAME,
    NAME + ".exe",
]


@pytest.mark.parametrize("name", BAD_NAMES)
def test_bad_name_is_refused(name):
    # The address goes along with the name, so only the name is wrong.
    data = _v428(name=name, browser_download_url=f"{REPO_URL}/v0.5.428/{name}")
    with pytest.raises((sr.BadReleaseData, sr.NoServerPackage)):
        sr.parse_release(data)


@pytest.mark.parametrize("url", [
    f"http://github.com/amishagrawal2001-arch/netgen/releases/download/v0.5.428/{NAME}",
    f"https://evil.example/amishagrawal2001-arch/netgen/releases/download/v0.5.428/{NAME}",
    f"https://github.com.evil.example/amishagrawal2001-arch/netgen/releases/download/v0.5.428/{NAME}",
    f"https://github.com@evil.example/amishagrawal2001-arch/netgen/releases/download/v0.5.428/{NAME}",
    f"https://github.com/someone-else/netgen/releases/download/v0.5.428/{NAME}",
    f"{REPO_URL}/v0.5.427/{NAME}",
    f"{REPO_URL}/v0.5.428/../v0.5.1/{NAME}",
    f"{REPO_URL}/v0.5.428/{NAME}?x=$(id)",
    f"{REPO_URL}/v0.5.428/{NAME}\n",
    f"{REPO_URL}/v0.5.428/{NAME}' ; id ; '",
    "", None, 7,
])
def test_bad_address_is_refused(url):
    with pytest.raises(sr.BadReleaseData):
        sr.parse_release(_v428(browser_download_url=url))


@pytest.mark.parametrize("digest", [
    None, "", SHA, "sha256:", "sha256:" + SHA[:-1], "sha256:" + SHA + "0",
    "sha256:" + SHA.upper(), "sha256:" + SHA + "\n", "md5:" + SHA, "sha512:" + SHA,
    "sha256:" + "g" * 64, "sha256:$(id)" + SHA[5:], 5,
])
def test_missing_or_bad_checksum_is_refused(digest):
    with pytest.raises(sr.BadReleaseData):
        sr.parse_release(_v428(digest=digest))
    data = _v428()
    del data["assets"][1]["digest"]
    with pytest.raises(sr.BadReleaseData):
        sr.parse_release(data)


@pytest.mark.parametrize("size", [None, 0, -1, True, 1.5, "205520896", "1; id", 10 ** 13])
def test_bad_size_is_refused(size):
    with pytest.raises(sr.BadReleaseData):
        sr.parse_release(_v428(size=size))


@pytest.mark.parametrize("tag", [None, "", 5, "latest", "v0.5.428;id", "v0.5.428\n", "vv0.5.428",
                                 "../v0.5.428", "<b>v1.2</b>"])
def test_bad_tag_is_refused(tag):
    data = _v428()
    data["tag_name"] = tag
    with pytest.raises(sr.BadReleaseData):
        sr.parse_release(data)


def test_package_of_another_version_is_refused():
    other = NAME.replace("428", "100")
    with pytest.raises(sr.BadReleaseData):
        sr.parse_release(_v428(
            name=other, browser_download_url=f"{REPO_URL}/v0.5.428/{other}"))


@pytest.mark.parametrize("data", [None, [], "x", {}, {"tag_name": "v1.2"},
                                  {"tag_name": "v1.2", "assets": {}},
                                  {"tag_name": "v1.2", "assets": [None]}])
def test_malformed_answer_is_refused(data):
    with pytest.raises(sr.BadReleaseData):
        sr.parse_release(data)


# ───────────────────────────────────────────────────── the web requests


class Answer:
    def __init__(self, status=200, data=None, headers=None, chunks=()):
        self.status_code = status
        self._data = data
        self.headers = headers or {}
        self._chunks = chunks
        self.closed = False

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return copy.deepcopy(self._data)

    def iter_content(self, _size):
        for c in self._chunks:
            if isinstance(c, Exception):
                raise c
            yield c

    def close(self):
        self.closed = True


@pytest.fixture
def web(monkeypatch):
    """requests.get answered from a dict; every call is recorded."""
    answers, calls = {}, []

    def get(url, **kw):
        calls.append((url, kw))
        a = answers[url]
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(requests, "get", get)
    return answers, calls


def test_lookup_asks_github_without_any_login(web):
    answers, calls = web
    answers[sr.LATEST_URL] = Answer(data=_v428())
    assert sr.fetch_latest().version == "0.5.428"
    (url, kw), = calls
    assert url == "https://api.github.com/repos/amishagrawal2001-arch/netgen/releases/latest"
    assert kw["timeout"]
    assert not any(k.lower() == "authorization" for k in kw["headers"])
    # requests would add a login from ~/.netrc unless auth= is given.
    prepared = requests.Request("GET", url, headers=kw["headers"], auth=kw["auth"]).prepare()
    assert "Authorization" not in prepared.headers


@pytest.mark.parametrize("answer,error,words", [
    (requests.exceptions.ConnectionError("no route"), sr.GitHubUnreachable, "Can't reach GitHub"),
    (requests.exceptions.ConnectTimeout("slow"), sr.GitHubUnreachable, "Can't reach GitHub"),
    (requests.exceptions.ReadTimeout("slow"), sr.GitHubUnreachable, "Can't reach GitHub"),
    (requests.exceptions.SSLError("bad cert"), sr.GitHubUnreachable, "Can't reach GitHub"),
    (Answer(403), sr.GitHubRateLimited, "Try again in an hour"),
    (Answer(429), sr.GitHubRateLimited, "Try again in an hour"),
    (Answer(404), sr.BadReleaseData, "can't be used"),
    (Answer(502), sr.BadReleaseData, "can't be used"),
    (Answer(302, headers={"Location": "http://evil.example"}), sr.BadReleaseData, "can't be used"),
    (Answer(200, data=ValueError("<html>")), sr.BadReleaseData, "can't be used"),
    (Answer(200, data=V427), sr.NoServerPackage, "no server package yet"),
])
def test_lookup_problems_have_plain_messages(web, answer, error, words):
    web[0][sr.LATEST_URL] = answer
    with pytest.raises(error) as e:
        sr.fetch_latest()
    text = str(e.value)
    assert words in text and "hoose a file instead" in text
    for jargon in ("HTTP", "Traceback", "JSON", "urllib", "evil"):
        assert jargon not in text


STORE = "https://release-assets.githubusercontent.com/x?sig=1"


def _small():
    return sr.parse_release(_v428(size=len(PAYLOAD)))


def _chunks(data=PAYLOAD, n=100_000):
    return [data[i:i + n] for i in range(0, len(data), n)]


def test_download_follows_the_redirect_and_checks_the_file(web, tmp_path):
    rel = _small()
    web[0][rel.url] = Answer(302, headers={"Location": STORE})
    web[0][STORE] = Answer(chunks=_chunks())
    seen = []
    dest = tmp_path / "pkg"
    sr.download(rel, str(dest), progress=lambda done, total: seen.append((done, total)))
    assert dest.read_bytes() == PAYLOAD
    assert seen[-1] == (len(PAYLOAD), len(PAYLOAD)) and len(seen) == len(_chunks())
    assert [c[0] for c in web[1]] == [rel.url, STORE]
    assert all("Authorization" not in c[1]["headers"] for c in web[1])


@pytest.mark.parametrize("store", [
    Answer(chunks=_chunks(PAYLOAD[:-1] + b"X")),                # changed
    Answer(chunks=_chunks(PAYLOAD[:-5])),                       # cut short
    Answer(chunks=_chunks(PAYLOAD + b"more")),                  # too long
    Answer(chunks=[PAYLOAD[:9], requests.exceptions.ChunkedEncodingError("cut")]),
    Answer(404), Answer(403),
    requests.exceptions.ConnectionError("blocked"),
])
def test_failed_download_leaves_no_file(web, tmp_path, store):
    rel = _small()
    web[0][rel.url] = Answer(302, headers={"Location": STORE})
    web[0][STORE] = store
    with pytest.raises(sr.ServerReleaseError):
        sr.download(rel, str(tmp_path / "pkg"))
    assert list(tmp_path.iterdir()) == []


def test_download_never_leaves_https(web, tmp_path):
    rel = _small()
    web[0][rel.url] = Answer(302, headers={"Location": "http://mirror.example/x"})
    with pytest.raises(sr.DownloadFailed):
        sr.download(rel, str(tmp_path / "pkg"))
    assert [c[0] for c in web[1]] == [rel.url]
    web[0][rel.url] = Answer(302, headers={"Location": rel.url})
    with pytest.raises(sr.DownloadFailed, match="circles"):
        sr.download(rel, str(tmp_path / "pkg"))


def test_download_stopped_while_connecting_writes_no_file(web, tmp_path, monkeypatch):
    """The caller removes the file as soon as it asked to stop, so it
    must not be created again after that."""
    rel = _small()
    web[0][rel.url] = Answer(chunks=_chunks())
    asked, opened = iter([False, True, True]), []
    monkeypatch.setattr(sr, "open", lambda *a: opened.append(a) or open(*a), raising=False)
    with pytest.raises(sr.DownloadStopped):
        sr.download(rel, str(tmp_path / "pkg"), should_stop=lambda: next(asked))
    assert len(web[1]) == 1 and opened == []


def test_download_stops_when_asked(web, tmp_path):
    rel = _small()
    store = Answer(chunks=_chunks(n=1000))
    web[0][rel.url] = Answer(302, headers={"Location": STORE})
    web[0][STORE] = store
    seen = []
    with pytest.raises(sr.DownloadStopped):
        sr.download(rel, str(tmp_path / "pkg"),
                    progress=lambda d, t: seen.append(d), should_stop=lambda: len(seen) >= 3)
    assert len(seen) == 3 and store.closed
    assert list(tmp_path.iterdir()) == []


# ───────────────────────────────────── scripts that run on the server
#
# Run for real, with a PATH that holds only what the test puts there. The
# checksum tool is a stand-in printing GNU's format, so this works the
# same on macOS and Linux.

SHELLS = [s for s in ("/bin/dash", "/bin/bash") if os.path.exists(s)] or ["/bin/sh"]
TOOLS = ["cat", "rm", "sleep", "mktemp", "wc", "tr", "sed", "tail", "df", "awk",
         "chmod", "head", "find", "id", "du"]

CURL = r"""#!/bin/sh
echo "curl $*" >>"$LOG"
while [ $# -gt 0 ]; do
  case $1 in -o) out=$2; shift ;; https://*) url=$1 ;; esac
  shift
done
case ${CURL_MODE:-good} in
  good) cat "$PAYLOAD" >"$out" ;;
  steps) head -c 1000 "$PAYLOAD" >"$out"  # the rest once the test saw this
    while [ ! -e "$LOG.go" ]; do sleep 1; done; tail -c +1001 "$PAYLOAD" >>"$out" ;;
  bad) echo "<html>login</html>" >"$out" ;;
  long) while :; do cat "$PAYLOAD" >>"$out"; sleep 1; done ;;
  hang) echo $$ >"$LOG.pid"; exec sleep 600 ;;
  partial_hang) head -c 1000 "$PAYLOAD" >"$out"; echo $$ >"$LOG.pid"; exec sleep 600 ;;
  *) echo "curl: ($CURL_MODE) nope" >&2; exit "$CURL_MODE" ;;
esac
"""

# First address: a redirect, as wget -q -S --max-redirect=0 reports it.
WGET = r"""#!/bin/sh
echo "wget $*" >>"$LOG"
while [ $# -gt 0 ]; do
  case $1 in -O) out=$2; shift ;; http*) url=$1 ;; esac
  shift
done
case $url in
  https://github.com/*)
    : >"$out"
    printf '  HTTP/1.1 302 Found\r\n  Location: %s\r\n  Content-Length: 0\r\n' "$NEXT" >&2
    exit 8 ;;
  https://release-assets*) cat "$PAYLOAD" >"$out" ;;
  *) echo "asked for $url" >&2; exit 4 ;;
esac
"""

GNU_SUM = f"""#!/bin/sh
exec {sys.executable} -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest() + "  -")'
"""


class Server:
    """A pretend server: runs the scripts with its own PATH."""

    def __init__(self, root: Path, shell: str):
        self.bin = root / "bin"
        self.bin.mkdir()
        for t in TOOLS:
            (self.bin / t).symlink_to(shutil.which(t))
        (self.bin / "sh").symlink_to(shell)
        self.put("uname", "#!/bin/sh\necho x86_64\n")
        self.put("sha256sum", GNU_SUM)
        self.log = root / "calls.log"
        self.payload = root / "payload"
        self.payload.write_bytes(PAYLOAD)
        self.env = {"PATH": str(self.bin), "LOG": str(self.log),
                    "PAYLOAD": str(self.payload), "NEXT": STORE}
        self.dir = tempfile.mkdtemp(prefix="netgen-install.", dir="/tmp")

    def put(self, name, text):
        p = self.bin / name
        p.write_text(text)
        p.chmod(0o755)

    def fast_clock(self):
        """Make the scripts' one-second ticks short. 15 of them without
        data mean "silent": leave a busy machine time to run the fake curl."""
        (self.bin / "sleep").unlink()
        self.put("sleep", f"#!/bin/sh\n[ $1 = 1 ] && set -- 0.1\nexec {shutil.which('sleep')} $1\n")

    def popen(self, script):
        return subprocess.Popen(
            [str(self.bin / "sh"), "-c", script], env=self.env, cwd=self.bin.parent,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def run(self, script):
        p = self.popen(script)
        out, err = p.communicate(timeout=60)
        assert err == "", err
        return out.split("\n")[:-1]

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture(params=SHELLS, ids=os.path.basename)
def server(request, tmp_path):
    s = Server(tmp_path, request.param)
    yield s
    shutil.rmtree(s.dir, ignore_errors=True)


def _hung_pid(server):
    """pid of the fake curl that is hanging."""
    f = Path(str(server.log) + ".pid")
    end = time.time() + 30
    while time.time() < end and not (f.exists() and f.read_text().strip()):
        time.sleep(0.02)
    return int(f.read_text())


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _gone_soon(check, seconds=5):
    end = time.time() + seconds
    while time.time() < end:
        if not check():
            return True
        time.sleep(0.05)
    return False


def test_prepare_script_makes_a_private_directory(server):
    out = server.run(sr.prepare_script(need_sudo=False))
    assert out[0] == "ng-arch x86_64"
    path = out[1].split(" ", 1)[1]
    try:
        assert sr.REMOTE_DIR_RX.fullmatch(path)
        assert os.stat(path).st_mode & 0o777 == 0o700
        word, kb, mount = out[2].split()
        assert word == "ng-free" and int(kb) > 0 and mount.startswith("/")
        word, kb, mount = out[3].split()
        assert word == "ng-opt" and int(kb) > 0 and mount.startswith("/")
        assert len(out) == 4
    finally:
        os.rmdir(path)


def test_prepare_script_removes_only_this_users_old_directories(server):
    """What an attempt with a lost connection left behind, if the client
    that knew about it is gone. A parallel attempt is younger."""
    # Its own folder: test runs side by side would clear each other's /tmp.
    tmp = tempfile.mkdtemp()
    script = sr.prepare_script(need_sudo=False).replace("find /tmp/ ", f"find {tmp}/ ")
    assert f"find {tmp}/ " in script

    def made(age_minutes):
        d = tempfile.mkdtemp(prefix="netgen-install.", dir=tmp)
        # mktemp's ten random characters; Python makes eight.
        path = f"{d}xx"
        os.rename(d, path)
        Path(path, NAME).write_text("x")
        t = time.time() - 60 * age_minutes
        os.utime(path, (t, t))
        return path

    old, young, target = made(sr.LEFTOVER_AGE + 2), made(sr.LEFTOVER_AGE - 2), made(0)
    other = tempfile.mkdtemp(prefix="netgen-install.keep-this-one.", dir=tmp)
    os.utime(other, (0, 0))
    link = young[:-2] + "yy"
    os.symlink(target, link)
    os.utime(link, (0, 0), follow_symlinks=False)
    paths = [young, target, other]
    try:
        # Another user's: the owner check says no.
        real_id = shutil.which("id")
        (server.bin / "id").unlink()
        server.put("id", "#!/bin/sh\necho 54321\n")
        paths.append(server.run(script)[1].split()[1])
        assert os.path.exists(old)
        server.put("id", f'#!/bin/sh\nexec {real_id} "$@"\n')
        paths.append(server.run(script)[1].split()[1])
        assert not os.path.exists(old)
        assert os.path.exists(f"{young}/{NAME}") and os.path.exists(f"{target}/{NAME}")
        assert os.path.exists(other) and os.path.islink(link)
        # No find on the server: no harm.
        (server.bin / "find").unlink()
        paths.append(server.run(script)[1].split()[1])
    finally:
        os.unlink(link)
        for p in paths + [old, tmp]:
            shutil.rmtree(p, ignore_errors=True)


def test_prepare_script_reports_what_is_missing(server):
    server.put("sudo", "#!/bin/sh\necho 'a password is required' >&2\nexit 1\n")
    assert server.run(sr.prepare_script(need_sudo=True)) == ["ng-arch x86_64", "ng-need sudo"]
    server.put("sudo", '#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n')
    (server.bin / "sha256sum").unlink()
    assert server.run(sr.prepare_script(need_sudo=True)) == ["ng-arch x86_64", "ng-need sum"]
    server.put("uname", "#!/bin/sh\necho aarch64\n")
    assert server.run(sr.prepare_script(need_sudo=False)) == ["ng-arch aarch64"]


def test_server_downloads_with_curl(server):
    server.put("curl", CURL)
    server.fast_clock()
    server.env["CURL_MODE"] = "steps"
    rel = _small()
    p = server.popen(sr.download_script(rel, server.dir))
    out = []
    for answer in p.stdout:
        out.append(answer.strip())
        if out[-1] == "ng-bytes 1000":
            Path(str(server.log) + ".go").touch()
    assert p.communicate(timeout=30)[1] == ""
    assert out[-1] == "ng-ok"
    counts = [int(x.split()[1]) for x in out[:-1]]
    assert 1000 in counts and counts == sorted(counts), counts
    assert os.listdir(server.dir) == [NAME]      # no leftovers beside it
    assert Path(server.dir, NAME).read_bytes() == PAYLOAD
    (call,) = server.calls()
    assert rel.url in call
    assert "--proto =https" in call and "--proto-redir =https" in call
    assert "--connect-timeout" in call and "--max-time" in call
    assert "-k" not in call.split() and "--insecure" not in call


def test_server_downloads_with_wget_when_there_is_no_curl(server):
    server.put("wget", WGET)
    server.fast_clock()
    rel = _small()
    assert server.run(sr.download_script(rel, server.dir))[-1] == "ng-ok"
    assert Path(server.dir, NAME).read_bytes() == PAYLOAD
    calls = server.calls()
    assert [c.split()[-1] for c in calls] == [rel.url, STORE]
    assert all("--max-redirect=0" in c and "--tries=1" in c for c in calls)


def test_wget_is_not_led_away_from_https(server):
    server.put("wget", WGET)
    server.fast_clock()
    server.env["NEXT"] = "http://mirror.example/x"
    assert server.run(sr.download_script(_small(), server.dir))[-1] == "ng-fail insecure"
    assert len(server.calls()) == 1
    assert os.listdir(server.dir) in ([], ["out"])


@pytest.mark.parametrize("mode,answer", [
    ("6", "ng-fail curl 6"), ("7", "ng-fail curl 7"), ("22", "ng-fail curl 22"),
    ("28", "ng-fail curl 28"), ("bad", "ng-fail checksum"), ("long", "ng-fail checksum"),
])
def test_failed_server_download_leaves_no_package(server, mode, answer):
    server.put("curl", CURL)
    server.fast_clock()
    server.env["CURL_MODE"] = mode
    assert server.run(sr.download_script(_small(), server.dir))[-1] == answer
    assert not Path(server.dir, NAME).exists()


def test_no_curl_and_no_wget(server):
    assert server.run(sr.download_script(_small(), server.dir)) == ["ng-fail notool"]


@pytest.mark.parametrize("mode", ["hang", "partial_hang"])
def test_silent_network_is_given_up_after_15_ticks(server, mode):
    """A firewall that drops everything: no error, no data. One tick is
    one second on a real server, so this is the ~15 s limit."""
    server.put("curl", CURL)
    server.fast_clock()
    server.env["CURL_MODE"] = mode
    out = server.run(sr.download_script(_small(), server.dir))
    assert out[-1] == "ng-fail silent"
    quiet = [x for x in out[:-1] if x == out[-2]]  # ticks since the last byte
    assert 15 <= len(quiet) <= 17, out
    assert sr.NO_DATA_LIMIT <= 15
    assert not Path(server.dir, NAME).exists()
    pid = _hung_pid(server)
    assert _gone_soon(lambda: _alive(pid)), "curl left running"


def test_download_that_never_ends_is_given_up(server, monkeypatch):
    monkeypatch.setattr(sr, "DOWNLOAD_LIMIT", 8)
    server.put("curl", CURL.replace("cat \"$PAYLOAD\" >>", "echo x >>"))
    server.fast_clock()
    server.env["CURL_MODE"] = "long"
    assert server.run(sr.download_script(_small(), server.dir))[-1] == "ng-fail slow"


def test_download_ends_when_the_client_goes_away(server):
    """Closing the SSH channel closes the script's output."""
    server.put("curl", CURL)
    server.fast_clock()
    server.env["CURL_MODE"] = "hang"
    p = server.popen(sr.download_script(_small(), server.dir))
    assert p.stdout.readline().startswith("ng-bytes")
    pid = _hung_pid(server)
    p.stdout.close()
    p.wait(timeout=30)
    p.stderr.close()
    assert _gone_soon(lambda: _alive(pid)), "curl left running"
    assert not os.path.exists(server.dir)


def test_cleanup_stops_a_running_download(server):
    server.put("curl", CURL)
    (server.bin / "ps").symlink_to(shutil.which("ps"))
    server.fast_clock()
    server.env["CURL_MODE"] = "hang"
    p = server.popen(sr.download_script(_small(), server.dir))
    assert p.stdout.readline().startswith("ng-bytes")
    pid = _hung_pid(server)
    assert server.run(sr.cleanup_script(server.dir)) == []
    p.communicate(timeout=30)
    assert _gone_soon(lambda: _alive(pid)), "curl left running"
    assert not os.path.exists(server.dir)
    assert server.run(sr.cleanup_script(server.dir)) == []  # fine twice


def test_cleanup_leaves_an_unrelated_process_alone(server):
    """A leftover directory can be hours old, its process number reused."""
    other = subprocess.Popen(["sleep", "60"])
    try:
        Path(server.dir, "pid").write_text(f"{other.pid}\n")
        assert server.run(sr.cleanup_script(server.dir)) == []
        assert not os.path.exists(server.dir)
        time.sleep(0.3)
        assert other.poll() is None, "stopped a process that is not the download"
    finally:
        other.kill()
        other.wait()


def test_failed_download_leaves_no_process_number(server):
    server.put("curl", CURL)
    server.fast_clock()
    server.env["CURL_MODE"] = "hang"
    assert server.run(sr.download_script(_small(), server.dir))[-1].startswith("ng-fail")
    assert not os.path.exists(os.path.join(server.dir, "pid"))


@pytest.mark.parametrize("tool", ["sha256sum", "shasum", "openssl"])
def test_verify_script_with_each_checksum_tool(server, tool):
    (server.bin / "sha256sum").unlink()
    if tool == "sha256sum":
        server.put("sha256sum", GNU_SUM)
    else:
        real = shutil.which(tool)
        if not real:
            pytest.skip(f"no {tool} here")
        server.put(tool, f'#!/bin/sh\nPATH=/usr/bin:/bin exec {real} "$@"\n')
    pkg = Path(server.dir, NAME)
    pkg.write_bytes(PAYLOAD)
    assert server.run(sr.verify_script(_small(), server.dir)) == ["ng-ok"]
    pkg.write_bytes(PAYLOAD + b"x")
    assert server.run(sr.verify_script(_small(), server.dir)) == ["ng-fail checksum"]
    assert not pkg.exists()


def test_values_reach_the_shell_quoted(server, tmp_path):
    """parse_release refuses such values; the scripts quote them anyway."""
    marker = tmp_path / "pwned"  # the scripts run in tmp_path
    evil = "'; echo x >pwned; '$(echo x >pwned)`echo x >pwned`"
    rel = sr.ServerRelease(version="1", name=evil, size=5,
                           sha256=evil, url="https://x/" + evil)
    server.put("curl", CURL)
    server.fast_clock()
    server.run(sr.download_script(rel, server.dir))
    server.popen(sr.verify_script(rel, server.dir)).communicate(timeout=20)
    server.run(sr.cleanup_script(evil))
    assert not marker.exists()


def test_reasons_read_as_plain_sentences():
    for answer in ("notool", "silent", "slow", "checksum", "insecure", "curl 7", "curl 56",
                   "wget 4", "wget 8", "", "garbage"):
        text = sr.server_download_problem(answer)
        assert text and not re.search(r"error|failed|exception", text, re.I), text
    assert "can't reach GitHub" in sr.server_download_problem("curl 28")
    assert sr.server_download_problem("notool") == "it has no curl or wget"
