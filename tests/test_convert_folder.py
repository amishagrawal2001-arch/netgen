"""install_tool.sh model with a folder in the format of Hugging Face: the converter
comes, makes a GGUF file, Ollama gets it, and nothing of it is left. The server is
make-believe, and so are the converter and its Python."""
from __future__ import annotations

import io
import json
import os
import re
import signal
import subprocess
import sys
import tarfile
import time

import pytest

from tests.test_install_dpdk_unattended import pytestmark, server, stubs  # noqa: F401  (fixtures)
from tests.test_install_tool_script import Model, left_over, ollama, tool  # noqa: F401  (fixtures)

# That of llama.cpp loads a tokenizer this way, and writes how far it is.
CONVERTER = '''
import argparse, json, os, sys, time
from transformers.dynamic_module_utils import get_class_from_dynamic_module, resolve_trust_remote_code
import conversion
p = argparse.ArgumentParser()
p.add_argument("model"); p.add_argument("--outtype"); p.add_argument("--outfile")
a = p.parse_args()
says = os.path.join(a.model, "says")
if os.path.exists(os.path.join(a.model, "tokenizer.py")):
    if resolve_trust_remote_code(True, a.model, False, True):
        get_class_from_dynamic_module("tokenizer.X", a.model)
if os.path.exists(says):
    print(open(says).read(), file=sys.stderr)
    sys.exit(1)
print("INFO:gguf.gguf_writer:model.gguf: n_tensors = 290, total_size = 8.1G", file=sys.stderr)
for percent in (0, 3, 28, 100):
    print(f"\\rWriting: {percent:3}%|##  | 1.00G/8.10G [00:00<00:01, 198Mbyte/s]", end="", file=sys.stderr, flush=True)
    time.sleep(1.2 if os.environ.get("SLOW") else 0)
if os.environ.get("SEEN"):       # what it was given
    own = {n: os.readlink(p) if os.path.islink(p) else json.load(open(p))
           for n in os.listdir(a.model) for p in [os.path.join(a.model, n)]}
    parts = {}
    if hasattr(conversion, "ModelBase"):
        parts = {name: get().ready().rows for name, get in conversion.ModelBase().index_local_tensors("model").items()}
    json.dump({"folder": a.model, "files": own, "parts": parts}, open(os.environ["SEEN"], "w"))
time.sleep(60 if os.path.exists(os.path.join(a.model, "hangs")) else 0)
open(a.outfile, "w").write(f"GGUF {a.outtype} {os.environ['HF_HUB_OFFLINE']}")
'''
TRUST = '''
def resolve_trust_remote_code(trust_remote_code, name, has_local_code, has_remote_code, **more):
    if has_remote_code and not has_local_code and not trust_remote_code:
        raise ValueError(f"The repository {name} contains custom code which must be executed to load the model.")
    return trust_remote_code
def get_class_from_dynamic_module(reference, folder):
    exec(open(f"{folder}/tokenizer.py").read())
'''
# Enough of torch, safetensors and the converter to add an adapter to a model.
NUMBERS = '''
float32 = "32 bits"
class Tensor:
    def __init__(self, rows, kind=float32): self.rows, self.dtype = rows, kind
    shape = property(lambda self: (len(self.rows), len(self.rows[0])))
    def to(self, kind): return Tensor(self.rows, kind)
    def __matmul__(self, other):
        assert self.dtype == other.dtype == float32
        return Tensor([[sum(x * y for x, y in zip(row, column)) for column in zip(*other.rows)] for row in self.rows])
    def __mul__(self, by): return Tensor([[x * by for x in row] for row in self.rows])
    def __add__(self, other):
        assert self.dtype == other.dtype == float32 and self.shape == other.shape
        return Tensor([[x + y for x, y in zip(*rows)] for rows in zip(self.rows, other.rows)])
'''
LOADER = """
import json
from torch import Tensor
def load_file(path): return {name: Tensor(rows, "16 bits") for name, rows in json.load(open(path)).items()}
"""
INDEX = """
from torch import Tensor
class LazyTorchTensor:
    def __init__(self, meta, args, func): self.meta, self.args, self.func = meta, args, func
    shape = property(lambda self: self.meta[1])
    meta_with_dtype_and_shape = staticmethod(lambda kind, shape: (kind, shape))
    def ready(self):
        its = self.func(*(a.ready() if isinstance(a, LazyTorchTensor) else a for a in self.args))
        assert (its.dtype, its.shape) == self.meta
        return its
class ModelBase:
    def index_local_tensors(self, prefix):
        its = {"model.a.weight": [[1, 2], [3, 4], [5, 6]], "model.b.weight": [[1, 1], [1, 1]], "vision.c.weight": [[0]]}
        self._source_tensor_names = {n: None if "vision" in n else n.replace("model.", "text.") for n in its}
        lazy = lambda rows: LazyTorchTensor(("16 bits", (len(rows), len(rows[0]))), (Tensor(rows, "16 bits"),), lambda t: t)
        return {self._source_tensor_names[n]: (lambda rows=rows: lazy(rows)) for n, rows in its.items() if "vision" not in n}
"""


