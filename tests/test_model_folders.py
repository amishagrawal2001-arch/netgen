"""A language model in the format of Hugging Face, as a training leaves it. "how can
user be able to reuse these existing models ?" What is in such a folder, how much
room it needs, and which ones a server has. The conversion itself is in
test_install_tool_script.py, the page in test_admin_page_ollama.py."""
from __future__ import annotations

import json
import os
import struct
from types import SimpleNamespace

import pytest

from tests.admin_console_host import server as console  # noqa: F401
from tests.test_admin_console_guards import post
from tests.test_install_docker_ollama import installs  # noqa: F401
from tests.test_ollama_models import GB, ollama  # noqa: F401
from tests.test_own_models import gguf, place  # noqa: F401
from utils import model_folders as mf
from utils import own_models as own
from utils.ollama_models import Wrong


def tensors(path, shapes=((64, 32), (64,)), cut=0, head=None):
    """A safetensors file; all numbers have 16 bits."""
    said, at = {"__metadata__": {"format": "pt"}}, 0
    for n, shape in enumerate(shapes):
        size = 2
        for side in shape:
            size *= side
        said[f"layer.{n}"] = {"dtype": "BF16", "shape": list(shape), "data_offsets": [at, at + size]}
        at += size
    said = json.dumps(said).encode() if head is None else head
    whole = struct.pack("<Q", len(said)) + said + b"\1" * at
    path.write_bytes(whole[:len(whole) - cut])


def model(path, kind="Qwen2ForCausalLM", chat=True, parts=1, **config):
    path.mkdir(parents=True, exist_ok=True)
    (path / "config.json").write_text(json.dumps({"architectures": [kind], "model_type": "qwen2", **config}))
    (path / "tokenizer.json").write_text("{}")
    (path / "tokenizer_config.json").write_text(json.dumps({"chat_template": "{{ messages }}"} if chat else {}))
    if parts == 1:
        tensors(path / "model.safetensors")
        return path
    names = [f"model-{n + 1:05}-of-{parts:05}.safetensors" for n in range(parts)]
    for name in names:
        tensors(path / name)
    (path / "model.safetensors.index.json").write_text(json.dumps(
        {"metadata": {}, "weight_map": {f"layer.{n}": name for n, name in enumerate(names)}}))
    return path


def stops(about):
    return " ".join(p["text"] for p in about["problems"] if p["level"] == "stop")


# ─── what is in a folder ─────────────────────────────────────────────────────

