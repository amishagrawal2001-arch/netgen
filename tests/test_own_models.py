"""A language model of one's own. "also allow user to load custom model from the
server console". What the server does with it; the page is in
test_admin_page_ollama.py, the script in test_install_tool_script.py."""
from __future__ import annotations

import io
import os
import struct
import time

import pytest

from tests.admin_console_host import server as console  # noqa: F401
from tests.test_admin_console_guards import post
from tests.test_install_docker_ollama import installs  # noqa: F401
from tests.test_ollama_models import GB, ollama  # noqa: F401
from utils import ollama_models as om
from utils import own_models as own
from utils.own_models import Wrong

CHAT = {"tokenizer.chat_template": "{{ messages }}"}


def text(said):
    said = said.encode()
    return struct.pack("<Q", len(said)) + said


def gguf(fields=None, tensors=((64, 32),), data=None, version=3, words=("a", "b")):
    """A small file in the format of llama.cpp; all numbers are F16."""
    fields = {"general.architecture": "llama", "general.file_type": 1, **CHAT, **(fields or {})}
    fields = {k: v for k, v in fields.items() if v is not None}
    out = b"GGUF" + struct.pack("<IQQ", version, len(tensors), len(fields) + 2)
    for key, value in fields.items():
        out += text(key) + (struct.pack("<I", 8) + text(value) if isinstance(value, str)
                            else struct.pack("<II", 4, value))
    out += text("tokenizer.ggml.tokens") + struct.pack("<IIQ", 9, 8, len(words)) + b"".join(map(text, words))
    out += text("tokenizer.ggml.scores") + struct.pack("<IIQ", 9, 6, len(words)) + b"\0" * 4 * len(words)
    at = 0
    for n, shape in enumerate(tensors):
        out += text(f"blk.{n}") + struct.pack("<I", len(shape)) + struct.pack(f"<{len(shape)}Q", *shape)
        out += struct.pack("<IQ", 1, at)
        size = 2
        for d in shape:
            size *= d
        at += size
    out += b"\0" * (-len(out) % 32)
    return out + (b"\1" * at if data is None else data)


@pytest.fixture
def place(ollama, tmp_path, monkeypatch):  # noqa: F811
    """A server with an own model at `file`, and 100 GB free where Ollama has its own"""
    store = tmp_path / "models"
    store.mkdir()
    ollama.free = 100 * GB
    monkeypatch.setattr(om, "disk", lambda: {"folder": str(store), "free": ollama.free, "total": 400 * GB})
    monkeypatch.setattr(own, "_sent", {})
    monkeypatch.setattr(own, "_busy", lambda: False)
    ollama.file = tmp_path / "My Model.gguf"
    ollama.file.write_bytes(gguf())
    ollama.uploads = store / own.FOLDER
    return ollama


# ─── what is in the file ─────────────────────────────────────────────────────

def test_what_a_file_says_about_itself(place):
    said = own.look_at(str(place.file), "my-model")
    assert (said["name"], said["architecture"], said["quantization"], said["parameters"]) == (
        "my-model:latest", "llama", "F16", "0M")
    assert said["size"] == place.file.stat().st_size and said["file"] == str(place.file)
    assert said["can_start"] and not said["problems"] and not said["here"] and said["fits"] == "gpu"
    place.file.write_bytes(gguf(tensors=((50000, 24000), (100, 60)), data=b"") + b"\1")
    assert own._about(str(place.file), 3 * GB)[0]["parameters"] == "1.2B"


@pytest.mark.parametrize("content, says", [
    (b"PK\3\4" + b"x" * 60, "no GGUF file"),
    (gguf(version=1), "old or unknown version"),
    (struct.pack("<4sIQQ", b"GGUF", 0x3000000, 1, 1) + b"\0" * 40, "old or unknown version"),
    (gguf(data=b"\1" * 100), "not complete: it has 0 MB of 0 MB. Copy it again."),
    (gguf()[:200], "not complete: it ends in the middle"),
    (b"GGUF" + struct.pack("<IQQQ", 3, 1, 1, 1 << 60) + b"x" * 40, "damaged"),
    (struct.pack("<4sIQQ", b"GGUF", 3, 1 << 50, 1) + b"x" * 40, "damaged"),
    (gguf({"split.count": 3}), "one of 3 parts"),
    (gguf({"general.type": "adapter"}), "only an adapter"),
    (gguf({"general.architecture": "clip"}), "looks at pictures"),
])
def test_a_file_that_ollama_can_not_use(place, content, says):
    place.file.write_bytes(content)
    said = own.look_at(str(place.file), "x")
    assert not said["can_start"] and says in said["problems"][0]["text"], said["problems"]


