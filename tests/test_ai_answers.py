"""Netgen AI on the server: it answers from what netgen measures, says why when
nobody can answer, never calls something done that was not done, and gives a
cloud AI no name and no address unless the user allows it."""
import ast
import json
import os
import subprocess
import sys

import flask
import pytest

from server import ai_calls
from tests.ai_model_server import PORTS, Model, device, stream
from utils.ai import assistant, checks, facts, guide, model, test_plans

DEVICES = [device("leaf-1"), device("spine-1", up=False, gateway=False)]
STREAMS = [stream("web"), stream("voice", 1000, 910), stream("backup", 500, None)]


@pytest.fixture
def ai(tmp_path, monkeypatch):
    """The calls of Netgen AI in an app of their own"""
    llm = Model()
    monkeypatch.setenv("HOME", str(tmp_path))       # no settings of the one who runs the tests
    monkeypatch.setenv("OLLAMA_URL", llm.url)
    monkeypatch.delenv("LOCAL_LLM_MODEL", raising=False)
    monkeypatch.setattr(ai_calls, "_kept", checks.Kept(str(tmp_path / "c.db"), str(tmp_path / "r.db")))
    monkeypatch.setattr(facts, "bgp_peers", lambda *_a: {})
    app = flask.Flask("netgen")

    class It:
        key = base = ""
        devices, streams = list(DEVICES), list(STREAMS)

        def post(self, call, body=None):
            return app.test_client().post("/" + call, json={} if body is None else body)

        def get(self, call):
            return app.test_client().get("/" + call)
    it = It()
    it.llm = llm
    ai_calls.configure(key=lambda: it.key, base=lambda: it.base, devices=lambda: it.devices,
                       streams=lambda: it.streams, ports=lambda: PORTS, version="1.2.3")
    for name in ("chat", "plan", "plan_as_pytest", "plan_as_document", "plan_from_words", "pytest_from_words",
                 "generate_code", "run_tests", "suggest_checks", "run_checks", "new_check", "discover", "provision",
                 "change_config", "performance", "traffic", "insights", "remedy", "tested_names", "switch_config"):
        app.add_url_rule("/" + name, name, getattr(ai_calls, name), methods=["POST"])
    app.add_url_rule("/troubleshoot", "t", lambda: ai_calls.troubleshoot(lambda *_a: {"root_cause": "a switch"}),
                     methods=["POST"])
    app.add_url_rule("/status", "s", ai_calls.status)
    app.add_url_rule("/protocol/<name>", "p", ai_calls.protocol)
    app.add_url_rule("/check/<test_id>", "c", ai_calls.one_check, methods=["GET", "PUT", "DELETE"])
    app.add_url_rule("/report/<report_id>", "r", ai_calls.report_of)
    app.add_url_rule("/api/traffic/start", "x", lambda: "", methods=["POST"])
    yield it
    llm.close()


# --------------------------------------------------------------- who answers

def test_the_status_says_who_answers_and_what_is_missing(ai):
    said = ai.get("status").get_json()
    assert said["answers"] and said["text"] == "The AI of this server answers, model llama3.2:latest."
    ai.llm.models.clear()
    said = ai.get("status").get_json()
    assert not said["answers"] and "no language model yet" in said["text"]
    said = ai.get("status?ai_mode_preference=cloud").get_json()
    assert not said["answers"] and said["text"] == "A cloud AI is chosen, but there is no API key yet."


