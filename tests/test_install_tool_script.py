"""install_tool.sh: Docker, or Ollama with its language model, on a make-believe
server. The checks before it, the server and the page are in
test_install_docker_ollama.py.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.test_install_dpdk_unattended import (  # noqa: F401  (fixtures)
    pytestmark, server, stubs,
)

UNIT = "etc/systemd/system/ollama.service"
IPV4 = f"{UNIT}.d/netgen-ipv4.conf"


class Model(BaseHTTPRequestHandler):
    """Ollama's own answers while it gets a language model, and to a question."""
    lines: list = []
    answer = (200, {"response": "Ready"})
    asked: list = []
    still = 0           # after its lines: so many seconds of the last one again
    silent = 0          # before its lines: so many seconds without a word
    turn = None         # the file with which the install and its cancel take turns
    turns: list = []    # what is in it: (what Ollama says next, text)
    here: list = []     # the models that it has
    blobs: dict = {}    # {digest: the file}
    blob_code = 201
    changed: list = []  # the models that it copied and deleted

    def do_HEAD(self):
        self.send_response(200 if self.path.removeprefix("/api/blobs/") in self.blobs else 404)
        self.end_headers()

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"models": [{"name": name} for name in self.here]}).encode())

    def do_DELETE(self):
        name = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["model"]
        self.changed.append(["delete", name])
        self.here[:] = [one for one in self.here if one != name]
        self.send_response(200)
        self.end_headers()

    def look_at_turn(self, what):
        if self.turn:
            self.wfile.flush()
            time.sleep(.5)      # until the script has read what came before
            self.turns.append((what, self.turn.read_text() if self.turn.exists() else ""))

    def do_POST(self):
        if self.path.startswith("/api/blobs/"):
            said = self.rfile.read(int(self.headers["Content-Length"]))
            if self.blob_code == 201:
                self.blobs[self.path.removeprefix("/api/blobs/")] = said
            self.send_response(self.blob_code)
            self.end_headers()
            self.wfile.write(b'{"error": "no space left"}')
            return
        self.asked.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        if self.path == "/api/copy":
            self.changed.append(["copy", *self.asked.pop().values()])
            self.here.append(self.changed[-1][2])
            self.send_response(200)
            self.end_headers()
            return
        if self.path == "/api/create" and not any("error" in line for line in self.lines):
            self.here.append(self.asked[-1]["model"])
        if self.path == "/api/generate":
            self.look_at_turn("answer")
        if self.path == "/api/generate":
            self.send_response(self.answer[0])
            self.end_headers()
            self.wfile.write(json.dumps(self.answer[1]).encode())
            return
        self.send_response(200)
        self.end_headers()
        time.sleep(self.silent)
        for line in self.lines:
            if not line.get("status", "").startswith("pulling"):
                self.look_at_turn(line.get("status"))
            try:
                self.wfile.write(json.dumps(line).encode() + b"\n")
            except OSError:
                return
        end = time.monotonic() + self.still
        while time.monotonic() < end:       # Ollama goes on to say how far it is
            try:
                self.wfile.write(json.dumps(self.lines[-1]).encode() + b"\n")
                self.wfile.flush()
            except OSError:
                return
            time.sleep(.02)

    def log_message(self, *_):
        pass