@pytest.fixture
def trained(tool, monkeypatch):  # noqa: F811
    """A server with a model at `folder`, and the converter at github.com"""
    version = re.search(r"^CONVERTER_VERSION=(\w+)", tool.script.read_text(), re.M)[1]
    with tarfile.open(tool.state / "converter", "w:gz") as tar:
        for name, text in {"convert_hf_to_gguf.py": CONVERTER, "conversion/__init__.py": "", "LICENSE": "MIT",
                           "gguf-py/gguf/__init__.py": "", "models/big.gguf": "x",
                           "requirements/requirements-convert_hf_to_gguf.txt": "torch"}.items():
            info = tarfile.TarInfo(f"llama.cpp-{version}/{name}")
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text.encode()))
    tool.write("stubs/transformers/__init__.py", "")
    tool.write("stubs/transformers/dynamic_module_utils.py", TRUST)
    curl = (tool.bin / "curl").read_text()
    (tool.bin / "curl").write_text(curl.replace('case "$*" in\n', '''case "$*" in
  *fsSIL*llama.cpp*) printf 'HTTP/2 200\\r\\n';;
  *llama.cpp*) [ -e "$STATE/no_github" ] && { echo "curl: (6) Could not resolve host: github.com" >&2; exit 6; }
     cp "$STATE/converter" "$file";;
''', 1))
    tool._tool(tool.state / "venv_python", f'''
case "$*" in
  *"import torch"*) [ ! -e "$STATE/venv_broken" ]; exit $?;;
  *"pip install"*) echo "Collecting torch"; echo "  Downloading torch-2.11.0.whl (190.3 MB)"
     [ -e "$STATE/pip" ] || exit 0; cat "$STATE/pip"; exit 1;;
esac
shift; PYTHONPATH="{tool.root}/stubs" exec {sys.executable} "$@"''')
    python = (tool.bin / "python3").read_text()
    (tool.bin / "python3").write_text(python.replace("case ", '''case "$*" in
  "-m venv "*) mkdir -p "$3/bin"; cp "$STATE/venv_python" "$3/bin/python"; exit 0;;
  "-c import venv"*) [ ! -e "$STATE/no_venv" ] || exit 1; exit 0;; esac
case ''', 1))
    for name in ("nice", "mkdir", "cp", "tail", "tee", "gzip"):
        if not (tool.bin / name).exists():
            path = next(f"{d}/{name}" for d in ("/bin", "/usr/bin") if os.path.exists(f"{d}/{name}"))
            (tool.bin / name).symlink_to(path)
    tool.folder = tool.root / "data/my model/merged"
    tool.folder.mkdir(parents=True)
    (tool.folder / "config.json").write_text("{}")
    tool.set("runs")
    tool.home = tool.root / "opt/netgen-convert" / version[:12]
    tool.with_it = {"NETGEN_OLLAMA_MODEL": "my-model", "NETGEN_OLLAMA_FILE": str(tool.folder)}
    return tool


def convert(tool, **env):  # noqa: F811
    return tool.run("model", env={**tool.with_it, **env})