@pytest.mark.parametrize("cards, idle, loaded, on, words", [
    (["NVIDIA L40S"], False, 100, "gpu", "It runs on the GPU (NVIDIA L40S)."),
    (["NVIDIA L40S"], False, 40, "both", "A part of it runs on the GPU (NVIDIA L40S), the rest on the CPU."),
    (["NVIDIA L40S"], False, 0, "cpu", "It runs on the CPU, although this server has a GPU (NVIDIA L40S)."),
    (["NVIDIA L40S"], False, None, "", "This server has a GPU (NVIDIA L40S). Whether it is used shows after a question."),
    ([], False, 0, "cpu", "It runs on the CPU."),
    ([], True, 0, "cpu", "It runs on the CPU: the NVIDIA GPU of this server has no driver."),
    ([], False, None, "", "This server has no NVIDIA GPU, so the CPU does the work."),
])
def test_it_says_whether_the_gpu_or_the_cpu_does_it(ai, monkeypatch, cards, idle, loaded, on, words):
    real = os.path.isdir
    monkeypatch.setattr(os.path, "isdir", lambda p: p == "/sys/bus/pci" or real(p))
    monkeypatch.setattr(model, "gpus", lambda: cards)
    monkeypatch.setattr(model, "gpu_without_driver", lambda: idle)
    monkeypatch.setattr(model, "_ollama_on_nvidia", lambda: True)
    if loaded is not None:
        ai.llm.loaded = [{"name": "other:7b", "size": 9, "size_vram": 9},
                         {"name": "llama3.2:latest", "size": 100, "size_vram": loaded}]
    said = ai.get("status").get_json()
    assert (said["local"]["runs_on"]["on"], said["local"]["runs_on"]["text"]) == (on, words)
    assert said["text"] == f"The AI of this server answers, model llama3.2:latest. {words}"
    said = ai.post("chat", {"message": "What is BGP good for in a fabric?"}).get_json()
    assert said["runs_on"]["on"] == on
    assert words in ai.post("chat", {"message": "Do you use the GPU or the CPU?"}).get_json()["response"]


@pytest.mark.parametrize("cards, idle, files, users, on", [
    ([], False, [], None, "cpu"),                           # it has none
    ([], True, ["/dev/dri/renderD128"], None, "cpu"),       # it has one without NVIDIA's driver
    ([], False, ["/dev/dri/renderD128"], None, "both"),     # one of another maker
    ([], False, ["/dev/kfd"], None, "both"),
    (["NVIDIA L40S"], False, [], "", "cpu"),                # nobody uses it
    (["NVIDIA L40S"], False, [], "71\n", "cpu"),            # somebody else uses it
    (["NVIDIA L40S"], False, [], "71\n72\n", "both"),
    (["NVIDIA L40S"], False, [], None, "both")])            # it can't be asked
def test_memory_for_amx_is_not_a_gpu(monkeypatch, tmp_path, cards, idle, files, users, on):
    """Seen on Intel processors with AMX: Ollama says that 70 % of the model is in
    the memory of a GPU, on a server without one"""
    ps = {"models": [{"name": "llama3.2:latest", "size": 2_928_871_996, "size_vram": 2_048_686_817}]}

    class Session:
        def __enter__(self): return self
        def __exit__(self, *_a): return None
        def get(self, *_a, **_k): return type("A", (), {"json": staticmethod(lambda: ps)})

    def ask(cmd, **_k):
        if users is None:
            raise FileNotFoundError(cmd[0])
        return subprocess.CompletedProcess(cmd, 0, users, "")
    lines = {"/proc/71/cmdline": b"python3\0train.py", "/proc/72/cmdline": b"/usr/local/lib/ollama/llama-server\0-m"}
    for path, line in lines.items():
        (tmp_path / path.split("/")[2]).write_bytes(line)
    real, folder = open, os.path.isdir
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: real(
        tmp_path / p.split("/")[2] if p in lines else p, *a, **k))
    monkeypatch.setattr(os.path, "isdir", lambda p: p == "/sys/bus/pci" or folder(p))
    monkeypatch.setattr(model, "_session", lambda _url: Session())
    monkeypatch.setattr(model, "gpus", lambda: cards)
    monkeypatch.setattr(model, "gpu_without_driver", lambda: idle)
    monkeypatch.setattr(model.glob, "glob", lambda p: [f for f in files if f.startswith(p.rstrip("*"))])
    monkeypatch.setattr(model.subprocess, "run", ask)
    said = model.runs_on("http://127.0.0.1:11434")
    assert said["on"] == on and said["gpus"] == cards
    assert ("CPU" in said["text"]) and ("A part of it" in said["text"]) is (on == "both")