@pytest.mark.parametrize("parts", [1, 3])
def test_a_model_that_can_be_used(tmp_path, parts):
    it = mf.look_in(str(model(tmp_path / "m", parts=parts)))
    assert it["problems"] == [] and it["architecture"] == "qwen2"
    assert it["whole"] == sum(f.stat().st_size for f in (tmp_path / "m").glob("*.safetensors"))
    # 8 bits for each number and 2 for each 32 of them, but the short list stays as it is.
    assert it["size"] == parts * (64 * 32 * 34 // 32 + 64 * 4) + 1e7


def test_how_many_numbers(tmp_path):
    folder = model(tmp_path / "m")
    said = json.dumps({"a": {"dtype": "BF16", "shape": [70000, 100000], "data_offsets": [0, 8]}}).encode()
    (folder / "model.safetensors").write_bytes(struct.pack("<Q", len(said)) + said + b"12345678")
    it = mf.look_in(str(folder))
    assert it["parameters"] == "7.0B" and it["size"] == 7e9 * 34 / 32 + 1e7


@pytest.mark.parametrize("where", ["chat_template.jinja", "chat_template.json"])
def test_a_chat_template_of_its_own(tmp_path, where):
    folder = model(tmp_path / "m", chat=False)
    said = mf.look_in(str(folder))["problems"]
    assert [p["level"] for p in said] == ["warn"] and "probably a base model" in said[0]["text"]
    (folder / where).write_text("x")
    assert mf.look_in(str(folder))["problems"] == []


def test_models_that_can_not_be_used(tmp_path):
    def after(change, **about):
        folder = model(tmp_path / str(len(list(tmp_path.iterdir()))), **about)
        change(folder)
        return stops(mf.look_in(str(folder)))

    assert "1 of its 3 files is missing, such as model-00002-of-00003.safetensors" in after(
        lambda f: (f / "model-00002-of-00003.safetensors").unlink(), parts=3)
    assert "2 of its 3 files are missing" in after(lambda f: [
        (f / f"model-0000{n}-of-00003.safetensors").unlink() for n in (1, 2)], parts=3)
    assert "model.safetensors is not complete" in after(lambda f: tensors(f / "model.safetensors", cut=1))
    assert "is damaged or empty" in after(lambda f: (f / "model.safetensors").write_bytes(b""))
    assert "is damaged or empty" in after(lambda f: (f / "model.safetensors").write_bytes(b"\xff" * 40))
    for head in (b"[]", b"no json", b'{"a": {}}', b'{"a": {"shape": 3, "data_offsets": [0, 1]}}'):
        assert "its head makes no sense" in after(lambda f, h=head: tensors(f / "model.safetensors", head=h)), head
    assert "old format of PyTorch" in after(
        lambda f: (f / "model.safetensors").rename(f / "pytorch_model.bin"))
    assert "there is no safetensors file" in after(lambda f: (f / "model.safetensors").unlink())
    assert "has no tokenizer" in after(lambda f: (f / "tokenizer.json").unlink())
    assert "no model that answers questions (BertModel)" in after(lambda f: None, kind="BertModel")
    assert "smaller with awq already" in after(lambda f: None, quantization_config={"quant_method": "awq"})
    assert after(lambda f: None, quantization_config={"quant_method": "gptq"}) == ""


def test_an_adapter_is_not_a_whole_model(tmp_path):
    folder = tmp_path / "lora"
    folder.mkdir()
    (folder / "adapter_config.json").write_text('{"base_model_name_or_path": "/models/Base-7B/"}')
    tensors(folder / "adapter_model.safetensors")
    said = stops(mf.look_in(str(folder)))
    assert "only an adapter (LoRA)" in said and "Merge it with its model /models/Base-7B/ first" in said


def test_a_folder_without_a_model(tmp_path):
    with pytest.raises(Wrong, match="no model in the folder"):
        mf.look_in(str(tmp_path))
    (tmp_path / "x.gguf").write_bytes(b"x")
    with pytest.raises(Wrong, match="Write one of its files too: x.gguf"):
        mf.look_in(str(tmp_path))


def test_the_store_of_hugging_face(tmp_path):
    """Its files are links, and the version that is used is written in refs/main."""
    top = tmp_path / "models--Maker--Model-8B"
    for version in ("aaa", "bbb"):
        model(top / "snapshots" / version)
    blob = top / "blobs/123"
    blob.parent.mkdir()
    (top / "snapshots/aaa/model.safetensors").rename(blob)
    (top / "snapshots/aaa/model.safetensors").symlink_to(blob)
    (top / "refs").mkdir()
    (top / "refs/main").write_text("aaa\n")
    it = mf.look_in(str(top))
    assert it["folder"] == str(top / "snapshots/aaa") and it["problems"] == [] and it["whole"] == blob.stat().st_size
    blob.unlink()
    assert "not here" in stops(mf.look_in(str(top))) or "can't be read" in stops(mf.look_in(str(top)))
    (top / "refs/main").write_text("../../../etc")
    assert mf.look_in(str(top))["folder"].startswith(str(top / "snapshots"))


# ─── room for it ─────────────────────────────────────────────────────────────

@pytest.fixture
def disks(monkeypatch, tmp_path):
    """{folder: [number of its disk, bytes that are free]}, with the models in /models"""
    it = {"/": [1, 100 * GB]}

    def of(folder):
        return next(v for k, v in sorted(it.items(), key=lambda p: -len(p[0])) if folder.startswith(k))
    monkeypatch.setattr(mf.os.path, "isdir", lambda folder: True)
    monkeypatch.setattr(mf.os, "statvfs", lambda folder: SimpleNamespace(f_bavail=of(folder)[1], f_frsize=1), raising=False)
    monkeypatch.setattr(mf.os, "stat", lambda folder: SimpleNamespace(st_dev=of(folder)[0]))
    monkeypatch.setattr(mf.models, "disk", lambda: {"folder": "/models", "free": of("/models")[1], "total": 0})
    monkeypatch.setattr(mf, "has_converter", lambda: it.get("here", False))
    monkeypatch.setattr(mf, "_mounts", lambda: [("/", "ext4", True), ("/small", "ext4", True), ("/data", "xfs", True),
                                                ("/share", "nfs4", True), ("/old", "ext4", False), ("/tmp", "ext4", True)])
    for at in ("/small", "/share", "/old", "/tmp", "/data"):
        it[at] = [len(it) + 1, 0]
    return it


def test_where_the_converted_file_is_meanwhile(disks):
    size = 8 * GB
    assert mf.room(size) == ("/var/tmp", [])
    disks["/"][1] = 2 * size + 3e9          # not with the converter
    assert "17.6 GB for a while" in mf.room(size)[1][0]["text"]
    disks["/share"][1] = disks["/old"][1] = disks["/tmp"][1] = 1e12
    assert mf.room(size)[1], "neither another server nor a disk that can't be written"
    disks["/data"][1] = 1e12
    assert mf.room(size) == ("/data", [])
    disks["/"][1] = size + 3e9              # its copy fits, but not with the converter
    assert "Ollama needs 9.6 GB for it" in mf.room(size)[1][0]["text"]
    disks["/models"] = [50, size + 3e9]
    assert mf.room(size) == ("/data", [])
    disks["here"] = True
    assert mf.room(size) == ("/var/tmp", []), "the converter is here already"
    disks["here"] = False
    disks["/"][1] = 3e9
    assert "The converter needs 1.6 GB" in mf.room(size)[1][0]["text"]


def test_a_conversion_that_ended_with_the_server_leaves_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "CONVERTER", str(tmp_path / "opt"))
    mf.clean()
    (tmp_path / "opt").mkdir()
    left, other = tmp_path / "netgen-convert.a1B2c3", tmp_path / "data"
    for folder in (left, other):
        folder.mkdir()
        (folder / "model.gguf").write_bytes(b"x")
        (tmp_path / "opt/room").write_text(str(folder))
        mf.clean()
        assert not (tmp_path / "opt/room").exists()
    assert not left.exists() and other.exists(), "only a folder that a conversion made"