def test_from_a_folder_to_an_answer(trained):
    run = convert(trained)
    assert run.rc == 0 and run.last == "MODEL-RESULT ok reason=", run
    assert list(Model.blobs.values()) == [b"GGUF q8_0 1"], "8 bits for each number, without looking at the internet"
    parts = [line for line in run.out.splitlines() if line.startswith("═══")]
    assert parts == ["═══ Part 1 of 3: Converter ═══", "═══ Part 2 of 3: Conversion ═══", "═══ Part 3 of 3: Ollama ═══"]
    for text in ("Downloading torch-2.11.0.whl (190.3 MB)", "It stays there for the next model.",
                 f"Converting {trained.folder} to a GGUF file", "Giving the converted file to Ollama, as my-model.",
                 "my-model is here.", "It answers."):
        assert text in run.out, text
    assert "Collecting" not in run.out
    assert left_over(trained) == [] and [p.name for p in trained.folder.iterdir()] == ["config.json"]
    assert sorted(p.name for p in trained.home.parent.iterdir()) == [trained.home.name]
    assert {p.name for p in trained.home.iterdir()} == {"convert_hf_to_gguf.py", "conversion", "gguf-py", "LICENSE",
                                                        "requirements", "venv", "ready"}, "only what is needed"
    # The next one does not download anything.
    (trained.home.parent / "0123456789ab").mkdir()
    trained.set("no_github")
    run = convert(trained)
    assert run.rc == 0 and "is on this server already" in run.out and "Downloading" not in run.out, run


def seen(trained, **env):
    file = trained.root / "seen.json"
    run = convert(trained, SEEN=str(file), **env)
    assert run.rc == 0, run
    return json.loads(file.read_text())


def test_what_transformers_5_saves_can_be_read(trained):
    """The converter has transformers 4, which ends at these two. "'list' object has no attribute 'keys'" """
    told = trained.folder / "tokenizer_config.json"
    told.write_text(json.dumps({"tokenizer_class": "TokenizersBackend", "extra_special_tokens": ["<a>", "<b>"], "x": 1}))
    before, got = told.read_text(), seen(trained)
    assert got["files"].pop("tokenizer_config.json") == {
        "tokenizer_class": "PreTrainedTokenizerFast", "additional_special_tokens": ["<a>", "<b>"], "x": 1}
    assert got["files"] == {"config.json": f"{trained.folder}/config.json"} and got["folder"].endswith("/model/merged"), "the rest are links"
    assert told.read_text() == before and left_over(trained) == [], "the model stays as it is"
    told.write_text(json.dumps({"tokenizer_class": "A", "extra_special_tokens": {"image": "<i>"}}))     # that of 4
    assert seen(trained)["files"]["tokenizer_config.json"] == json.loads(told.read_text())


@pytest.fixture
def lora(trained):
    """An adapter and its model"""
    base = trained.root / "data/base"
    base.mkdir()
    for name, text in {"config.json": "{}", "tokenizer.json": "base", "merges.txt": "base", "model.safetensors": "base",
                       "tokenizer_config.json": '{"chat_template": "base", "of": "base"}'}.items():
        (base / name).write_text(text)
    (trained.folder / "config.json").unlink()
    trained.lora = {"base_model.model.model.a.lora_A.weight": [[1, 10]],
                    "base_model.model.model.a.lora_B.weight": [[1], [2], [3]]}
    trained.settings = {"r": 1, "lora_alpha": 2}
    for name, text in {"torch/__init__.py": NUMBERS, "safetensors/__init__.py": "", "safetensors/torch.py": LOADER}.items():
        trained.write(f"stubs/{name}", text)
    archive = trained.state / "converter"
    with tarfile.open(archive) as tar:
        files = {m.name: tar.extractfile(m).read() for m in tar.getmembers()}
    top = next(iter(files)).split("/")[0]
    files[f"{top}/conversion/__init__.py"] = b"from conversion.base import ModelBase"
    files[f"{top}/conversion/base.py"] = INDEX.encode()
    with tarfile.open(archive, "w:gz") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text))
    trained.base, trained.with_it = base, {**trained.with_it, "NETGEN_OLLAMA_BASE": str(base)}

    def ready():
        (trained.folder / "adapter_config.json").write_text(json.dumps(trained.settings))
        (trained.folder / "adapter_model.safetensors").write_text(json.dumps(trained.lora))
        return trained
    trained.ready = ready
    return ready()