def test_the_names_of_the_gpus_come_from_their_driver(tmp_path, monkeypatch):
    for n, name in enumerate(("NVIDIA L40S", "NVIDIA L40S", "NVIDIA H100")):
        (tmp_path / str(n)).mkdir()
        (tmp_path / str(n) / "information").write_text(f"Model: \t\t {name}\nIRQ: 5\n")
    monkeypatch.setattr(model.glob, "glob", lambda _p: [str(tmp_path / str(n) / "information") for n in range(4)])
    assert model.gpus() == ["NVIDIA L40S", "NVIDIA H100"]


def test_without_an_ai_netgen_still_tells_what_it_measures(ai):
    ai.llm.models.clear()
    said = ai.post("chat", {"message": "Why is BGP of spine-1 down?"}).get_json()
    assert not said["answered"] and "192.0.2.254 does not answer" in said["response"]
    assert "Install Netgen AI" in said["response"]
    assert ai.post("generate_code", {"prompt": "add two numbers"}).status_code == 503


def test_the_cloud_ai_and_then_the_one_of_the_server(ai):
    ai.key, ai.base = "made-up-key", ai.llm.url + "/v1"
    said = ai.post("chat", {"message": "What is BGP good for in a fabric?", "ai_mode_preference": "cloud"}).get_json()
    assert said["source"] == "cloud_api" and ai.llm.asked[-1][0] == "/v1/chat/completions"
    ai.llm.refuses = (401, "bad key")
    said = ai.post("chat", {"message": "What is BGP good for in a fabric?", "ai_mode_preference": "cloud"}).get_json()
    assert not said["answered"] and "refused the API key" in said["response"]
    ai.llm.asked.clear()
    ai.llm.refuses = None
    ai.base = "http://127.0.0.1:9/v1"
    said = ai.post("chat", {"message": "What is BGP good for in a fabric?", "ai_mode_preference": "hybrid"}).get_json()
    assert said["source"] == "local_llm" and "can't reach the cloud AI" in said["note"]


@pytest.mark.parametrize("call,body", [
    ("chat", {"message": "Is spine-1 up? Look at all its states."}),
    ("troubleshoot", {"device_id": "spine-1"}),
    ("plan", {"functional_spec": {"requirements": ["BGP is up on all of them"]}})])
def test_a_cloud_ai_gets_no_name_and_no_address_unless_allowed(ai, call, body):
    ai.key, ai.base = "made-up-key", ai.llm.url + "/v1"
    ask = {**body, "ai_mode_preference": "cloud"}
    ai.post(call, ask)
    (path, _asked), sent = ai.llm.asked[-1], ai.llm.sent()
    assert path == "/v1/chat/completions"
    for secret in ("leaf-1", "192.0.2.", "voice", *(() if "spine-1" in str(body) else ("spine-1",))):
        assert secret not in sent, secret
    ai.post(call, {**ask, "cloud_sees_devices": True})
    assert "leaf-1" in ai.llm.sent() or "192.0.2.254" in ai.llm.sent()