def test_a_list_that_would_never_end(place):
    """A damaged file of 20 GB must not keep the server busy."""
    head = b"GGUF" + struct.pack("<IQQ", 3, 0, 1) + text("x") + struct.pack("<IIQ", 9, 8, 1 << 40)
    place.file.write_bytes(head + b"\0" * 5000)
    begun = time.monotonic()
    assert "damaged" in own.look_at(str(place.file), "x")["problems"][0]["text"] and time.monotonic() - begun < 1


def test_without_a_chat_template_it_is_told(place):
    place.file.write_bytes(gguf({"tokenizer.chat_template": None}))
    said = own.look_at(str(place.file), "x")
    assert said["can_start"] and said["problems"][0]["level"] == "warn"
    assert "no chat template" in said["problems"][0]["text"]


def test_the_same_name_the_disk_and_an_ollama_that_stands(place, monkeypatch):
    assert own.look_at(str(place.file), "qwen3:8b")["here"], "it takes the place of that one"
    place.free = 2 * GB
    said = own.look_at(str(place.file), "x")
    assert not said["can_start"] and "Ollama makes its own copy" in said["problems"][0]["text"]
    place.free = None
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:1")
    said = own.look_at(str(place.file), "x")
    assert not said["can_start"] and "Start it first" in said["problems"][0]["text"]


@pytest.mark.parametrize("name", ["", None, "a b", "../x", "hf.co/a/b", "a/b", "x;reboot", "$(id)", "-x", "é", "x" * 90])
def test_names_that_it_can_not_get(place, name):
    with pytest.raises(Wrong, match="Give the model a name"):
        own.look_at(str(place.file), name)


def test_paths_that_are_no_file(place, tmp_path):
    for path, says in (("", "Write the whole path"), ("model.gguf", "Write the whole path"),
                       ("/a\nb.gguf", "Write the whole path"), ("/nosuch/x.gguf", "There is no file /nosuch/x.gguf"),
                       (str(tmp_path), "Write one of its files too: My Model.gguf.")):
        with pytest.raises(Wrong, match=says):
            own.look_at(path, "x")
    trained = tmp_path / "trained"
    trained.mkdir()
    with pytest.raises(Wrong, match="is a folder without a GGUF file"):
        own.look_at(str(trained), "x")
    (trained / "model.safetensors").write_bytes(b"x")
    with pytest.raises(Wrong, match=r"format of Hugging Face.*convert_hf_to_gguf.py .*trained --outtype"):
        own.look_at(str(trained), "x")


# ─── a file from the console ─────────────────────────────────────────────────

def send(key, content, piece=100):
    at = 0
    while at < len(content):
        at = own.add(key, at, io.BytesIO(content[at:at + piece]), len(content[at:at + piece]))
    return at


def test_a_file_comes_in_pieces(place):
    content = gguf()
    begun = own.begin(len(content), "my-model")
    key = begun["id"]
    assert begun["at"] == 0 and begun["piece"] == own.PIECE
    assert own.add(key, 0, io.BytesIO(content[:1000]), 1000) == 1000
    # Its head is here, so it is known already whether Ollama can use it.
    said = own.look_at(own.sent(key)["path"], "my-model", own.sent(key))
    assert said["architecture"] == "llama" and said["can_start"] and said["size"] == len(content)
    with pytest.raises(Wrong, match="not here completely"):
        own.whole(key)
    # The answer to a piece got lost, so it comes again.
    assert own.add(key, 0, io.BytesIO(content[:1000]), 1000) == 1000
    # The line was cut in the middle of one.
    assert own.add(key, 1000, io.BytesIO(content[1000:1010]), 500) == 1010
    assert own.add(key, 1010, io.BytesIO(content[1010:]), len(content) - 1010) == len(content)
    path = own.whole(key)["path"]
    assert open(path, "rb").read() == content and oct(os.stat(place.uploads).st_mode)[-3:] == "700"
    own.drop(key)
    assert not os.path.exists(path)
    with pytest.raises(Wrong, match="Send it again"):
        own.add(key, 0, io.BytesIO(b"x"), 1)