@pytest.fixture
def ollama():
    web = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    web.daemon_threads = True
    threading.Thread(target=web.serve_forever, daemon=True).start()
    size = 2_019_377_376
    Model.lines = [{"status": "pulling manifest"}, *(
        {"status": "pulling", "total": size, "completed": size * n // 20}
        for n in range(21)), {"status": "success"}]
    Model.answer, Model.asked, Model.still, Model.silent = (200, {"response": "Ready"}), [], 0, 0
    Model.turn, Model.turns, Model.here = None, [], []
    Model.blobs, Model.blob_code, Model.changed = {}, 201, []
    yield web.server_address[1]
    web.shutdown()
    web.server_close()


@pytest.fixture
def tool(server, ollama):  # noqa: F811
    server.script = server._copy_script("install_tool.sh")
    server.script.write_text(server.script.read_text().replace(
        "127.0.0.1:11434", f"127.0.0.1:{ollama}").replace("STANDS_STILL=90", "STANDS_STILL=0.3")
        .replace("sleep 10;", "sleep 0.1;"))
    for name in ("seq", "tar", "mv"):
        (server.bin / name).symlink_to(shutil.which(name, path="/usr/bin:/bin"))
    for path in ("usr/local/bin", "var/tmp", "etc/systemd/system"):
        (server.root / path).mkdir(parents=True, exist_ok=True)
    _archive(server, {"bin/ollama": "#!/bin/sh\n", "lib/ollama/libggml.so": "cpu",
                      "lib/ollama/cuda_v13/libggml-cuda.so": "gpu"})
    for name, body in {
        "curl": '''
file=""; for a; do [ "$prev" = -o ] && file="$a"; prev="$a"; done
case "$*" in
  *api/version*) [ -e "$STATE/runs" ] || exit 7; echo '{"version":"0.40.26"}';;
  *registry.ollama.ai*) case "$1" in
     -6) exit "$(cat "$STATE/ipv6" 2>/dev/null || echo 0)";;
     -4) [ ! -e "$STATE/no_ipv4" ] || exit 28;; esac;;
  *releases/latest*) [ -e "$STATE/no_github" ] && exit 6
     printf 'HTTP/2 302\\r\\nlocation: https://github.com/ollama/ollama/releases/tag/v0.40.26\\r\\n';;
  *sha256sum.txt*) cat "$STATE/sums";;
  *fsSIL*) printf 'content-length: 0\\r\\nContent-Length: 1763000000\\r\\n';;
  *) [ -e "$STATE/breaks" ] && { echo "curl: (56) Recv failure" >&2; exit 56; }
     cp "$STATE/archive" "$file";;
esac''',
        "zstd": 'for last; do :; done; cat "$last"',
        "stat": "echo 881500000",
        "sha256sum": f'exec {sys.executable} -c "import hashlib,sys; '
                     f'print(hashlib.sha256(open(sys.argv[1], \'rb\').read())'
                     f'.hexdigest(), sys.argv[1])" "$1"',
        "systemctl": f'''
case "$*" in
  "cat ollama.service") [ -e "$ROOT/{UNIT}" ]; exit $?;;
  "enable --now ollama.service") [ -e "$STATE/dies" ] || : > "$STATE/runs";;
  "show ollama.service -p Environment") echo "Environment=PATH=/bin $(cat "$STATE/listens" 2>/dev/null)";;
  "restart ollama.service") if [ -e "$STATE/needs_ipv6" ] && [ -e "$ROOT/{IPV4}" ]
     then rm -f "$STATE/runs"; else : > "$STATE/runs"; fi;;
  "enable --now docker.service") [ -e "$STATE/dies" ] || [ -e "$STATE/old_socket" ] || : > "$STATE/docker_runs";;
  "is-failed --quiet docker.service"|"is-active --quiet docker.service") [ ! -e "$STATE/docker_runs" ]
     case "$1$?" in is-failed*) ;; *0) false;; *) true;; esac;;
  "stop docker.service docker.socket") rm -f "$STATE/old_socket";;
esac''',
        "journalctl": 'echo "Error: something is in the way"',
        "id": '[ "$1" != ollama ] || exit 1; echo "${FAKE_UID:-0}"',
        "getent": '[ "$2" = video ]',
        "useradd": "", "usermod": "",
        "python3": f'''
case "$1" in -|-c) exec {sys.executable} "$@";; esac
case "$*" in *proxy) cat "$STATE/proxy" 2>/dev/null;;
  *docker-packages) cat "$STATE/docker_packages" 2>/dev/null;; esac''',
    }.items():
        server._tool(server.bin / name, body)
    server._tool(server.state / "tools/docker.io/docker",
                 '[ -e "$STATE/docker_runs" ] && echo 28.2.2')
    env = server.env
    server.env = lambda: {**env(), "PATH":
                          f"{env()['PATH']}:{server.root}/usr/local/bin"}
    return server


def _archive(server, files, good_sum=True):  # noqa: F811
    path = server.state / "archive"
    with tarfile.open(path, "w") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(text), 0o755
            tar.addfile(info, io.BytesIO(text.encode()))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    server.set("sums", "0000  ./ollama-linux-arm64.tar.zst\n"
               f"{digest if good_sum else 'f' * 64}  ./ollama-linux-amd64.tar.zst\n")


def left_over(tool):
    return [p.name for p in (tool.root / "var/tmp").iterdir()]


def test_ollama_on_a_fresh_server(tool):
    run = tool.run("ollama", "--auto")
    assert run.rc == 0 and run.last == "OLLAMA-RESULT ok reason=", run
    assert os.access(tool.root / "usr/local/bin/ollama", os.X_OK)
    assert (tool.root / "usr/local/lib/ollama/libggml.so").is_file()
    # 2.5 GB that a server without such a card can't use.
    assert not (tool.root / "usr/local/lib/ollama/cuda_v13").exists()
    unit = tool.read(UNIT)
    assert "User=ollama" in unit and "/usr/local/bin/ollama serve" in unit
    assert "0.0.0.0" not in unit and "PROXY" not in unit
    assert any("/usr/share/ollama ollama" in c for c in run.called("useradd"))
    assert run.called("usermod") == ["usermod -a -G video ollama"]
    # The version for the program and for its checksum is the same.
    assert len([c for c in run.called("curl") if "/download/v0.40.26/" in c]) == 3
    assert "50% of 1763 MB" in run.out
    assert not run.called("apt-get") and left_over(tool) == []
    assert "nvidia" not in "\n".join(run.calls).lower()
    # The model is an install of its own, that nothing has to wait for.
    assert Model.asked == [] and "2019 MB" not in run.out


def test_the_language_model(tool):
    tool.set("runs")
    run = tool.run("model", "--auto")
    assert run.rc == 0 and run.last == "MODEL-RESULT ok reason=", run
    assert "50% of 2019 MB" in run.out and run.out.count("% of 2019 MB") == 21
    # At the end the model is asked something, so "installed" also means "answers".
    assert Model.asked[-1]["model"] == "llama3.2" and Model.asked[-1]["prompt"]
    assert "It answers. Netgen AI can use it." in run.out
    assert left_over(tool) == []


@pytest.mark.parametrize("here, model", [("llama3.2:latest", "llama3.2"), ("llama3.1:8b", "llama3.1:8b")])
def test_a_model_that_is_here_already_is_not_downloaded(tool, here, model):
    """Also without internet: the log said "Downloading" each time."""
    for name in ("runs", "no_ipv4"):
        tool.set(name)
    Model.here = ["qwen3:4b", here]
    Model.lines = [{"error": "pull model manifest: no route"}]
    run = tool.run("model", env={"NETGEN_OLLAMA_MODEL": model})
    assert run.rc == 0 and run.last == "MODEL-RESULT ok reason=", run
    assert f"{model} is on this server already. Nothing has to be downloaded." in run.out
    assert "Downloading" not in run.out and "It answers. Netgen AI can use it." in run.out
    assert len(Model.asked) == 1 and Model.asked[0]["prompt"], "only the question, no download"


def own_model(tool, content=b"GGUF and so on", where="data/my model.gguf"):
    """A file on the server, for a model of one's own"""
    file = tool.root / where
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(content)
    tool.set("runs")
    return file, {"NETGEN_OLLAMA_MODEL": "my-model", "NETGEN_OLLAMA_FILE": str(file)}


@pytest.mark.parametrize("where, stays", [("data/my model.gguf", True), ("models/netgen-uploads/ab.gguf", False)])
def test_a_model_of_ones_own(tool, where, stays):
    file, env = own_model(tool, where=where)
    Model.here = ["my-model:latest"]        # it takes the place of this one
    run = tool.run("model", env=env)
    assert run.rc == 0 and run.last == "MODEL-RESULT ok reason=", run
    assert "my-model is here." in run.out and "It answers. Netgen AI can use it." in run.out
    assert "Downloading" not in run.out and "proxy" not in run.out
    digest = "sha256:" + hashlib.sha256(b"GGUF and so on").hexdigest()
    assert Model.blobs == {digest: b"GGUF and so on"}
    assert Model.asked[0] == {"model": "my-model", "files": {"model.gguf": digest}}
    assert file.exists() is stays, "what the console sent is not needed any more"
    assert not list((tool.root / "var/tmp").iterdir())
    Model.blobs[digest] = b"it has it already"
    file.write_bytes(b"GGUF and so on")
    run = tool.run("model", env=env)
    assert run.rc == 0 and "Ollama has this file already." in run.out
    assert Model.blobs == {digest: b"it has it already"}


@pytest.mark.parametrize("where", ["data/x.gguf", "models/netgen-uploads/ab.gguf"])
def test_a_file_that_ollama_does_not_take(tool, where):
    """Its copy would stay until Ollama starts again, an hour later or more."""
    file, env = own_model(tool, where=where)
    copies = tool.root / "store/blobs"
    copies.mkdir(parents=True)
    (tool.state / "listens").write_text(f"OLLAMA_MODELS={copies.parent}")
    copy = copies / f"sha256-{hashlib.sha256(b'GGUF and so on').hexdigest()}"
    copy.write_text("x")
    (copies / "sha256-other").write_text("x")
    Model.lines = [{"status": "parsing GGUF"}, {"error": f'read "{copy}": unknown architecture'}]
    run = tool.run("model", env=env)
    assert run.rc != 0 and "unknown architecture" in run.last, run
    assert run.last.startswith("MODEL-RESULT failed reason=Ollama does not take this file as a language model: ")
    assert [p.name for p in copies.iterdir()] == ["sha256-other"]
    assert file.exists() is (where == "data/x.gguf")
    # One that it had before is of another model.
    copy.write_text("x")
    Model.blobs = {"sha256:" + copy.name[7:]: b""}
    file.write_bytes(b"GGUF and so on")
    assert tool.run("model", env=env).rc != 0 and copy.exists()


SAID = ("llama-server process has terminated: exit status 1: error loading model: unknown model architecture: 'odd' "
        "error loading model: unknown model architecture: 'odd'")


@pytest.mark.parametrize("before", [False, True])
def test_a_model_that_ollama_can_not_run(tool, before):
    """It was "installed", Netgen AI asked it, and the one that had its name was gone."""
    file, env = own_model(tool)
    env["NETGEN_OLLAMA_MODEL"] = "my-model:latest"
    Model.here = ["my-model:latest"] if before else []
    Model.answer = (500, {"error": SAID})
    run = tool.run("model", env=env)
    assert run.rc != 0 and run.last == (
        "MODEL-RESULT failed reason=Ollama 0.40.26 can't run this model: unknown model architecture: 'odd'. A newer "
        "version of Ollama may be able to. Its copy is deleted" + (
            ", and the my-model:latest that was here before is back." if before else ".")), run
    assert Model.here == (["my-model:latest"] if before else []) and file.exists()
    assert Model.changed == ([["copy", "my-model:latest", "my-model:latest-before"], ["delete", "my-model:latest"],
                              ["copy", "my-model:latest-before", "my-model:latest"],
                              ["delete", "my-model:latest-before"]] if before else [["delete", "my-model:latest"]])


@pytest.mark.parametrize("says", [
    "model requires more system memory (5.6 GiB) than is available (3.1 GiB)", "timed out",
    "error loading model: unable to allocate CUDA0 buffer"])
def test_one_that_may_answer_the_next_time_stays(tool, says):
    file, env = own_model(tool)
    Model.here, Model.answer = ["my-model"], (500, {"error": says})
    run = tool.run("model", env=env)
    assert run.rc == 0 and f"did not answer a question: {says}." in run.last, run
    assert Model.changed == [["copy", "my-model", "my-model-before"], ["delete", "my-model-before"]]


def test_a_downloaded_one_that_ollama_can_not_run_is_kept(tool):
    """A newer Ollama may run it, and it was many gigabytes."""
    tool.set("runs")
    Model.answer = (500, {"error": SAID})
    run = tool.run("model", env={"NETGEN_OLLAMA_MODEL": "hf.co/a/b-GGUF:latest"})
    assert run.rc != 0 and "can't run hf.co/a/b-GGUF:latest: unknown model architecture: 'odd'." in run.last, run
    assert "stays on the disk" in run.last and Model.changed == []


def test_a_refused_file_leaves_the_model_of_that_name(tool):
    file, env = own_model(tool)
    Model.here, Model.lines = ["my-model"], [{"error": "unknown architecture"}]
    assert tool.run("model", env=env).rc != 0
    assert Model.here == ["my-model"] and Model.changed[-1] == ["delete", "my-model-before"]


def test_a_file_that_is_gone_or_an_ollama_that_ends(tool):
    file, env = own_model(tool)
    file.unlink()
    run = tool.run("model", env=env)
    assert run.rc != 0 and f"The file {file} is not on this server any more." in run.last, run
    file.write_bytes(b"GGUF")
    Model.blob_code = 507
    run = tool.run("model", env=env)
    assert run.rc != 0 and "my-model could not be given to Ollama: no space left." in run.last, run
    assert not [a for a in Model.asked if "files" in a]


def test_a_model_of_hugging_face_names_its_own_addresses(tool):
    tool.set("runs")
    Model.lines = [{"error": "dial tcp: lookup huggingface.co: no such host"}]
    run = tool.run("model", env={"NETGEN_OLLAMA_MODEL": "hf.co/a/b-GGUF:Q4_K_M"})
    assert run.rc != 0 and "reach huggingface.co and the addresses that end in hf.co" in run.last, run
    assert "ollama.ai" not in run.last


def test_another_size_of_a_model_is_another_model(tool):
    tool.set("runs")
    Model.here = ["llama3.1:8b", "llama3.2:1b"]
    run = tool.run("model")
    assert run.rc == 0 and "Downloading llama3.2 (2 GB)..." in run.out and "already" not in run.out, run


def test_another_language_model(tool):
    tool.set("runs")
    run = tool.run("model", env={"NETGEN_OLLAMA_MODEL": "llama3.1:8b"})
    assert run.rc == 0 and "[INFO] Downloading llama3.1:8b...\n" in run.out and "(2 GB)" not in run.out, run
    assert Model.asked[-1]["model"] == "llama3.1:8b" and "llama3.2" not in run.out


@pytest.mark.parametrize("says", ["It runs on the CPU.", "It runs on the GPU (NVIDIA L40S).", ""])
def test_the_log_says_what_the_model_runs_on(tool, says):
    """The same part of netgen says it as in the client and on the console"""
    tool.set("runs")
    tool._tool(tool.bin / "netgen-python", f'''
case "$*" in "-m utils.ai.model http://127.0.0.1:"*) echo "{says}";; *) exit 9;; esac''')
    run = tool.run("model", env={"NETGEN_PYTHON": str(tool.bin / "netgen-python"), "NETGEN_HOME": str(tool.root)})
    assert run.rc == 0 and run.last == "MODEL-RESULT ok reason=", run
    assert (f"[INFO] {says}\n" in run.out) if says else "[INFO] \n" not in run.out


@pytest.mark.parametrize("lines, silent, mb", [
    ([{"status": "pulling manifest"}, {"status": "pulling", "total": 2_019_377_376, "completed": 0}], 0, "0 of 2019"),
    ([{"status": "pulling manifest"}], 0, "0 of 0"),
    ([{"status": "pulling manifest"}], 20, "0 of 0"),
    ([{"status": "pulling", "total": 2_019_377_376, "completed": 2_019_377_376}], 0, "2019 of 2019")])
def test_a_download_that_stands_still_ends_with_a_reason(tool, lines, silent, mb):
    """Seen on a lab server: 0 % for 20 minutes, and the client waited for it.
    Ollama says the same again and again, or nothing."""
    tool.set("runs")
    Model.lines, Model.silent, Model.still = lines, silent, 20
    run = tool.run("model")
    assert run.rc == 1 and run.last.startswith("MODEL-RESULT failed reason=The download of the language model "
                                               "llama3.2 stands still: no data comes from"), run
    assert run.out.count(f"at {mb} MB.") == 3 and run.out.count("Tries again") == 2
    assert [a.get("prompt") for a in Model.asked] == [None] * 3


def test_a_model_that_is_checked_for_a_long_time_is_not_a_download_that_stands_still(tool):
    tool.set("runs")
    size = 2_019_377_376
    Model.lines, Model.still = [{"status": "pulling", "total": size, "completed": size},
                                {"status": "verifying sha256 digest"}], 1.5
    run = tool.run("model")
    assert run.rc == 1 and "No data for" not in run.out and "The download stopped early." in run.out, run


@pytest.mark.parametrize("end, rc", [({"status": "success"}, 0), ({"error": "digest mismatch"}, 1)], ids=["good", "bad"])
def test_a_model_that_is_checked_is_not_cancelled_in_the_middle(tool, end, rc):
    """Seen on a new machine: cancelled there, Ollama finished it all the same,
    and the client said that it is not installed."""
    tool.set("runs")
    tool.script.write_text(tool.script.read_text().replace("STANDS_STILL=0.3", "STANDS_STILL=20"))
    size, Model.turn = 2_019_377_376, tool.root / "turn"
    Model.lines = [{"status": "pulling", "total": size, "completed": size}, {"status": "verifying sha256 digest"},
                   {"status": "writing manifest"}, end]
    run = tool.run("model", env={"NETGEN_INSTALL_TURN": str(Model.turn)})
    assert run.rc == rc, run
    # Free while it downloads, held while Ollama checks it, free for the question.
    assert Model.turns == [("verifying sha256 digest", ""), ("writing manifest", "held"), (end.get("status"), "held"),
                           *([("answer", "")] if rc == 0 else [])]
    assert not Model.turn.exists() and left_over(tool) == []


@pytest.mark.parametrize("error, says, tries, firewall", [
    ('pull model manifest: Get "https://registry.ollama.ai/v2/library/llama3.2/manifests/latest": dial tcp '
     '192.0.2.17:443: i/o timeout',
     "pull model manifest: Get registry.ollama.ai: dial tcp 192.0.2.17:443: i/o timeout", 3, True),
    ('max retries exceeded: Get "https://x1.r2.cloudflarestorage.com/a/data?X-Amz-Signature=27\n2c": EOF',
     "max retries exceeded: Get x1.r2.cloudflarestorage.com 2c\": EOF", 3, True),
    ("write /usr/share/ollama/.ollama/models/blobs/x: no space left on device.",
     "write /usr/share/ollama/.ollama/models/blobs/x: no space left on device", 1, False)])
def test_the_message_has_the_reason_of_ollama(tool, error, says, tries, firewall):
    """The user reads it in a message box, where no line stands above"""
    tool.set("runs")
    Model.lines = [{"status": "pulling manifest"}, {"error": error}]
    run = tool.run("model")
    assert run.rc == 1 and run.last.startswith(
        f"MODEL-RESULT failed reason=The language model llama3.2 could not be downloaded: {says}. "), run
    assert len(Model.asked) == tries and ("firewall" in run.last) is firewall and "Amz" not in run.out
    assert "above" not in run.last and left_over(tool) == []


def test_a_model_without_ollama(tool):
    run = tool.run("model")
    assert run.rc == 1 and "Install Ollama first." in run.last, run


def test_a_server_with_an_nvidia_gpu_gets_its_files(tool):
    tool.card("0x10de", kind="0x030200")
    assert tool.run("ollama").rc == 0
    assert (tool.root / "usr/local/lib/ollama/cuda_v13").is_dir()


def test_ollama_again_gets_the_files_for_a_gpu_that_came_later(tool):
    assert tool.run("ollama").rc == 0
    lib = tool.root / "usr/local/lib/ollama"
    assert not (lib / "cuda_v13").exists()
    tool.card("0x10de", kind="0x030200")
    assert "on this server already" in tool.run("ollama").out and not (lib / "cuda_v13").exists()
    run = tool.run("ollama", env={"NETGEN_OLLAMA_AGAIN": "1", "NETGEN_INSTALL_TURN": str(tool.root / "turn")})
    assert run.rc == 0 and run.last == "OLLAMA-RESULT ok reason=", run
    assert "The newest one takes its place, the language models stay." in run.out and (lib / "cuda_v13").is_dir()
    assert "systemctl restart ollama.service" in run.called("systemctl")
    assert not (tool.root / "turn").exists() and left_over(tool) == []


def test_the_proxy_of_the_server_is_used(tool):
    tool.set("proxy", "http://proxy.example:3128/\n")
    run = tool.run("ollama")
    assert run.rc == 0, run
    assert '"HTTPS_PROXY=http://proxy.example:3128/"' in tool.read(UNIT)
    assert "NO_PROXY=localhost,127.0.0.1" in tool.read(UNIT)


def test_the_tools_for_the_download_come_first(tool):
    (tool.bin / "zstd").rename(tool.state / "zstd")
    (tool.state / "tools/zstd").mkdir()
    (tool.state / "zstd").rename(tool.state / "tools/zstd/zstd")
    run = tool.run("ollama")
    assert run.rc == 0, run
    install = run.called("apt-get install")
    assert len(install) == 1 and install[0].endswith(" zstd")
    assert "--no-remove" in install[0]


def test_ollama_that_is_here_stays_as_it_is(tool):
    tool._tool(tool.root / "usr/local/bin/ollama", "")
    tool.set("runs")
    run = tool.run("ollama")
    assert run.rc == 0 and run.last == "OLLAMA-RESULT ok reason=", run
    assert "already" in run.out and not any(
        "releases" in c for c in run.called("curl"))
    assert not (tool.root / UNIT).exists()


@pytest.mark.parametrize("rc", ["7", "28"])
@pytest.mark.parametrize("here", [False, True])
def test_ollama_uses_ipv4_where_ipv6_leads_nowhere(tool, rc, here):
    """Seen on a lab server with an IPv6 address and no way out: the model
    stood at 0 % for ever."""
    tool.set("ipv6", rc)
    if here:            # also for an Ollama that a failed install left
        tool._tool(tool.root / "usr/local/bin/ollama", "")
        tool.set("runs")
    else:
        assert tool.run("ollama").rc == 0
    before = len(tool.run("package", "nothing").called("systemctl"))
    run = tool.run("model")
    assert run.rc == 0 and run.last == "MODEL-RESULT ok reason=", run
    assert "\nRestrictAddressFamilies=AF_UNIX AF_INET AF_NETLINK\n" in tool.read(IPV4)
    assert "no way out over IPv6. Ollama will use IPv4 only" in run.out
    calls = run.called("systemctl")[before:]
    assert calls.index("systemctl daemon-reload") < calls.index(
        "systemctl restart ollama.service")
    # The next time everything is as it should be.
    again = tool.run("model")
    assert again.rc == 0 and "systemctl restart ollama.service" not in (
        again.called("systemctl")[before + len(calls):] or [])


@pytest.mark.parametrize("change", [
    lambda t: None,                                     # IPv6 works
    lambda t: t.set("ipv6", "6"),                       # no IPv6 at all
    lambda t: (t.set("ipv6", "28"), t.set("no_ipv4")),  # no internet
    lambda t: (t.set("ipv6", "28"), t.set("proxy", "http://proxy.example:3128/\n")),
    lambda t: (t.set("ipv6", "28"), t.set("listens", "OLLAMA_HOST=[::]")),
])
def test_otherwise_ollama_keeps_ipv6(tool, change):
    change(tool)
    assert tool.run("ollama").rc == 0
    run = tool.run("model")
    assert run.rc == 0, run
    assert not (tool.root / IPV4).exists()
    assert "systemctl restart ollama.service" not in run.called("systemctl")


def test_an_ollama_that_needs_ipv6_runs_as_before(tool, monkeypatch):
    tool.set("ipv6", "28")
    tool.set("needs_ipv6")
    assert tool.run("ollama").rc == 0
    run = tool.run("model")
    assert run.rc == 0 and run.last == "MODEL-RESULT ok reason=", run
    assert not (tool.root / IPV4).exists() and "it runs as before" in run.out


@pytest.mark.parametrize("break_it, why", [
    (lambda t: t.set("no_github"), "GitHub does not say"),
    (lambda t: t.set("breaks"), "could not be downloaded from github.com: Recv failure."),
    (lambda t: t.set("sums"), "The checksum of Ollama could not be"),
    (lambda t: _archive(t, {"bin/ollama": "x"}, good_sum=False),
     "is damaged: its checksum is wrong"),
    (lambda t: _archive(t, {"other": "x"}), "has other files than"),
    (lambda t: t.set("archive", "no tar") or t.set(
        "sums", hashlib.sha256(b"no tar").hexdigest()
        + "  ./ollama-linux-amd64.tar.zst\n"), "could not be unpacked"),
    (lambda t: t.set("dies"), "does not answer"),
])
def test_ollama_says_why_it_failed(tool, break_it, why):
    break_it(tool)
    run = tool.run("ollama")
    assert run.rc == 1 and run.last.startswith("OLLAMA-RESULT failed reason="), run
    assert why in run.last, run
    assert left_over(tool) == []
    if why != "does not answer":
        assert not (tool.root / "usr/local/bin/ollama").exists()


@pytest.mark.parametrize("answer, why", [
    ((500, {"error": "model requires more system memory (3.5 GiB) than is available (1.2 GiB)"}),
     "model requires more system memory (3.5 GiB) than is available (1.2 GiB)"),
    ((200, {"response": ""}), "the answer was empty"),
])
def test_a_model_that_does_not_answer_is_told(tool, answer, why):
    Model.answer = answer
    tool.set("runs")
    run = tool.run("model")
    assert run.rc == 0 and "It answers." not in run.out, run
    assert run.last.startswith("MODEL-RESULT ok reason=Ollama and llama3.2 are installed, but it did not "
                               f"answer a question: {why}. Try it in"), run


@pytest.mark.parametrize("lines, why", [
    ([{"error": "pull model manifest: no route"}], "no route"),
    ([{"status": "pulling", "total": 10, "completed": 5}], "stopped early"),
])
def test_a_model_that_does_not_come_says_why(tool, lines, why):
    Model.lines = lines
    tool.set("runs")
    run = tool.run("model")
    assert run.rc == 1 and why in run.out, run
    assert run.last.startswith("MODEL-RESULT failed reason=The language model llama3.2 could not"), run


def test_docker_on_a_fresh_server(tool):
    run = tool.run("docker", "--auto")
    assert run.rc == 0 and run.last == "DOCKER-RESULT ok reason=", run
    install = run.called("apt-get install")
    assert len(install) == 1 and "--no-remove" in install[0]
    assert "docker.io ca-certificates" in install[0]
    assert "Docker 28.2.2 answers." in run.out


def test_docker_next_to_the_containerd_of_a_cluster(tool):
    tool.set("docker_packages", "docker-ce docker-ce-cli containerd.io=2.4.3\n")
    (tool.state / "tools/docker.io").rename(tool.state / "tools/docker-ce")
    certificates = tool.root / "etc/ssl/certs/ca-certificates.crt"
    certificates.parent.mkdir(parents=True)
    certificates.write_text("they are here")
    run = tool.run("docker")
    assert run.rc == 0, run
    assert run.called("apt-get install")[0].endswith(
        " docker-ce docker-ce-cli containerd.io=2.4.3")


def test_docker_after_an_earlier_one_was_removed(tool):
    """Seen on Ubuntu 24.04: the old socket is still there and does not work"""
    tool.set("old_socket")
    run = tool.run("docker")
    assert run.rc == 0 and "Docker 28.2.2 answers." in run.out, run
    done = run.called("systemctl")
    assert done.index("systemctl stop docker.service docker.socket") < done.index("systemctl start docker.socket")
    # One that runs is never stopped.
    again = tool.run("docker")
    assert again.rc == 0 and len([c for c in again.called("systemctl") if " stop " in c]) == 1


def test_docker_that_is_here_is_only_started(tool):
    shutil.copy(tool.state / "tools/docker.io/docker", tool.bin / "docker")
    run = tool.run("docker")
    assert run.rc == 0 and not run.called("apt-get"), run


@pytest.mark.parametrize("break_it, why", [
    (lambda t: (t.state / "unavailable/docker.io").write_text(""),
     "Unable to locate package docker.io"),
    (lambda t: t.set("dies"), "Docker is installed, but it does not answer: Error: something is in the way. More is"),
    (lambda t: (t.bin / "apt-get").unlink(), "only on Ubuntu and Debian"),
])
def test_docker_says_why_it_failed(tool, break_it, why):
    break_it(tool)
    run = tool.run("docker")
    assert run.rc == 1 and why in run.last, run
    assert run.last.startswith("DOCKER-RESULT failed reason=")


# ─── one package ─────────────────────────────────────────────────────────────

def test_one_package(tool):
    run = tool.run("package", "ethtool")
    assert run.rc == 0 and run.last == "PACKAGE-RESULT ok reason=", run
    assert (tool.state / "installed/ethtool").exists()
    for words in (("package",), ("package", "-y"), ("package", "a; b"),
                  ("package", "ethtool", "vim"), ("package", "../x")):
        run = tool.run(*words)
        assert run.rc == 2 and run.last.startswith("Usage:"), run


def test_the_reason_of_the_package_itself(tool):
    """The page showed the end of the output: "Sub-process /usr/bin/dpkg
    returned an error code (1)"."""
    tool._tool(tool.bin / "apt-get", """
[ "$1" = install ] || exit 0
cat <<'END'
Setting up dnsmasq-base (2.92-1ubuntu0.5)…
useradd: failure while writing changes to /etc/shadow
dpkg: error processing package dnsmasq-base (--configure):
 old dnsmasq-base package postinst maintainer script subprocess failed with exit status 1
dpkg: error processing package dnsmasq (--configure):
E: Sub-process /usr/bin/dpkg returned an error code (1)
END
exit 100""")
    run = tool.run("package", "dnsmasq")
    assert run.rc == 1 and run.last == (
        "PACKAGE-RESULT failed reason=The package system could not install "
        "dnsmasq: dnsmasq-base could not be set up: useradd: failure while "
        "writing changes to /etc/shadow"), run


def test_docker_waits_for_another_install(tool):
    tool.set("lock", "/var/cache/apt/archives/lock")
    tool.set("lock_count", "3")
    run = tool.run("docker")
    assert run.rc == 0 and run.last == "DOCKER-RESULT ok reason=", run
    assert run.out.count("Waiting for it to finish") == 3


def test_docker_does_not_wait_for_ever(tool):
    tool.set("lock_count", "1000000")
    run = tool.run("docker", env={"APT_LOCK_WAIT": "0"})
    assert run.rc == 1 and run.last == (
        "DOCKER-RESULT failed reason=Another program kept the package system "
        "of this server busy for 0 minutes. Try again when it has finished."), run


def test_the_script_is_for_root_and_knows_only_two_tools(tool):
    run = tool.run("docker", env={"FAKE_UID": "1000"})
    assert run.rc == 1 and "must be run as root" in run.last
    for words in ((), ("vim",), ("docker", "--force"), ("--help",)):
        run = tool.run(*words)
        assert run.rc == 2 and run.last.startswith("Usage:"), run


# ─── telemetry ───────────────────────────────────────────────────────────────

@pytest.fixture
def telemetry(tool):
    """Two archives and netgen's own part of the work. `.sums` can be wrong,
    `start` and `prepare` fail with the words of a file of that name."""
    where = {"telegraf": "telegraf-1.41.0/usr/bin/telegraf",
             "prometheus": "prometheus-3.17.0/prometheus"}
    lines = []
    for name, inside in where.items():
        with tarfile.open(tool.state / f"{name}.tar.gz", "w:gz") as tar:
            for path, text in ((inside, f"#!/bin/sh\necho {name} version 1.2.3\n"),
                               (f"{name}-x/LICENSE", "x")):
                info = tarfile.TarInfo(path)
                info.size, info.mode = len(text), 0o755
                tar.addfile(info, io.BytesIO(text.encode()))
        digest = hashlib.sha256((tool.state / f"{name}.tar.gz").read_bytes()).hexdigest()
        lines.append(f"{name} {name}.tar.gz https://example/{name}.tar.gz {digest}")
    tool.set("programs", "\n".join(lines) + "\n")
    tool._tool(tool.bin / "curl", """
file=""; for a; do [ "$prev" = -o ] && file="$a"; prev="$a"; done
[ -e "$STATE/no_internet" ] && { echo "curl: (6) Could not resolve host" >&2; exit 6; }
case "$*" in *fsSIL*) printf 'HTTP/2 200\\r\\ncontent-length: 500\\r\\n'; exit 0;; esac
for a; do case "$a" in https://example/*) cp "$STATE/${a##*/}" "$file"; exit 0;; esac; done
exit 22""")
    tool._tool(tool.bin / "netgen-python", """
[ "$1 $2" = "-m utils.telemetry" ] || exit 9
case "$3" in
  files) cat "$STATE/programs";;
  prepare) [ -e "$STATE/prepare" ] && { cat "$STATE/prepare" >&2; exit 1; }; cat "$STATE/port" 2>/dev/null || echo 9090;;
  restart) [ -e "$STATE/start" ] && { cat "$STATE/start"; exit 1; }; [ -e "$STATE/ran" ] && echo running || echo stopped;;
esac""")
    run = tool.run
    tool.run = lambda *a: run(*a, env={"NETGEN_PYTHON": str(tool.bin / "netgen-python"),
                                       "NETGEN_HOME": str(tool.root)})
    return tool


def _installed(tool):
    folder = tool.root / "opt/netgen-telemetry"
    return sorted(p.name for p in folder.rglob("*") if p.is_file()) if folder.exists() else []


def test_telemetry_on_a_fresh_server(telemetry):
    run = telemetry.run("telemetry", "--auto")
    assert run.rc == 0 and run.last == "TELEMETRY-RESULT ok reason=", run
    assert _installed(telemetry) == ["prometheus", "telegraf", "versions.json"]
    assert json.loads(telemetry.read("opt/netgen-telemetry/versions.json")) == {
        "telegraf": "1.2.3", "prometheus": "1.2.3"}
    assert left_over(telemetry) == []
    assert "Nothing runs until you start it" in run.out and "run again" not in run.out
    # Again, over the ones that are there and run
    telemetry.set("ran")
    run = telemetry.run("telemetry")
    assert run.rc == 0 and "Telegraf and Prometheus run again." in run.out


def test_telemetry_without_internet_from_what_the_client_brought(telemetry):
    telemetry.set("no_internet")
    run = telemetry.run("telemetry")
    assert run.rc == 1 and "install telemetry from the client" in run.last, run
    brought = telemetry.root / "var/tmp/netgen-telemetry-files"
    brought.mkdir()
    for name in ("telegraf", "prometheus"):
        shutil.copy(telemetry.state / f"{name}.tar.gz", brought)
    run = telemetry.run("telemetry")
    assert run.rc == 0 and "was brought by the client" in run.out, run
    assert _installed(telemetry) == ["prometheus", "telegraf", "versions.json"]
    assert left_over(telemetry) == []


@pytest.mark.parametrize("break_it, why, there", [
    (lambda t: t.set("programs", t.state.joinpath("programs").read_text().replace(" https", "0 https")
                     .replace("tar.gz0", "tar.gz")[:-4] + "0000\n"), "checksum is wrong", False),
    (lambda t: t.set("programs", ""), "no telemetry for this processor", False),
    (lambda t: t.set("prepare", "useradd: cannot lock /etc/passwd"), "could not be written", True),
    (lambda t: t.set("start", "bind: address already in use"),
     "does not run: bind: address already in use", True),
])
def test_telemetry_says_why_it_failed(telemetry, break_it, why, there):
    break_it(telemetry)
    run = telemetry.run("telemetry")
    assert run.rc == 1 and why in run.last, run
    assert run.last.startswith("TELEMETRY-RESULT failed reason=")
    assert bool(_installed(telemetry)) == there and left_over(telemetry) == []


def test_telemetry_on_another_port(telemetry):
    telemetry.set("port", "9091\n")
    run = telemetry.run("telemetry")
    assert run.last == ("TELEMETRY-RESULT ok reason=Port 9090 is used by another program here, "
                        "so queries go to port 9091."), run