@pytest.mark.parametrize("question", ["And what helps against it?", "Write a python script that shows its state"])
def test_what_was_said_before_tells_a_cloud_ai_no_names_either(ai, question):
    ai.key, ai.base = "made-up-key", ai.llm.url + "/v1"
    ai.llm.says = "First look at the switch.\nThen ask 203.0.113.77 again."
    before = ai.post("chat", {"message": "Which devices and streams have problems?", "ai_mode_preference": "local"})
    history = [{"role": "user", "content": "Which devices and streams have problems?"},
               {"role": "assistant", "content": before.get_json()["response"]},
               {"role": "assistant", "content": "- Devices that run (1 of 1): gone-1\nThe port of gone-1 is fine."},
               {"role": "assistant", "content": "A mask is needed.\nAn example is 198.51.100.7/24."}]
    assert "spine-1" in history[1]["content"]
    ai.llm.says = "print('fine')"
    ask = {"message": question, "history": history, "ai_mode_preference": "cloud"}
    ai.post("chat", ask)
    sent = ai.llm.sent()
    for secret in ("spine-1", "203.0.113.77", "voice", "First look at the switch.", "198.51.100.7", "gone-1"):      # gone-1: it is not there any more
        assert secret not in sent, secret
    assert "A mask is needed." in sent and "left out here" in sent
    ai.post("chat", {**ask, "cloud_sees_devices": True})
    assert "spine-1" in ai.llm.sent()


@pytest.mark.parametrize("question, word", [
    ("How do I install Netgen AI on my server?", "Install → Install Netgen AI…"),
    ("Does netgen AI send my device names to the cloud?", "nothing leaves the server"),
    ("Is my data private?", "nothing leaves the server"), ("What data does the cloud see?", "only if you ticked that"),
    ("What are you?", "I can't change anything"), ("Can I use a better model?", "ollama pull NAME"),
    ("Which language model answers me?", "ollama pull NAME"), ("How do I use OpenAI with a key?", "its API key"),
    ("Where do I enter the key for the cloud AI?", "its API key")])
def test_netgen_itself_answers_questions_about_its_ai(ai, question, word):
    said = ai.post("chat", {"message": question}).get_json()
    assert word in said["response"] and "**Now:** only the AI of this server is asked." in said["response"]
    assert "spine-1" not in said["response"] and ai.llm.asked == []
    ai.key, ai.base = "made-up-key", ai.llm.url + "/v1"
    for more, now in (({"ai_mode_preference": "cloud"}, "is asked. It does not get the names"),
                      ({"cloud_sees_devices": True}, "when it does not answer. It gets the names")):
        said = ai.post("chat", {"message": question, **more}).get_json()["response"]
        assert "the cloud AI at 127.0.0.1" in said and now in said


@pytest.mark.parametrize("question", [
    "Why is spine-1 down?", "Which streams lose packets?", "What is wrong here?", "Can you see any problem?",
    "How do I send traffic to a cloud router?", "How do I install DPDK?", "How do I set up a private VLAN?",
    "How do I add a device?", "Can RDMA write to a GPU?", "Which model of switch do I need?", "How do I install netgen on a new server?"])
def test_other_questions_are_not_about_netgen_ai(ai, question):
    ai.post("chat", {"message": question})
    assert guide.itself(question) == "" and ai.llm.asked


def test_the_address_of_ollama_never_comes_from_the_request(ai):
    other = Model()
    ai.post("chat", {"message": "What is a VLAN and what is it good for?", "ollama_url": other.url})
    assert ai.llm.asked and not other.asked
    other.close()


# --------------------------------------------------------------------- chat

def test_the_chat_knows_the_devices_and_what_was_said_before(ai):
    ai.post("chat", {"message": "And what helps?", "history": [
        {"role": "user", "content": "Why is BGP of spine-1 down?"}, {"role": "assistant", "content": "The gateway."}]})
    sent = ai.llm.sent()
    assert "Why is BGP of spine-1 down?" in sent and "192.0.2.254" in sent and "DOES NOT ANSWER" in sent


def test_the_answer_comes_in_pieces(ai):
    ai.llm.says = "Two words."
    answer = ai.post("chat", {"message": "What is a VLAN and what is it good for?", "stream": True})
    lines = [json.loads(line) for line in answer.get_data(as_text=True).splitlines() if line]
    assert "".join(line.get("text", "") for line in lines[:-1]) == "Two words." == lines[-1]["response"]
    assert lines[-1]["done"] and lines[-1]["model"] == "llama3.2:latest"