# ─── the look before the install ─────────────────────────────────────────────

def test_the_answer_for_a_folder(place, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mf, "room", lambda size: ("/data", []))
    folder = model(tmp_path / "trained")
    for path in (folder, folder / "config.json", folder / "model.safetensors"):
        it = own.look_at(str(path), "my-model")
        assert it["file"] == os.path.realpath(folder) and it["can_start"] and it["room"] == "/data"
        assert it["whole"] == (folder / "model.safetensors").stat().st_size and it["size"] > 1e7
        assert it["converter"] is False and it["architecture"] == "qwen2" and it["fits"] == "gpu"
    monkeypatch.setattr(mf, "room", lambda size: ("/var/tmp", [{"level": "stop", "text": "No room."}]))
    it = own.look_at(str(folder), "my-model")
    assert not it["can_start"] and [p["text"] for p in it["problems"]] == ["No room."]


def test_the_job_gets_the_folder(place, installs, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mf, "room", lambda size: ("/data", []))
    folder = model(tmp_path / "trained")
    whole = (folder / "model.safetensors").read_bytes()
    (folder / "model.safetensors").unlink()
    r = post(installs, "/api/admin/install_tool/model", {"model": "my-model", "file": str(folder)})
    assert r.status_code == 409 and "no safetensors file" in r.get_json()["error"]
    (folder / "model.safetensors").write_bytes(whole)
    r = post(installs, "/api/admin/install_tool/model", {"model": "my-model", "file": str(folder)})
    assert r.status_code == 200, r.get_json()
    said = " ".join(installs.host.ran("install_tool.sh")[-1])
    assert f"--setenv=NETGEN_OLLAMA_FILE={os.path.realpath(folder)}" in said
    assert "--setenv=NETGEN_OLLAMA_ROOM=/data" in said


