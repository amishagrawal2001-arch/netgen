"""The client brings a PCAP file to the server: to one of today, and to an
older one."""
import hashlib
import os
import threading

import pytest

pytest.importorskip("PyQt5")
from flask import Flask, jsonify, request       # noqa: E402
from werkzeug.serving import make_server        # noqa: E402

from traffic_client import pcap_upload      # noqa: E402
from utils import pcap_files        # noqa: E402

FILE = b"\xd4\xc3\xb2\xa1" + os.urandom(3_000_000)


def served(app):
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def file(tmp_path):
    path = tmp_path / "my file.pcap"
    path.write_bytes(FILE)
    return str(path)


@pytest.fixture
def today(tmp_path, monkeypatch):
    import run_tgen_server as server
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(server.device_db, "db_path", str(tmp_path / "data" / "database.db"))
    monkeypatch.setattr(pcap_files, "KEEP_FREE", 1)
    one = served(server.app)
    yield f"http://127.0.0.1:{one.server_port}"
    one.shutdown()


@pytest.fixture
def older():
    """Up to 0.5.434"""
    app, got = Flask("older"), []

    @app.post("/api/pcap/upload")
    def upload():
        got.append((request.files["file"].filename, request.files["file"].read()))
        return jsonify(filepath="uploads/pcaps/" + got[0][0])
    one = served(app)
    yield f"http://127.0.0.1:{one.server_port}", got
    one.shutdown()


def test_a_file_is_sent_once(file, today, monkeypatch):
    told, posts, real = [], [], pcap_upload.requests.post
    monkeypatch.setattr(pcap_upload.requests, "post", lambda url, **more: posts.append(url) or real(url, **more))
    there = pcap_upload.bring(today, file, told.append)
    assert open(there, "rb").read() == FILE and os.path.basename(there) == "my_file.pcap"
    assert told[-1] == len(FILE) and len(told) > 10, "it is sent piece by piece"
    assert pcap_upload.bring(today + "/", file) == there and len(posts) == 1

    with open(file, "r+b") as changed:
        changed.write(b"\xa1\xb2")
    assert pcap_upload.bring(today, file) != there and len(posts) == 2, "it is another one now"


def test_an_older_server(file, older, monkeypatch):
    url, got = older
    assert pcap_upload.bring(url, file) == "uploads/pcaps/my file.pcap"
    assert got == [("my file.pcap", FILE)]
    with pytest.raises(OSError, match="an older netgen, which can't send it at another speed. Upgrade it"):
        pcap_upload.bring(url, file, needs="send it at another speed")
    monkeypatch.setattr(pcap_upload, "OLD_LIMIT", 1024 ** 2)
    with pytest.raises(OSError, match="files of up to 1 MB. Upgrade it"):
        pcap_upload.bring(url, file)


def test_the_reason_is_told(file, today, tmp_path, monkeypatch):
    def why(url, path):
        worker = pcap_upload.PcapUpload(url, path)
        worker.run()
        assert worker.path == ""
        return worker.why
    monkeypatch.setattr(pcap_files, "KEEP_FREE", 10 ** 18)
    assert "GB free" in why(today, file)
    monkeypatch.setattr(pcap_files, "LARGEST", 1000)
    assert why(today, file) == "it has more than 2 GB"
    assert why(today, str(tmp_path / "none.pcap")) == "No such file or directory"
    assert why("http://127.0.0.1:1", file)


def test_a_name_that_is_not_ascii(tmp_path, today):
    path = tmp_path / "測試"
    path.write_bytes(FILE[:100])
    there = pcap_upload.bring(today, str(path))
    assert os.path.basename(there) == "file.pcap"
    assert hashlib.sha256(open(there, "rb").read()).hexdigest() == hashlib.sha256(FILE[:100]).hexdigest()