@pytest.mark.parametrize("body,code", [({}, 400), ({"message": "  "}, 400), ({"message": 5}, 400), ([1], 400)])
def test_a_question_without_words(ai, body, code):
    assert ai.post("chat", body).status_code == code


# ---------------------------------------------------------- troubleshooting

def test_a_diagnosis_needs_no_ai(ai):
    said = ai.post("troubleshoot", {"device_id": "spine-1", "explain": False}).get_json()
    assert said["root_cause"].startswith("The gateway 192.0.2.254 does not answer") and said["solutions"]
    assert not ai.llm.asked
    said = ai.post("troubleshoot", {"device_id": "id-leaf-1", "explain": False}).get_json()
    assert said["diagnosis"] == "No problem found" and said["confidence"] == 0
    answer = ai.post("troubleshoot", {"device_id": "nobody"})
    assert answer.status_code == 404 and "leaf-1, spine-1" in answer.get_json()["error"]


# --------------------------------------------------------------------- code

def test_code_is_checked_and_corrected_once(ai):
    wrong = "```python\nimport sys\nnetgen = Netgen(sys.argv[1])\nnetgen.send_everything()\n```"
    right = "```python\nimport sys\nnetgen = Netgen(sys.argv[1])\nprint(netgen.streams())\n```"
    ai.llm.says = lambda said: right if "send_everything" in said[-1]["content"] else wrong
    said = ai.post("generate_code", {"prompt": "print the streams"}).get_json()
    assert said["problems"] == [] and len(ai.llm.asked) == 2 and "class Netgen" in said["code"]
    ast.parse(said["code"])
    ai.llm.says = wrong
    said = ai.post("generate_code", {"prompt": "print the streams"}).get_json()
    assert said["problems"] == ["Netgen has no .send_everything()."]


@pytest.mark.parametrize("code,word", [
    ("p = getpass('x')", "getpass is used"), ("import nosuchthing", "nosuchthing is not there"),
    ("x = (", "Line 1 is not valid"), ("curl http://x/api/invented", "no call /api/invented")])
def test_what_the_check_finds(code, word):
    found = assistant.check(code, "curl" not in code, lambda _m, path: path != "/api/invented")
    assert word in " ".join(found), found


@pytest.mark.parametrize("code", [
    "def f():\n    global n\n    n = 1\nf()\nprint(n)", "from os import *\nprint(getcwd())",
    "import sys\ntry:\n    Netgen(sys.argv[1]).ports()\nexcept NetgenError as e:\n    print([x for x in str(e)])"])
def test_good_code_is_not_called_wrong(code):
    assert assistant.check(code, True, lambda *_a: True) == []


def test_a_script_for_a_switch_does_not_get_the_class_of_netgen(ai):
    ai.llm.says = "```\ninterface Ethernet1\n```"
    said = ai.post("switch_config", {"vendor": "arista", "requirements": {"interface": "Ethernet1", "mtu": 9000}})
    assert said.get_json()["config"] == "interface Ethernet1\n"
    assert "- mtu: 9000" in ai.llm.sent() and "arista" in ai.llm.sent()


# -------------------------------------------------------------------- plans

SPEC = {"title": "Lab", "requirements": [
    "BGP of leaf-1 is up within 7 seconds", "web loses at most 0.5 % of its packets",
    "5000 packets per second with VLAN 20 from ens1f0 to ens1f1 for 3 seconds arrive",
    "The gateway of leaf-1 answers", "`show version` shows \"ready\"", "The manual is up to date"]}


