"""The files for PCAP Replay on the server. Two files with the same name in two
folders were one file there, and a stream sent the frames of the other one."""
import hashlib
import io
import os
import time

import pytest

from utils import pcap_files

FILE = bytes.fromhex("d4c3b2a1") + b"x" * 60
DIGEST = hashlib.sha256(FILE).hexdigest()


@pytest.fixture(autouse=True)
def room(monkeypatch):
    monkeypatch.setattr(pcap_files, "KEEP_FREE", 1)


@pytest.fixture
def data(tmp_path):
    (tmp_path / "data").mkdir()
    return str(tmp_path / "data")


@pytest.fixture
def client(data, monkeypatch):
    import run_tgen_server as server
    monkeypatch.setattr(server.device_db, "db_path", data + "/database.db")
    return server.app.test_client()


def everything(folder):
    return sorted(os.path.relpath(os.path.join(at, file), folder) for at, _, files in os.walk(folder) for file in files)


def test_two_files_with_the_same_name_are_two(data):
    one, two = (pcap_files.keep(data, io.BytesIO(text), "same.pcap") for text in (b"one", b"two"))
    assert open(one).read() == "one" and open(two).read() == "two"
    assert os.path.basename(one) == os.path.basename(two) == "same.pcap", "it is named to the user"
    assert pcap_files.find(data, hashlib.sha256(b"one").hexdigest(), "same.pcap") == one
    assert pcap_files.find(data, hashlib.sha256(b"one").hexdigest(), "other.pcap") == ""
    assert pcap_files.find(data, DIGEST, "same.pcap") == ""


def test_the_routes(client, data):
    def find(**more):
        answer = client.get("/api/pcap/file", query_string={"name": "a.pcap", "sha256": DIGEST, **more})
        return answer.status_code, answer.get_json()
    assert find() == (200, {"filepath": ""})
    sent = client.post("/api/pcap/upload?name=a.pcap", data=FILE, content_type="application/octet-stream")
    path = sent.get_json()["filepath"]
    assert sent.status_code == 200 and open(path, "rb").read() == FILE and path.endswith("/a.pcap")
    assert find() == (200, {"filepath": path})
    form = client.post("/api/pcap/upload", data={"file": (io.BytesIO(FILE), "../../b.pcap")})
    assert form.status_code == 200 and form.get_json()["filepath"] == path[:-6] + "b.pcap", "an older client"
    assert find(sha256="../../etc")[0] == find(name="")[0] == 400
    assert find(sha256="0" * 64, size=3 * 1024 ** 3) == (507, {"error": "it has more than 2 GB"})
    for wrong in ({"data": {}}, {"data": {"file": (io.BytesIO(b""), "")}}, {"data": b"x"}):
        assert client.post("/api/pcap/upload", **wrong).status_code == 400


def test_a_file_larger_than_other_uploads_may_be(client, monkeypatch):
    """A capture can have 2 GB. The replay of one of more than 200 MB ended with
    "Could not upload PCAP"."""
    monkeypatch.setitem(client.application.config, "MAX_CONTENT_LENGTH", 1000)
    large = FILE * 100
    assert client.post("/api/pcap/upload?name=a.pcap", data=large).status_code == 200
    monkeypatch.setattr(pcap_files, "LARGEST", 5000)
    assert client.post("/api/pcap/upload?name=a.pcap", data=large).status_code == 413


def test_no_room(client, data, monkeypatch):
    monkeypatch.setattr(pcap_files, "KEEP_FREE", 10 ** 18)
    sent = client.post("/api/pcap/upload?name=a.pcap", data=FILE)
    assert sent.status_code == 507 and "GB free" in sent.get_json()["error"]
    assert everything(data) == []


def test_what_does_not_come_whole_is_not_kept(data):
    class Broken:
        def read(self, _):
            raise OSError("gone")
    with pytest.raises(OSError):
        pcap_files.keep(data, Broken(), "a.pcap")
    assert everything(data) == []


def test_files_that_nobody_uses_are_removed(data, monkeypatch):
    monkeypatch.setattr(pcap_files, "KEEP_SENT", 100)
    root = pcap_files.sent(data)
    paths = [pcap_files.keep(data, io.BytesIO(bytes([n]) * 60), f"{n}.pcap") for n in range(3)]
    assert all(map(os.path.exists, paths)), "each one was used a moment ago"
    now = time.time()
    for ago, path in zip((9000, 8000, 5000), paths):
        os.utime(os.path.dirname(path), (now - ago, now - ago))
    (tmp := os.path.join(root, ".x.part")) and open(tmp, "w").close()
    os.utime(tmp, (now - 90000, now - 90000))
    pcap_files.find(data, hashlib.sha256(bytes([0]) * 60).hexdigest(), "0.pcap")
    last = pcap_files.keep(data, io.BytesIO(b"9" * 60), "9.pcap")
    assert [os.path.exists(path) for path in (*paths, last)] == [True, False, False, True]
    assert not os.path.exists(tmp)


def test_the_files_of_older_versions_come_along(tmp_path, data):
    """They were in /captures and /uploads: the service works in "/"."""
    before = tmp_path / "root"
    for name in ("captures/eth0_capture.pcap", "captures/eth0_1766000000.pcap", "captures/mine.pcap",
                 "uploads/pcaps/web.pcap"):
        (before / name).parent.mkdir(parents=True, exist_ok=True)
        (before / name).write_text(name)
    pcap_files.take_over(data, str(before))
    assert everything(data) == ["captures/eth0_1766000000.pcap", "captures/eth0_capture.pcap", "uploads/pcaps/web.pcap"]
    assert everything(before) == ["captures/mine.pcap"], "one that netgen did not name so"
    assert not (before / "uploads").exists()
    pcap_files.take_over(data, str(before))
    pcap_files.take_over(str(before), str(before))
    assert everything(before) == ["captures/mine.pcap"]