def test_a_file_that_can_not_come(place, monkeypatch):
    for size in (0, None, "5", True, -1):
        with pytest.raises(Wrong, match="empty"):
            own.begin(size, "x")
    place.free = 99 * GB
    with pytest.raises(Wrong, match="needs 98.0 GB for a while"):
        own.begin(49 * GB, "x")
    key = own.begin(1000, "x")["id"]
    with pytest.raises(Wrong, match="became longer"):
        own.add(key, 0, io.BytesIO(b"x" * 1001), 1001)
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:1")
    with pytest.raises(Wrong, match="Ollama does not run"):
        own.begin(1000, "x")


def test_a_full_disk_leaves_nothing(place):
    key = own.begin(1000, "x")["id"]

    class Full(io.BytesIO):
        def read(self, *_):
            raise OSError(28, "No space left on device")
    with pytest.raises(Wrong, match="No space left on device"):
        own.add(key, 0, Full(), 1000)
    assert not os.listdir(place.uploads)


def test_files_of_consoles_that_were_closed_are_deleted(place, monkeypatch):
    old, new = own.begin(1000, "x")["id"], own.begin(1000, "x")["id"]
    path = own.sent(old)["path"]
    os.utime(path, (1, 1))
    monkeypatch.setattr(own, "_busy", lambda: True)
    own.clean()
    assert os.path.exists(path), "Ollama may be reading it"
    monkeypatch.setattr(own, "_busy", lambda: False)
    (place.uploads / "other.txt").write_text("x")
    os.utime(place.uploads / "other.txt", (1, 1))
    own.clean()
    assert sorted(os.listdir(place.uploads)) == sorted([f"{new}.gguf", "other.txt"])


# ─── names of Hugging Face ───────────────────────────────────────────────────

@pytest.mark.parametrize("said, name", [
    ("hf.co/a/b-GGUF", "hf.co/a/b-GGUF:latest"), ("huggingface.co/a/b:Q4_K_M", "hf.co/a/b:Q4_K_M"),
    ("https://huggingface.co/a/b-GGUF/", "hf.co/a/b-GGUF:latest"), ("ollama run hf.co/a/b:Q8_0", "hf.co/a/b:Q8_0"),
    ("https://huggingface.co/a/b-GGUF/blob/main/b-1.5-Q4_K_M.gguf", "hf.co/a/b-GGUF:Q4_K_M"),
    ("https://huggingface.co/a/b/resolve/main/sub/b.IQ3_XS.gguf?download=true", "hf.co/a/b:IQ3_XS"),
    ("https://ollama.com/library/qwen3:8b", "qwen3:8b"), ("ollama.com/someone/x", "someone/x:latest"),
    ("llama3.2", "llama3.2:latest")])
def test_names_and_addresses(said, name):
    assert om.name_of(said) == name


@pytest.mark.parametrize("said", ["evil.example/a/b", "https://evil.example/a/b", "hf.co/a", "hf.co/a/b/c", "a/b/c",
                                  "hf.co.evil.example/a/b", "http://127.0.0.1/x", "hf.co/a/../b", "a:b:c", "x\n"[:1] + " y"])
def test_this_server_asks_no_other_computer(said):
    with pytest.raises(Wrong):
        om.name_of(said)


class Face:
    """The answers of Hugging Face"""
    code, body, asked = 200, None, []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def get(self, url, **_):
        import requests
        Face.asked.append(url)
        r = requests.Response()
        r.status_code = Face.code if "/manifests/" in url else 200
        r._content = b'{"model_type": "1.2B"}' if "/blobs/" in url else (Face.body or (
            '{"config": {"digest": "sha256:1"}, "layers": [{"size": 807694464}]}')).encode()
        return r


@pytest.mark.parametrize("code, body, says", [
    (200, None, ""),
    (401, '{"error": "Invalid username or password."}', "no open model hf.co/a/b:Q4_K_M"),
    (400, '{"error": "Repository is not GGUF or is not compatible with llama.cpp"}', "ends in -GGUF"),
    (400, '{"error": "The specified tag is not a valid quantization scheme."}', "has no Q4_K_M"),
    (400, '{"error": "Something else."}', "Something else.")])
