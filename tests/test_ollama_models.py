"""Ollama on the server console. "pls also provide the ollama health status and
model running and active model, on the server console. Also allow user to change /
install / load new model. Also provide the details about Ollama with GPU or CPU
status." The server's part; the card is in test_admin_page_ollama.py."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.admin_console_host import server as console  # noqa: F401
from tests.test_admin_console_guards import post
from tests.test_install_docker_ollama import installs, log_of  # noqa: F401
from utils import ollama_models as om
from utils.ai import model as ai

GB = 10 ** 9
L40S = {"name": "NVIDIA L40S", "total": 48 * GB, "used": 0, "busy": 0, "driver": "595.71"}
LLAMA = {"name": "llama3.2:latest", "size": 2_019_393_189, "capabilities": ["completion", "tools"],
         "details": {"parameter_size": "3.2B", "quantization_level": "Q4_K_M"}}
QWEN = {"name": "qwen3:8b", "size": 5_225_388_164, "details": {"parameter_size": "8.2B"}}
EMBED = {"name": "nomic-embed-text:latest", "size": 274_302_450, "capabilities": ["embedding"]}


class Ollama:
    """What it has, what is loaded, and what it was asked for"""
    def __init__(self):
        self.models, self.loaded, self.asked, self.error, self.wait = [LLAMA, QWEN, EMBED], [], [], "", 0
        me = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, code, body):
                body = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.answer(200, {"/api/version": {"version": "0.40.26"}, "/api/tags": {"models": me.models},
                                  "/api/ps": {"models": me.loaded}}[self.path])

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                me.asked.append((self.command, self.path, body))
                time.sleep(me.wait)
                self.answer(500 if me.error else 200, {"error": me.error} if me.error else {"done": True})
            do_DELETE = do_POST
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


@pytest.fixture
def ollama(monkeypatch, tmp_path):
    """The Ollama of a server with an L40S; its own settings are not read"""
    it = Ollama()
    monkeypatch.setattr(ai, "CHOICE", str(tmp_path / "state/ai-model.json"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OLLAMA_URL", it.url)
    monkeypatch.delenv("LOCAL_LLM_MODEL", raising=False)
    it.cards, it.files, it.unit = [L40S], True, {"state": "active", "restarts": 0, "since": 60, "folder": ""}
    it.on = {"on": "gpu", "gpus": ["NVIDIA L40S"], "text": "It runs on the GPU (NVIDIA L40S)."}
    monkeypatch.setattr(om, "cards", lambda: it.cards)
    monkeypatch.setattr(om, "can_use_a_gpu", lambda: it.files)
    monkeypatch.setattr(om, "service", lambda: it.unit)
    monkeypatch.setattr(om, "free_memory", lambda: 64 * GB)
    monkeypatch.setattr(om, "_folder_of_the_program", lambda: "/usr/local/lib/ollama" if it.unit else "")
    monkeypatch.setattr(ai, "gpu_without_driver", lambda: False)
    monkeypatch.setattr(ai, "runs_on", lambda url, name="", wait=0: it.on)
    monkeypatch.setitem(om._loads, "name", "")
    monkeypatch.setitem(om._loads, "error", "")
    yield it
    it.http.shutdown()


def until(condition, seconds=5):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(.01)
    return condition()


# ─── how it is ───────────────────────────────────────────────────────────────

def test_ready(ollama):
    ollama.loaded = [{"name": "llama3.2:latest", "size": 3 * GB, "size_vram": 3 * GB,
                      "expires_at": time.strftime("%Y-%m-%dT%H:%M:%S.123456789Z", time.gmtime(time.time() + 1800))}]
    now = om.state()
    assert (now["state"], now["version"], now["active"], now["chosen"]) == ("ready", "0.40.26", "llama3.2:latest", "")
    assert now["text"] == "Ollama runs, and llama3.2 answers in Netgen AI."
    assert [(m["name"], m["active"], m["loaded"], m["chat"]) for m in now["models"]] == [
        ("llama3.2:latest", True, True, True), ("nomic-embed-text:latest", False, False, False),
        ("qwen3:8b", False, False, True)]
    here, = now["loaded"]
    assert here["on"] == "gpu" and here["gpu_percent"] == 100 and 1700 < here["until"] <= 1800
    assert now["works_on"] == "It runs on the GPU (NVIDIA L40S)." and now["hardware"]["gpus"] == [L40S]
    assert "llama3.2" not in [o["name"] for o in now["offers"]], "it is here"


@pytest.mark.parametrize("change, state, says", [
    (lambda o: setattr(o, "models", []), "no_model", "no language model yet"),
    (lambda o: setattr(o, "models", [EMBED]), "no_model", "no language model that can answer"),
    (lambda o: o.unit.update(restarts=7), "ready", "ended by itself 7 times"),
])
def test_what_is_not_well(ollama, change, state, says):
    change(ollama)
    now = om.state()
    assert now["state"] == state and says in now["text"]


@pytest.mark.parametrize("unit, why, state, says", [
    ({}, "", "not_installed", "It is not on this server yet."),
    ({"state": "failed"}, "listen tcp 127.0.0.1:11434: bind: address already in use", "stopped",
     "Ollama does not run: listen tcp 127.0.0.1:11434: bind: address already in use."),
    ({"state": "inactive"}, "an old one", "stopped", "Ollama does not run."),
    ({"state": "active"}, "", "stopped", "Ollama runs, but it does not answer."),
    ({"state": "activating"}, "", "starts", "Ollama starts right now."),
])
def test_when_it_does_not_answer(ollama, monkeypatch, unit, why, state, says):
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(om, "why_it_fails", lambda: why)
    ollama.unit = unit
    now = om.state()
    assert (now["state"], now["running"], now["models"], now["active"]) == (state, False, [], "")
    assert says in now["text"]


@pytest.mark.parametrize("cards, files, loaded, on, says", [
    ([], False, None, "", "no NVIDIA GPU, so the CPU"),
    ([L40S], False, None, "", "Ollama was installed without its files for one. Install Ollama again."),
    ([L40S], True, None, "", "The next one works on the GPU"),
    ([L40S], True, 3 * GB, "cpu", "journalctl -u ollama"),
    ([L40S], True, 90 * GB, "both", "too big for the memory of the GPU"),
    ([{**L40S, "used": 40 * GB}], True, 3 * GB, "cpu", "Other programs use the memory of the GPU."),
])
def test_gpu_or_cpu_and_why(ollama, cards, files, loaded, on, says):
    ollama.cards, ollama.files = cards, files
    ollama.on = {"on": on, "gpus": [], "text": "This server has no NVIDIA GPU, so the CPU does the work."
                 if not cards else "It runs on the CPU."}
    if loaded:
        ollama.loaded = [{"name": "llama3.2:latest", "size": loaded, "size_vram": loaded // 3}]
    assert says in om.state()["works_on"]


def test_what_nvidia_smi_and_systemd_say(monkeypatch):
    said = {"nvidia-smi": "NVIDIA L40S, 46068, 1024, 7, 595.71.05\nTesla X, [N/A], [N/A], [N/A], 595\n",
            "systemctl": "LoadState=loaded\nActiveState=active\nSubState=running\nNRestarts=3\n"
                         "ActiveEnterTimestampMonotonic=1000000\n"
                         "Environment=PATH=/bin \"OLLAMA_MODELS=/data/models\" OLLAMA_HOST=127.0.0.1\n"}
    monkeypatch.setattr(om, "_run", lambda *c, **k: said[c[0]])
    one, two = om.cards()
    assert (one["total"], one["used"], one["busy"], one["driver"]) == (46068 << 20, 1024 << 20, 7, "595.71.05")
    assert (two["name"], two["total"], two["used"], two["busy"]) == ("Tesla X", None, None, None)
    unit = om.service()
    assert (unit["state"], unit["restarts"], unit["folder"]) == ("active", 3, "/data/models") and unit["since"] > 0
    said["systemctl"] = "LoadState=not-found\nActiveState=inactive\n"
    assert om.service() == {}


@pytest.mark.parametrize("size, cards, memory, where", [
    (2 * GB, [L40S], 64 * GB, "gpu"), (42 * GB, [L40S], 64 * GB, "both"), (42 * GB, [L40S, L40S], 0, "gpu"),
    (200 * GB, [L40S], 64 * GB, "no"), (2 * GB, [], 8 * GB, "cpu"), (20 * GB, [], 8 * GB, "no"), (2 * GB, [], 0, "")])
def test_where_a_model_fits(size, cards, memory, where):
    assert om.fits(size, cards, memory) == where


# ─── to change it ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("said, name", [
    ("llama3.2", "llama3.2:latest"), (" qwen3:8b ", "qwen3:8b"), ("ollama pull qwen3:8b", "qwen3:8b"),
    ("someone/model:q4_K_M", "someone/model:q4_K_M")])
def test_names(said, name):
    assert om.name_of(said) == name


@pytest.mark.parametrize("said", [
    None, "", 7.5, "a b", "../x", "-x", "x;reboot", "$(x)", "evil.example/a/b", "http://evil.example/x",
    "10.0.0.1:80/a/b", "a:b:c", "x" * 200])
def test_names_that_are_none(said):
    if said == 7.5:
        assert om.name_of(said) == "7.5:latest"      # Ollama says then that there is none
        return
    with pytest.raises(om.Wrong):
        om.name_of(said)


def test_use(ollama):
    assert om.use("qwen3:8b") == "qwen3:8b" == ai.chosen_model()
    now = om.state()
    assert now["active"] == now["chosen"] == "qwen3:8b" and now["models"][0]["name"] == "qwen3:8b"
    # A client can have its own.
    assert ai.settings().ollama_model == "qwen3:8b"
    assert ai.settings({"ollama_model": "llama3.2:latest"}).ollama_model == "llama3.2:latest"
    with pytest.raises(om.Wrong, match="is not on this server"):
        om.use("mistral:7b")
    with pytest.raises(om.Wrong, match="can't answer questions"):
        om.use("nomic-embed-text")
    assert ai.chosen_model() == "qwen3:8b"


def test_load_goes_on_in_the_background(ollama):
    ollama.wait = .3
    om.load("qwen3:8b")
    now = om.state()
    assert now["loading"] == "qwen3:8b" and now["text"] == "qwen3:8b is being loaded."
    with pytest.raises(om.Wrong, match="is being loaded right now"):
        om.load("llama3.2")
    assert until(lambda: not om.state()["loading"]) and om.state()["load_error"] == ""
    how, path, body = ollama.asked[-1]
    # As in a question, else Ollama loads it a second time for that.
    assert (how, path, body["model"], body["keep_alive"]) == ("POST", "/api/generate", "qwen3:8b", "30m")
    assert body["options"] == {"num_ctx": ai.MEMORY, "num_thread": ai.CORES}


def test_one_that_can_not_be_loaded_says_why(ollama):
    ollama.error = "model requires more system memory (70 GiB) than is available (60 GiB)"
    om.load("qwen3:8b")
    assert until(lambda: om.state()["load_error"])
    assert om.state()["load_error"].startswith("qwen3:8b could not be loaded. Ollama says: model requires more")
    ollama.error = ""
    om.load("qwen3:8b")
    assert until(lambda: not om.state()["loading"]) and om.state()["load_error"] == ""


def test_unload_and_delete(ollama):
    om.unload("llama3.2")
    assert ollama.asked[-1][2] == {"model": "llama3.2:latest", "keep_alive": 0, "stream": False}
    om.use("qwen3:8b")
    om.delete("qwen3:8b")
    assert ollama.asked[-1] == ("DELETE", "/api/delete", {"model": "qwen3:8b"})
    assert ai.chosen_model() == "", "netgen chooses again"


# ─── before a new one comes ──────────────────────────────────────────────────

class Store:
    """registry.ollama.ai"""
    size, code, about = 5 * GB, 200, {"model_type": "8.2B"}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, **_):
        self.asked = getattr(self, "asked", []) + [url]
        if self.code == 0:
            raise om.requests.ConnectionError("no way")
        body = self.about if "/blobs/" in url else {"config": {"digest": "sha256:1"}, "layers": [{"size": self.size}]}
        return SimpleNamespace(status_code=self.code, json=lambda: body, raise_for_status=lambda: None)


@pytest.fixture
def store(ollama, monkeypatch):
    it = Store()
    real = om.requests.Session
    monkeypatch.setattr(om, "_ask", lambda url, what, *a, **k: {"models": ollama.models})
    monkeypatch.setattr(om.requests, "Session", lambda: it)
    monkeypatch.setattr(om, "_disk", lambda folder: {"folder": "/models", "free": 50 * GB, "total": 99 * GB})
    yield it
    monkeypatch.setattr(om.requests, "Session", real)


def test_look_up(store):
    said = om.look_up("mistral:7b")
    assert said["name"] == "mistral:7b" and said["size"] == 5 * GB and said["parameters"] == "8.2B"
    assert said["fits"] == "gpu" and said["can_start"] and said["problems"] == [] and not said["here"]
    assert store.asked[0] == "https://registry.ollama.ai/v2/library/mistral/manifests/7b"
    om.look_up("someone/x")
    assert store.asked[2] == "https://registry.ollama.ai/v2/someone/x/manifests/latest"


@pytest.mark.parametrize("change, level, says", [
    ({"size": 49 * GB}, "stop", "It needs 49.0 GB, and 2 GB of the disk stay free. 50.0 GB are free in /models."),
    ({"size": 45 * GB}, "warn", "too big for the memory of the GPU"),
    ({"code": 0}, "warn", "can't look it up at registry.ollama.ai")])
def test_look_up_with_a_problem(store, change, level, says):
    vars(store).update(change)
    said = om.look_up("mistral:7b")
    assert said["can_start"] is (level != "stop")
    assert any(p["level"] == level and says in p["text"] for p in said["problems"]), said


def test_a_model_that_is_none_of_the_store_or_works_elsewhere(store):
    store.code = 404
    with pytest.raises(om.Wrong, match="no model nosuch at ollama.com"):
        om.look_up("nosuch")
    store.code, store.about = 200, {"remote_host": "https://ollama.com:443"}
    with pytest.raises(om.Wrong, match="does its work at ollama.com"):
        om.look_up("gpt-oss:120b-cloud")


# ─── the calls ───────────────────────────────────────────────────────────────

def test_the_calls(installs, ollama):  # noqa: F811
    assert installs.client.get("/api/ai/ollama").get_json()["active"] == "llama3.2:latest"
    r = post(installs, "/api/ai/ollama/use", {"model": "qwen3:8b"})
    assert (r.status_code, r.get_json()) == (200, {"model": "qwen3:8b", "text": "qwen3:8b answers in Netgen AI now."})
    r = post(installs, "/api/ai/ollama/unload", {"model": "llama3.2"})
    assert r.get_json()["text"] == "llama3.2 is not in the memory any more."
    for what, body in (("use", {"model": "nosuch"}), ("load", {}), ("delete", None), ("use", [1])):
        r = post(installs, f"/api/ai/ollama/{what}", body)
        assert r.status_code == 400 and r.get_json()["error"], (what, body)
    r = post(installs, "/api/ai/ollama/reboot", {})
    assert r.status_code == 404 and "only use, load, unload, delete and restart" in r.get_json()["error"]


def found(name="llama3.1:8b", **more):
    return {"name": name, "size": GB, "here": False, "fits": "gpu", "free": 9 * GB, "parameters": "", "problems": [],
            "can_start": True, **more}


@pytest.mark.parametrize("use, code", [(True, 0), (True, 1), (False, 0)])
def test_another_model_is_installed_and_then_used(installs, ollama, monkeypatch, use, code):  # noqa: F811
    monkeypatch.setattr(om, "look_up", lambda said: found())
    monkeypatch.setattr(installs.srv._use_new_model, "__defaults__", (.01,))
    r = post(installs, "/api/admin/install_tool/model", {"model": "llama3.1:8b", "use": use})
    assert r.status_code == 200, r.get_json()
    cmd = installs.host.ran("install_tool.sh")[-1]
    assert "NETGEN_OLLAMA_MODEL=llama3.1:8b" in " ".join(cmd)
    assert log_of(installs, "model")["model"] == "llama3.1:8b"
    time.sleep(.05)
    assert ai.chosen_model() == "", "not before it is here"
    installs.srv._job_states()["model"]["process"].poll = lambda: code
    assert until(lambda: installs.srv._job_states()["model"]["use_model"] is None)
    assert ai.chosen_model() == ("llama3.1:8b" if use and code == 0 else "")


def test_who_sees_the_end_sees_the_new_model(installs, ollama, monkeypatch):  # noqa: F811
    """The console asked in the second before the server had noticed the end,
    and went on showing the model of before as the active one."""
    monkeypatch.setattr(om, "look_up", lambda said: found())
    monkeypatch.setattr(installs.srv._use_new_model, "__defaults__", (30,))
    post(installs, "/api/admin/install_tool/model", {"model": "llama3.1:8b", "use": True})
    assert log_of(installs, "model")["running"] and ai.chosen_model() == ""
    installs.srv._job_states()["model"]["process"].poll = lambda: 0
    assert log_of(installs, "model")["return_code"] == 0
    assert ai.chosen_model() == "llama3.1:8b"
    ai.choose_model("other")        # by hand, after that
    log_of(installs, "model")
    assert ai.chosen_model() == "other"


def test_a_model_of_ones_own_is_not_called_a_download(installs):  # noqa: F811
    text = installs.srv._job_text
    own = {"own_model": True, "model": "my-model:latest"}
    assert text("model", 0, own) == "Install of my-model finished."
    assert text("model", 1, own, "No room.") == "Install of my-model failed: No room."
    assert text("model", 0, {"own_model": False, "model": "x"}).startswith("Download of the language model")


def test_one_that_did_not_answer_is_not_used(installs, ollama, monkeypatch, tmp_path):  # noqa: F811
    """It is here, but Netgen AI goes on with the one that answers."""
    monkeypatch.setattr(installs.srv._use_new_model, "__defaults__", (.01,))
    log = tmp_path / "model.log"
    log.write_text("[!] ...\nMODEL-RESULT ok reason=Ollama and x are installed, but it did not answer a question: no memory.\n")
    state = installs.srv._job_states()["model"]
    state.update(started_at="2026-12-31T10:00:00", finished_at="2026-12-31T10:05:00", return_code=0, log_path=str(log),
                 model="x:latest", use_model="x:latest", process=None)
    installs.srv._use_new_model()
    assert state["use_model"] is None and ai.chosen_model() == ""


def test_it_is_used_also_when_the_server_was_restarted_meanwhile(installs, ollama, monkeypatch):  # noqa: F811
    monkeypatch.setattr(installs.srv._use_new_model, "__defaults__", (.01,))
    state = installs.srv._job_states()["model"]
    state.update(started_at="2026-12-31T10:00:00", finished_at="2026-12-31T10:05:00", return_code=0,
                 model="llama3.1:8b", use_model="llama3.1:8b", process=None)
    installs.srv._install_state_go_on()
    assert until(lambda: state["use_model"] is None) and ai.chosen_model() == "llama3.1:8b"


def test_what_is_not_installed(installs, ollama, monkeypatch):  # noqa: F811
    monkeypatch.setattr(om, "look_up", lambda said: found(can_start=False, problems=[
        {"level": "warn", "text": "Slow."}, {"level": "stop", "text": "The disk is full."}]))
    r = post(installs, "/api/admin/install_tool/model", {"model": "llama3.3:70b"})
    assert (r.status_code, r.get_json()["error"], r.get_json()["code"]) == (409, "The disk is full.", "NOT_READY")
    monkeypatch.undo()
    r = post(installs, "/api/admin/install_tool/model", {"model": "a b; reboot"})
    assert r.status_code == 400 and "as ollama.com shows it" in r.get_json()["error"]
    assert installs.host.ran("install_tool.sh") == []


def test_ollama_again(installs):  # noqa: F811
    post(installs, "/api/admin/install_tool/ollama", {"again": True})
    assert "NETGEN_OLLAMA_AGAIN=1" in " ".join(installs.host.ran("install_tool.sh")[-1])


def test_the_offers():
    """Each with its size, the smallest first; the one that netgen installs is one of them."""
    sizes = [size for _n, size, _a in om.OFFERS]
    assert sizes == sorted(sizes) and "llama3.2" in [n for n, _s, _a in om.OFFERS]
    script = (Path(__file__).parents[1] / "resources/dpdk/install_tool.sh").read_text()
    assert 'MODEL="${NETGEN_OLLAMA_MODEL:-llama3.2}"' in script