def test_a_plan_says_for_each_line_how_it_is_tested(ai):
    # The model mixes the order up, and writes less than it should.
    ai.llm.says = {"overview": "All of it.", "test_cases": [
        {"requirement": SPEC["requirements"][1], "name": "Loss of web", "purpose": "p", "steps": ["1. Look"],
         "expected": "0.5 %", "priority": "high"},
        {"requirement": SPEC["requirements"][0], "name": "BGP of the leaf", "purpose": "p", "steps": ["Wait"],
         "expected": "up", "priority": "high"}]}
    plan = ai.post("plan", {"functional_spec": SPEC}).get_json()["test_plan"]
    cases = plan["test_cases"]
    assert len(cases) == 6 and [c["name"] for c in cases[:2]] == ["BGP of the leaf", "Loss of web"]
    assert cases[1]["steps"] == ["Look"] and "7 s" in cases[0]["automation"] and "0.5 %" in cases[1]["automation"]
    assert cases[5]["automation"].startswith("by hand") and "1 needs a person" in plan["summary"]


def test_without_an_ai_the_plan_is_made_from_the_lines(ai):
    ai.llm.models.clear()
    said = ai.post("plan", {"functional_spec": SPEC}).get_json()
    assert said["source"] == "netgen" and said["note"] and len(said["test_plan"]["test_cases"]) == 6
    assert ai.post("plan", {"functional_spec": {"requirements": []}}).status_code == 400


def test_the_script_of_a_plan_runs_and_tells_each_result(ai):
    """In a pytest of its own, against a server that isn't there: every test
    fails or is left out with a reason, none breaks."""
    said = ai.post("pytest_from_words", {"functional_spec": SPEC}).get_json()
    script = said["pytest_script"]
    ast.parse(script)
    assert said["by_hand"] == 1 and 'os.environ.get("SEND") or \'ens1f0\'' in script
    script = script.replace("SERVER = ", 'SERVER = "http://127.0.0.1:9" or ', 1)
    done = ai.post("run_tests", {"pytest_script": script, "test_config": {"timeout": 60}}).get_json()
    assert done["summary"]["total_tests"] == 6 and done["summary"]["skipped"] == 2 and "error" not in done
    assert all(t["message"] for t in done["tests"])


# -------------------------------------------------------------- run of tests

def test_what_a_run_answers(ai):
    script = ("import os, pytest\n"
              "def test_good(device): assert device['device_name'] == 'leaf-1'\n"
              "def test_bad(leaf_1_device): assert 0, 'the link is down'\n"
              "@pytest.mark.skip('later')\ndef test_later(): pass\n"
              "def test_env(): assert os.environ['SEND'] == 'ens9' and 'OPENAI_API_KEY' not in os.environ\n")
    said = ai.post("run_tests", {"pytest_script": script, "device_ids": ["leaf-1"], "test_config": {
        "env": {"SEND": "ens9", "PATH": "/nowhere"}}}).get_json()
    assert said["summary"] == {"total_tests": 4, "passed": 2, "failed": 1, "error": 0, "skipped": 1, "pass_rate": 66.7}
    assert {t["name"].split("[")[0]: t["message"] for t in said["tests"]}["test_bad"] == "the link is down"
    assert said["results"]["id-leaf-1"]["failed"] == 1        # for clients of before


@pytest.mark.parametrize("script,word", [
    ("def test_a(:", "invalid syntax"), ("x = 1", "has no test"), ("import nosuchthing", "nosuchthing")])
def test_a_script_that_can_t_run_says_why(ai, script, word):
    said = ai.post("run_tests", {"pytest_script": script}).get_json()
    assert not said["success"] and word in said["error"], said["error"]


def test_a_script_that_never_ends_is_ended(ai):
    said = ai.post("run_tests", {"pytest_script": "import time\ndef test_a(): time.sleep(60)",
                                 "test_config": {"timeout": 2}}).get_json()
    assert not said["success"] and "after 2 seconds" in said["error"], said


# ------------------------------------------------- quick checks of a device