def test_look_up_at_hugging_face(place, monkeypatch, code, body, says):
    monkeypatch.setattr(om.requests, "Session", Face)
    monkeypatch.setattr(om, "names", lambda: [])
    monkeypatch.setattr(Face, "code", code)
    monkeypatch.setattr(Face, "body", body)
    monkeypatch.setattr(Face, "asked", [])
    if says:
        with pytest.raises(Wrong) as told:
            om.look_up("huggingface.co/a/b:Q4_K_M")
        assert says in str(told.value)
    else:
        said = om.look_up("huggingface.co/a/b:Q4_K_M")
        assert (said["name"], said["size"], said["parameters"]) == ("hf.co/a/b:Q4_K_M", 807694464, "1.2B")
    assert Face.asked[0] == "https://huggingface.co/v2/a/b/manifests/Q4_K_M"


def test_a_model_with_any_name_can_be_used_and_removed(place):
    """Somebody can have made one with the program of Ollama."""
    name = "registry.example:5000/team/x:v1"
    place.models = [{"name": name, "size": GB}]
    assert om.use(name) == name and om.delete(name) == name


# ─── over HTTP ───────────────────────────────────────────────────────────────

def given(installs):  # noqa: F811
    """[(name, file)] of the jobs that were started"""
    told = [dict(a.removeprefix("--setenv=").split("=", 1) for a in cmd if a.startswith("--setenv="))
            for cmd in installs.host.ran("install_tool.sh")]
    return [(env["NETGEN_OLLAMA_MODEL"], env.get("NETGEN_OLLAMA_FILE")) for env in told]


def test_from_the_console_to_the_job(place, installs):  # noqa: F811
    web, content = installs.srv.app.test_client(), gguf()
    r = web.post("/api/ai/ollama/upload", json={"model": "my-model", "size": len(content)})
    key = r.get_json()["id"]
    for at in (0, 1000):
        r = web.post(f"/api/ai/ollama/upload/{key}?at={at}", data=content[at:at + 1000],
                     content_type="application/octet-stream")
        assert r.status_code == 200 and r.get_json()["at"] == min(at + 1000, len(content))
    # Not all of it is here yet.
    r = post(installs, "/api/admin/install_tool/model", {"model": "my-model", "upload": key})
    assert r.status_code == 400 and "not here completely" in r.get_json()["error"] and not given(installs)
    r = web.post(f"/api/ai/ollama/upload/{key}?at=2000", data=content[2000:], content_type="application/octet-stream")
    assert r.get_json()["at"] == len(content)
    r = web.get(f"/api/ai/ollama/look_at?upload={key}&model=my-model").get_json()
    assert r["architecture"] == "llama" and r["can_start"]
    r = post(installs, "/api/admin/install_tool/model", {"model": "my-model", "upload": key, "use": True})
    assert r.status_code == 200, r.get_json()
    assert given(installs) == [("my-model", own.sent(key)["path"])]
    log = web.get("/api/admin/install_tool/model/log").get_json()
    assert log["own"] is True and log["model"] == "my-model:latest"


def test_a_file_of_the_server(place, installs):  # noqa: F811
    web = installs.srv.app.test_client()
    r = web.get("/api/ai/ollama/look_at", query_string={"file": str(place.file), "model": "x"})
    assert r.get_json()["can_start"]
    r = post(installs, "/api/admin/install_tool/model", {"model": "x", "file": str(place.file)})
    assert r.status_code == 200 and given(installs) == [("x", str(place.file))], "also with a space in it"
    installs.srv._job_states()["model"]["process"].poll = lambda: 0
    place.file.write_bytes(b"no model, but a text of some length")
    r = post(installs, "/api/admin/install_tool/model", {"model": "x", "file": str(place.file)})
    assert r.status_code == 409 and "no GGUF file" in r.get_json()["error"] and len(given(installs)) == 1
    r = post(installs, "/api/admin/install_tool/model", {"file": str(place.file)})
    assert r.status_code == 400 and "Give the model a name" in r.get_json()["error"]


def test_a_cancelled_file_is_deleted(place, installs):  # noqa: F811
    web = installs.srv.app.test_client()
    key = web.post("/api/ai/ollama/upload", json={"model": "x", "size": 1000}).get_json()["id"]
    path = own.sent(key)["path"]
    assert web.post(f"/api/ai/ollama/upload/{key}", json={"cancel": True}).status_code == 200
    assert not os.path.exists(path)
    r = web.post(f"/api/ai/ollama/upload/{key}?at=0", data=b"x", content_type="application/octet-stream")
    assert r.status_code == 400 and "Send it again" in r.get_json()["error"]


def test_only_an_admin_sends_files_or_looks_at_them():
    from server import ollama_routes as routes
    for view in (routes.ollama_look_at, routes.ollama_upload, routes.ollama_upload_piece):
        assert view.required_role == "admin"