# ─── the models of a server ──────────────────────────────────────────────────

@pytest.fixture
def disk(tmp_path, monkeypatch):
    """A server whose disk is `disk.top`"""
    real, top = os.scandir, tmp_path / "disk"
    top.mkdir()
    looked = []

    def scandir(folder):
        looked.append(folder)
        return real(f"{top}{folder}" if folder.startswith("/") and not folder.startswith(str(top)) else folder)
    monkeypatch.setattr(mf.os, "scandir", scandir)
    monkeypatch.setattr(mf, "_mounts", lambda: [("/", "ext4", True), ("/data/share", "nfs4", True)])
    look, size, changed = mf.look_in, os.path.getsize, os.path.getmtime

    def inside(ask):
        return lambda path: ask(path if path.startswith(str(top)) else f"{top}{path}")
    monkeypatch.setattr(mf, "look_in", inside(look))
    monkeypatch.setattr(mf.os.path, "getsize", inside(size))
    monkeypatch.setattr(mf.os.path, "getmtime", inside(changed))
    about = own._about
    monkeypatch.setattr(own, "_about", lambda path, size: about(f"{top}{path}", size))
    return SimpleNamespace(top=top, looked=looked)


def test_the_models_that_are_here(disk):
    model(disk.top / "root/runs/first/merged")
    model(disk.top / "data/base", chat=False)
    model(disk.top / "root/.cache/huggingface/hub/models--A--B/snapshots/123")
    model(disk.top / "data/.hf-cache/models--C--D/snapshots/456")
    bert = model(disk.top / "opt/embed", kind="BertModel")
    (disk.top / "data/x.gguf").write_bytes(gguf(tensors=((1024, 1024),), data=b"\1" * 20_000_000))
    (disk.top / "data/small.gguf").write_bytes(b"GGUF")
    for elsewhere in ("data/netgen-convert.a1B2c3", "data/share/m", "usr/m", "root/.ollama/m", "root/.local/share/Trash/m", "root/env/m",
                      "opt/node_modules/m", "root/.cache/huggingface/hub/models--A--B/blobs/m"):
        model(disk.top / elsewhere)
    (disk.top / "root/env/pyvenv.cfg").write_text("")
    os.utime(disk.top / "data/base", (1, 1))
    os.utime(bert, (9e9, 9e9))
    said = mf.on_this_server()
    found = {m["path"]: m for m in said["models"]}
    assert set(found) == {"/data/.hf-cache/models--C--D/snapshots/456", "/root/runs/first/merged", "/data/base", "/opt/embed", "/data/x.gguf",
                          "/root/.cache/huggingface/hub/models--A--B/snapshots/123"}
    assert said["complete"] is True and "/data/share" not in disk.looked, "another server can be gone"
    assert [m["path"] for m in said["models"]][-2:] == ["/data/base", "/opt/embed"], "the usable ones first, new before old"
    assert "BertModel" in found["/opt/embed"]["reason"] and found["/data/base"]["reason"] == ""
    assert found["/data/x.gguf"]["file"] is True and found["/data/x.gguf"]["about"] == "llama, 1M parameters, F16"
    assert found["/data/base"]["about"] == "qwen2, 0M parameters, no chat template"
    assert found["/data/base"]["file"] is False and found["/data/base"]["size"] > 1e7


def test_a_disk_that_takes_too_long(disk, monkeypatch):
    model(disk.top / "data/m")
    monkeypatch.setattr(mf, "LONGEST_LOOK", -1)
    assert mf.on_this_server() == {"models": [], "complete": False}
    monkeypatch.setattr(mf, "LONGEST_LOOK", 15)
    monkeypatch.setattr(mf, "MOST", 0)
    assert mf.on_this_server() == {"models": [], "complete": False}


def test_the_call_for_it(place, installs, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mf, "on_this_server", lambda: {"models": [], "complete": True})
    assert installs.client.get("/api/ai/ollama/on_this_server").get_json() == {"models": [], "complete": True}