def test_the_checks_of_a_device(ai):
    known = [c["test_id"] for c in ai.post("suggest_checks", {"device_id": "leaf-1"}).get_json()["suggestions"]]
    assert "bgp_neighbor_status" in known and "ospf_neighbor_status" not in known
    said = ai.post("run_checks", {"device_id": "spine-1", "test_ids": known}).get_json()
    how = {r["test_id"]: r["status"] for r in said["test_results"]}
    assert how == {"ping_test": "failed", "interface_status": "passed", "bgp_neighbor_status": "failed",
                   "packet_loss_test": "skipped"} and said["recommendations"]
    page = ai.get(f"report/{said['report_id']}?format=html").get_data(as_text=True)
    assert "spine-1" in page and "does not answer" in page
    assert ai.get("report/nothing").status_code == 404


def test_a_check_in_own_words(ai):
    new = {"test_id": "v", "name": "voice", "description": "voice loses nothing"}
    assert ai.post("new_check", new).status_code == 200
    assert ai.post("new_check", {"test_id": "v", "name": "again"}).status_code == 409
    said = ai.post("run_checks", {"device_id": "leaf-1", "test_ids": ["v"]}).get_json()
    assert said["failed_tests"] == 1 and "9 %" in said["test_results"][0]["actual_result"]
    assert ai.post("run_checks", {"device_id": "leaf-1", "test_ids": ["none"]}).status_code == 400


# ------------------------------------------------- numbers, and honest noes

def test_numbers_are_measured_or_none(ai):
    said = ai.post("performance").get_json()
    assert said["metrics"]["packet_loss"] == 90 / 2000 and said["metrics"]["average_latency"] is None
    assert {s["name"]: s["loss_percent"] for s in said["streams"]} == {"web": 0, "voice": 9, "backup": None}
    said = ai.get("protocol/bgp").get_json()
    assert said["statistics"]["established"] == 1 and "spine-1" in said["insights"][0]
    assert ai.get("protocol/rip").status_code == 400
    ai.devices, ai.streams = [], []
    said = ai.post("performance").get_json()
    assert said["metrics"]["packet_loss"] is None and "no devices" in said["insights"][0]


@pytest.mark.parametrize("call,code", [("provision", 400), ("change_config", 501), ("remedy", 200)])
def test_nothing_is_called_done_that_was_not_done(ai, call, code):
    answer = ai.post(call, {"device_id": "spine-1", "config": {"a": 1}})
    said = answer.get_json()
    assert answer.status_code == code and not said.get("success") and "not" in str(said).lower()


def test_only_the_network_that_is_named_is_searched(ai):
    for subnet, word in ((None, "required"), ("10.0.0.0/8", "too large"), ("x", "not a network"),
                         ("2001:db8::/64", "too large")):
        answer = ai.post("discover", {"subnet": subnet} if subnet else {})
        assert answer.status_code == 400 and word in answer.get_json()["error"]


# ------------------------------------------------------------------ the parts

@pytest.mark.parametrize("text,kind,values", [
    ("BGP of leaf-1 comes up in 30 s", "neighbor", {"protocol": "bgp", "devices": ["leaf-1"], "seconds": 30}),
    ("10 Gbit/s with 1230 byte packets from ens1f0 to ens1f1", "traffic", {"pps": 1_000_000, "size": 1230}),
    ("send 2 Mpps from ens1f0 to ens1f1", "traffic", {"pps": 2_000_000, "send": "ens1f0", "receive": "ens1f1"}),
    ("ens1f2 has a link", "port", {"ports": ["ens1f2"]}),
    ("voice has no loss", "stream", {"streams": ["voice"], "loss": 0}),
    ("the colour is right", "by hand", {})])
def test_what_a_sentence_means(text, kind, values):
    found = test_plans.check(text, facts.Facts("1", DEVICES, STREAMS, PORTS))
    assert found.kind == kind and {k: found.values.get(k) for k in values} == values, found