def test_an_adapter_is_added_to_its_model(lora):
    got = seen(lora)
    assert got["parts"] == {"text.a.weight": [[1 + 2, 2 + 20], [3 + 4, 4 + 40], [5 + 6, 6 + 60]], "text.b.weight": [[1, 1], [1, 1]]}
    assert set(got["files"]) == {"config.json", "tokenizer.json", "merges.txt", "model.safetensors", "tokenizer_config.json"}
    lora.settings = {"r": 4, "lora_alpha": 6, "use_rslora": True}
    lora.lora = {"base_model.model.model.b.lora_A.weight": [[1, 0]] * 4, "base_model.model.model.b.lora_B.weight": [[1] * 4] * 2}
    assert seen(lora.ready())["parts"]["text.b.weight"] == [[1 + 4 * 6 / 2, 1]] * 2, "alpha / the root of the rank"
    run = convert(lora)
    assert f"Adding the adapter {lora.folder} to its model {lora.base}, and converting both" in run.out
    assert "The folders stay as they are" in run.out and left_over(lora) == []
    assert len(list(lora.folder.iterdir())) == 2 and len(list(lora.base.iterdir())) == 5


@pytest.mark.parametrize("own, chat, tokenizer", [
    ({}, "base", "base"),
    ({"tokenizer.json": "own", "tokenizer_config.json": '{"of": "own"}'}, "base", "own"),
    ({"tokenizer.json": "own"}, "base", "own"),
    ({"tokenizer.json": "own", "tokenizer_config.json": '{"of": "own", "chat_template": "own"}'}, "own", "own"),
    ({"tokenizer_config.json": '{"chat_template": "own"}'}, "own", "base")])
def test_the_words_of_an_adapter(lora, own, chat, tokenizer):
    """A training can bring its own tokenizer or chat template, or none."""
    for name, text in own.items():
        (lora.folder / name).write_text(text)
    files = seen(lora)["files"]
    of = lora.base if tokenizer == "base" else lora.folder
    assert files["tokenizer.json"] == f"{of}/tokenizer.json" and files["config.json"] == f"{lora.base}/config.json"
    told = json.loads((of / "tokenizer_config.json").read_text()) if (of / "tokenizer_config.json").exists() else {}
    assert files["tokenizer_config.json"] == {**told, "chat_template": chat}
    assert ("merges.txt" in files) == (tokenizer == "base"), "not half of each"


def test_the_chat_template_of_an_adapter_as_a_file(lora):
    (lora.base / "chat_template.json").write_text("{}")
    (lora.folder / "chat_template.jinja").write_text("own")
    files = seen(lora)["files"]
    assert "chat_template.jinja" in files and "chat_template.json" not in files


def test_an_adapter_whose_model_is_gone_or_other(lora):
    lora.lora = {k.replace("model.model.a", "model.vision.c"): v for k, v in lora.lora.items()}
    run = convert(lora.ready(), SEEN=str(lora.root / "x"))
    assert run.rc != 0 and "The adapter changes vision.c.weight, which the converter leaves out." in run.last, run
    for file in lora.base.iterdir():
        file.unlink()
    lora.base.rmdir()
    run = convert(lora)
    assert run.rc != 0 and f"{lora.base}, the model of this adapter, is not on this server any more." in run.last, run


def test_how_far_it_is(trained):
    run = convert(trained, SLOW="1")
    said = re.findall(r"^\[INFO\]   (\d+)% of 8100 MB$", run.out, re.M)
    assert run.rc == 0 and said and said == sorted(set(said), key=int), run


def test_a_converter_that_is_broken_or_old_is_made_again(trained):
    assert convert(trained).rc == 0
    old = trained.home.parent / "0123456789ab"
    old.mkdir()
    trained.set("venv_broken")      # the Python of the server was changed
    run = convert(trained)
    assert run.rc == 0 and "Downloading the converter" in run.out and not old.exists(), run


def test_another_disk_for_the_converted_file(trained):
    room = trained.root / "data2"
    room.mkdir()
    (trained.folder / "hangs").write_text("")
    with subprocess.Popen(["/bin/bash", str(trained.script), "model"], stdout=subprocess.PIPE, text=True,
                          stderr=subprocess.STDOUT, start_new_session=True,
                          env={**trained.env(), **trained.with_it, "NETGEN_OLLAMA_ROOM": str(room)}) as job:
        end = time.monotonic() + 40
        while not list(room.glob("netgen-convert.*")) and time.monotonic() < end:
            time.sleep(.05)
        made = list(room.iterdir())
        assert len(made) == 1 and oct(made[0].stat().st_mode)[-3:] == "700"
        assert (trained.home.parent / "room").read_text() == str(made[0]), "for one that ends with the server"
        os.killpg(job.pid, signal.SIGTERM)          # what Cancel does
        out = job.communicate(timeout=30)[0]
    assert job.returncode != 0 and "MODEL-RESULT failed" in out
    assert not list(room.iterdir()) and left_over(trained) == [] and not (trained.home.parent / "room").exists()
    assert (trained.home / "ready").exists() and not Model.blobs


def test_what_an_ended_one_left_is_deleted(trained):
    left, other = trained.root / "data2/netgen-convert.a1B2c3", trained.root / "data2/other"
    for folder in (left, other):
        folder.mkdir(parents=True)
        trained.write("opt/netgen-convert/room", str(folder))
        assert convert(trained).rc == 0
    assert not left.exists() and other.exists()


def test_the_code_of_a_model_does_not_run(trained):
    """The converter would run it, as root."""
    (trained.folder / "tokenizer.py").write_text(f"open({str(trained.root / 'owned')!r}, 'w').write('x')")
    run = convert(trained)
    assert run.rc != 0 and "it needs program code that comes with it, and netgen does not run code of a model." in run.last
    assert not (trained.root / "owned").exists() and left_over(trained) == [] and not Model.blobs


@pytest.mark.parametrize("says, why", [
    ("ERROR:hf-to-gguf:Model NewForCausalLM is not supported", "the converter does not know its kind (NewForCausalLM)"),
    ("OSError: [Errno 28] No space left on device", "the disk with"),
    ("NotImplementedError: BPE pre-tokenizer was not recognized - update get_vocab_base_pre()", "does not know its tokenizer"),
    ("Traceback:\nnumpy.core.MemoryError: x", "the memory of this server is not enough"),
    ("Traceback:\n  File x\nValueError: Can not map tensor 'a.b'.", "ValueError: Can not map tensor 'a.b'."),
    ("something else", "something else.")])
def test_why_it_was_not_converted(trained, says, why):
    (trained.folder / "says").write_text(says)
    run = convert(trained)
    assert run.rc != 0 and run.last.startswith("MODEL-RESULT failed reason=This model could not be converted:"), run
    assert why in run.last and left_over(trained) == [] and (trained.home / "ready").exists()


@pytest.mark.parametrize("pip, why", [
    ("WARNING: Retrying after connection broken by 'NewConnectionError'\nERROR: No matching distribution found for torch",
     "pypi.org or download.pytorch.org can't be reached from this server"),
    ("ERROR: Could not install packages: [Errno 28] No space left on device", "the disk is full"),
    ("ERROR: Something is wrong", "Something is wrong")])
def test_a_converter_that_does_not_come(trained, pip, why):
    trained.set("pip", pip + "\n")
    run = convert(trained)
    assert run.rc != 0 and f"The converter could not be installed: {why}. On a server without internet" in run.last, run
    assert not trained.home.exists() and left_over(trained) == []


def test_another_install_leaves_the_converter_alone(trained):
    """Docker can be installed while a language model comes."""
    part = trained.write(f"opt/netgen-convert/{trained.home.name}/venv/half", "x")
    trained.set("docker_runs")
    trained.run("docker")
    assert part.exists()


def test_a_server_without_internet(trained):
    trained.set("no_github")
    run = convert(trained)
    assert run.rc != 0 and "from github.com: Could not resolve host: github.com. On a server without internet, use a GGUF" \
        in run.last, run
    assert not trained.home.exists() and left_over(trained) == []


def test_python_without_its_part_for_folders_of_its_own(trained):
    trained.set("no_venv")
    run = convert(trained)
    assert [c for c in run.calls if c.startswith("apt-get install")][0].endswith("python3-venv"), run