def many():
    """A big server: what is wrong must not get lost among what is fine"""
    rows = [device(f"router{n}", up=n not in (17, 63), device_id=f"d{n}", vlan=n, ipv4_address=f"198.18.{n}.2",
                   ipv4_gateway=f"198.18.{n}.1", ipv6_address=f"2001:db8:{n}::2", ospf_state="Established",
                   ospf_established=1, ospf_config={"area_id": "0.0.0.0"}, isis_state="Up", isis_established=1,
                   isis_config={"area_id": "49.0001"}) for n in range(104)]
    streams = [stream(f"flow{n}", received=0 if n == 7 else 1000, status="Running", stream_id=str(n)) for n in range(20)]
    return facts.Facts("1", rows, streams, PORTS)


def test_what_is_wrong_is_not_cut_off_on_a_big_server():
    whole = many().text([], most=20)
    given = assistant._short(whole, 6500)
    assert len(whole) > 7000 >= len(given)
    for word in ("BGP of router17", "BGP of router63", "flow7: nothing arrives", "BGP is DOWN on: router17, router63",
                 "Streams that lost packets: flow7 (100 %)", "104 in all, 104 running"):
        assert word in given, word


@pytest.mark.parametrize("question", ["Summarize this server in three sentences", "Give me an overview"])
def test_an_overview_has_the_numbers_of_netgen(question):
    said = assistant.chat(model.Settings(mode="local", ollama_url="http://127.0.0.1:9"), question, [], many()).text
    for word in ("Devices that run (104 of 104)", "**down** on router17, router63", "Streams that run (20 of 20)",
                 "With loss: flow7 **100 %**", "BGP of router17"):
        assert word in said, word


def test_the_same_problem_of_many_devices_hides_no_other_one():
    state = many()
    for row in state.devices:
        row.update(arp_ipv4_resolved=0, last_arp_check="now")
    said = state.measured("What should I fix first?").split("\n")
    assert len(said) == 3 and "The same problem on router1, router2" in said[0] and "and 95 more" in said[0]
    assert "flow7: nothing arrives" in said[1] and "BGP of router17" in said[2] and "on router63." in said[2]
    assert "flow7: nothing arrives" in state.text([], most=20)


def test_a_few_problems_are_told_one_by_one_and_too_many_are_counted():
    found = [facts.Finding(f"{n} is broken.", [f"Repair {word}."], .5, str(n))
             for n, word in enumerate("abcdef")]
    assert len(facts.lines(found[:4], 4)) == 4
    assert facts.lines(found, 4)[-1] == "- and 2 more problems"


def test_the_guides_answer_how_to_questions():
    found = guide.about("How do I send at line rate with DPDK?")
    assert found[0].guide.startswith("DPDK") and "Step 1" in found[0].text


def test_thoughts_are_no_answer_and_json_is_read():
    assert model._answer("<think>hm</think>Yes.", "m", "local_llm", False).text == "Yes."
    with pytest.raises(model.NoAnswer):
        model._answer("<think>hm", "m", "local_llm", False)
    assert model.json_of(model.Answer('```json\n{"a": 1}\n```', "m", "s")) == {"a": 1}
    with pytest.raises(model.NoAnswer, match="cut off"):
        model.json_of(model.Answer('{"a": ', "m", "s", cut=True))


def test_the_classifier_can_be_trained_without_the_tests_of_numpy(tmp_path, monkeypatch):
    """A server package has no numpy/_core/tests, and scikit-learn wants one
    file of it: the training always failed on an installed server."""
    pytest.importorskip("sklearn")
    from utils.ai.local_ai_engine import LocalAIEngine, _numpy_without_tests
    for name in [n for n in sys.modules if n.startswith("numpy._core.tests")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "numpy._core.tests", None)     # as if it was not there
    _numpy_without_tests()
    monkeypatch.undo()
    engine = LocalAIEngine(str(tmp_path))
    engine._train_troubleshooting_model([{"symptoms": {"error": f"e{i % 2}"}, "root_cause": f"c{i % 2}"}
                                         for i in range(10)])
    assert (tmp_path / "troubleshooting_classifier.pkl").is_file()
