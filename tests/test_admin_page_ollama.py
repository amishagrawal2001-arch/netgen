"""The Netgen AI (Ollama) card of the console: whether it is well, which model
answers and which is loaded, GPU or CPU, and to change, load, install one."""
import json

import pytest

from tests._admin_page import health, run_page
from utils import ollama_models as om

GB = 10 ** 9
L40S = {"name": "NVIDIA L40S", "total": 48 * GB, "used": 3.5 * GB, "busy": 12, "driver": "595.71.05"}
READY = {
    "installed": True, "running": True, "version": "0.40.26", "here": True, "address": "http://127.0.0.1:11434",
    "service": {"state": "active", "restarts": 0, "since": 7200, "folder": ""},
    "disk": {"folder": "/usr/share/ollama/.ollama/models", "free": 86 * GB, "total": 468 * GB},
    "active": "llama3.2:latest", "chosen": "",
    "models": [
        {"name": "llama3.2:latest", "size": 2.02 * GB, "chat": True, "parameters": "3.2B", "quantization": "Q4_K_M",
         "active": True, "loaded": True},
        {"name": "qwen3:8b", "size": 5.2 * GB, "chat": True, "parameters": "8.2B", "quantization": "Q4_K_M",
         "active": False, "loaded": False},
        {"name": "nomic-embed-text:latest", "size": .27 * GB, "chat": False, "parameters": "137M",
         "quantization": "F16", "active": False, "loaded": False}],
    "loaded": [{"name": "llama3.2:latest", "size": 3.4 * GB, "on": "gpu", "gpu_percent": 100,
                "text": "It runs on the GPU (NVIDIA L40S).", "until": 1500, "context": 8192}],
    "loading": "", "load_error": "",
    "hardware": {"gpus": [L40S], "gpu_files": True, "memory": 490 * GB, "processors": 96, "used_processors": 16,
                 "gpu_without_driver": False},
    "offers": [{"name": n, "size": s, "about": a, "fits": om.fits(s, [L40S], 490 * GB)} for n, s, a in om.OFFERS[2:]],
    "state": "ready", "text": "Ollama runs, and llama3.2 answers in Netgen AI.",
    "works_on": "It runs on the GPU (NVIDIA L40S)."}
BARE = {**READY, "installed": False, "running": False, "version": "", "service": {}, "active": "", "models": [],
        "loaded": [], "state": "not_installed", "works_on": "",
        "text": "Ollama answers in Netgen AI without a cloud service. It is not on this server yet."}
CPU = {**READY, "hardware": {**READY["hardware"], "gpus": [], "gpu_files": False},
       "works_on": "This server has no NVIDIA GPU, so the CPU does the work."}
DONE = {"json": {"model": "x", "text": "done."}}


def card(test, state=READY, health_answer=None, **extra):
    return run_page(test, health_answer=health_answer, extra={"GET /api/ai/ollama": {"json": state}, **extra})



def test_how_it_is():
    out = card("""return ['#p-oll', '#oll-text', '#oll-service', '#oll-active', '#oll-loaded', '#oll-works', '#oll-gpus',
                          '#oll-cpu', '#oll-disk', '#oll-models'].map(id => t.text(id));""")
    assert out[0] == "Ready" and out[1] == READY["text"]
    assert out[2].startswith("Running, version 0.40.26") and "2 h" in out[2]
    assert out[3] == "llama3.2 chosen by netgen"
    assert out[4].startswith("llama3.2: 3.4 GB on the GPU") and "25 min" in out[4]
    assert out[5] == "It runs on the GPU (NVIDIA L40S)."
    assert out[6] == "NVIDIA L40S: 3.5 GB of 48 GB used, 12% busy driver 595.71.05"
    assert "at most 16 processors of 96" in out[7] and "490 GB" in out[7]
    assert out[8] == "7.5 GB of models, 86 GB free in /usr/share/ollama/.ollama/models"
    for word in ("Active", "Loaded", "8.2B parameters, Q4_K_M", "Cannot answer questions", "On the disk"):
        assert word in out[9], word


def test_an_older_server_has_no_card():
    assert run_page("return t.$('#card-ollama').hidden;", extra={"GET /api/ai/ollama": {"status": 404, "json": {}}})


def test_before_the_install():
    out = card(f"""const now = [t.text('#p-oll'), t.$('#oll-facts').hidden, t.$('#btn-install-ollama').hidden,
                                 t.text('#btn-install-ollama')];
                   await t.click('#btn-install-ollama'); return [now, t.question()];""", BARE)
    assert out[0] == ["Not installed", True, False, "Install Netgen AI"]
    assert "Install Ollama on this server?" in json.dumps(out[1]) and "language model" in json.dumps(out[1])


@pytest.mark.parametrize("more, button", [(False, False), (True, True)])
def test_a_gpu_that_ollama_has_no_files_for(more, button):
    hardware = {**READY["hardware"], "gpu_files": not more}
    out = card("return [t.$('#btn-install-ollama').hidden, t.text('#btn-install-ollama')];",
               {**READY, "hardware": hardware})
    assert out[0] is not button and (not button or out[1] == "Install Ollama again")


def test_it_does_not_run():
    out = card("""const card = [t.text('#oll-models'), t.text('#oll-disk'), t.$('#oll-new').hidden];
                  await t.click('#btn-oll-restart'); return [t.text('#p-oll'), t.text('#btn-oll-restart'), t.question(),
                  t.posts('/api/ai/ollama/restart').length, card];""",
               {**READY, "running": False, "models": [], "loaded": [], "active": "", "state": "stopped",
                "text": "Ollama does not run."}, **{"POST /api/ai/ollama/restart": DONE})
    assert out[:2] == ["Does not run", "Start"] and not out[2] and out[3] == 1, "to start it asks nothing"
    assert "nobody can say" in out[4][0] and "of models" not in out[4][1] and out[4][2] is True


BUTTON = "t.all('#oll-models button').find(b => b.dataset.oll === '%s' && b.dataset.model === '%s')"


def test_which_buttons_a_model_has():
    out = card("return t.all('#oll-models button').map(b => [b.dataset.model, b.textContent]);")
    has = {}
    for model, text in out:
        has.setdefault(model, []).append(text)
    assert has == {"llama3.2:latest": ["Unload", "Remove"], "qwen3:8b": ["Use", "Load", "Remove"],
                   "nomic-embed-text:latest": ["Remove"]}


def test_use_loads_it_too():
    out = card(f"""await t.click({BUTTON % ('use', 'qwen3:8b')});
                   return ['use', 'load'].map(w => t.posts('/api/ai/ollama/' + w).map(c => c.body));""",
               **{"POST /api/ai/ollama/use": DONE, "POST /api/ai/ollama/load": DONE})
    assert out == [[{"model": "qwen3:8b"}], [{"model": "qwen3:8b"}]]


def test_remove_asks_first():
    out = card(f"""await t.click({BUTTON % ('delete', 'llama3.2:latest')});
                   const asked = t.question(), before = t.posts('/api/ai/ollama/delete').length; await t.click('#ask-ok'); await t.settle();
                   return [asked, before, t.posts('/api/ai/ollama/delete').map(c => c.body)];""",
               **{"POST /api/ai/ollama/delete": DONE})
    text = json.dumps(out[0])
    assert "Remove llama3.2?" in text and "2 GB are deleted" in text and "another model" in text
    assert out[1] == 0 and out[2] == [{"model": "llama3.2:latest"}]


def found(**more):
    return {"json": {"name": "llama3.1:8b", "size": 4.92 * GB, "here": False, "fits": "gpu", "free": 86 * GB,
                     "parameters": "8.0B", "problems": [], "can_start": True, **more}}


INSTALL = """t.$('#oll-offer').value = %s; if (%s) { t.$('#oll-name').value = %s; }
             t.$('#oll-new').dispatch('submit'); await t.settle();"""


def install(name, other=""):
    return INSTALL % (json.dumps(name), json.dumps(bool(other)), json.dumps(other))


LOOK, JOB = "GET /api/ai/ollama/look_up", "POST /api/admin/install_tool/model"
LOG = "GET /api/admin/install_tool/model/log"


def test_another_model():
    out = card(install("llama3.1:8b") + f"""
        const asked = t.question(); await t.click('#ask-ok'); await t.settle();
        return [asked, t.posts('/api/admin/install_tool/model').map(c => c.body), t.text('#oll-comes')];""", **{
            LOOK: found(), JOB: {"json": {"started": True, "log_path": "/tmp/x"}},
            LOG: {"json": {"running": True, "model": "llama3.1:8b", "can_cancel": True, "log": "Part 1\n"
                           "[INFO] Downloading llama3.1:8b...\n[INFO]   0% of 4921 MB\n[INFO]   35% of 4921 MB\n"}}})
    text = json.dumps(out[0])
    for word in ("Install llama3.1:8b?", "4.9 GB", "81 GB of the disk stay free", "fits into the memory of the GPU",
                 "Until then llama3.2 answers"):
        assert word in text, word
    assert out[1] == [{"model": "llama3.1:8b", "use": True}]
    assert out[2].startswith("llama3.1:8b is being downloaded: 35%.")


@pytest.mark.parametrize("answer, says", [
    ({"status": 400, "json": {"error": "There is no model nosuch at ollama.com."}}, "There is no model nosuch"),
    (found(here=True), "is on this server already"),
    (found(problems=[{"level": "stop", "text": "The disk is full."}], can_start=False), "The disk is full.")])
def test_one_that_can_not_be_installed(answer, says):
    out = card(install("?", "nosuch") + "return [t.question(), t.toasts().join(' '), t.posts('/api/admin/install_tool/model').length];",
               **{LOOK + "?model=nosuch": answer})
    assert not out[0] and says in out[1] and out[2] == 0


def test_the_field_for_any_name():
    out = card("""const before = t.$('#oll-name').hidden; t.$('#oll-offer').value = '?';
                  t.$('#oll-offer').dispatch('change'); return [before, t.$('#oll-name').hidden];""")
    assert out == [True, False]


def test_what_a_model_is_called_is_not_run():
    name = "<img src=x onerror=1>"
    out = card("return [t.$('#oll-models').innerHTML, t.$('#oll-active').innerHTML].join(' ');", {
        **READY, "active": name, "models": [{**READY["models"][0], "name": name}]})
    assert "<img" not in out and "&lt;img" in out


def test_other_installs_do_not_wait_for_a_model():
    out = card("return t.$('#btn-oll-install').disabled;", health_answer=health(
        install_running=True, busy={"kind": "dpdk", "text": "A DPDK install is running", "since": ""}))
    assert out is True


# ─── a model of one's own: "also allow user to load custom model" ────────────

FILE = """const parts = [], file = { name: 'My Model v2.Q4_K_M.gguf', size: 40, slice: (a, b) => ({
              from: a, to: Math.min(b, 40), text: async () => %s, arrayBuffer: async () => { if (%s) throw new Error('gone'); } }) };
          t.$('#oll-offer').value = '@file'; t.$('#oll-offer').dispatch('change');
          t.$('#oll-file').files = [file]; t.$('#oll-file').dispatch('change');
          const named = t.$('#oll-name').value, sent = () => t.calls.filter(c => c.path.includes('/upload/ab?at='))
              .map(c => [c.path.split('=')[1], c.body.from, c.body.to]);
          t.$('#oll-new').dispatch('submit'); await t.settle();"""
BEGIN, PIECE, AT = ("POST /api/ai/ollama/upload", "POST /api/ai/ollama/upload/ab", "GET /api/ai/ollama/look_at")
OWN = {"name": "my-model-v2.q4_k_m:latest", "file": "/data/x.gguf", "size": 40 * GB, "here": False, "fits": "gpu",
       "free": 86 * GB, "parameters": "3.1B", "architecture": "qwen2", "quantization": "Q4_K_M", "problems": [],
       "can_start": True}
RUNS = {JOB: {"json": {"started": True}}, LOG: {"json": {
    "running": True, "model": "my-model", "own": True, "can_cancel": True, "log": "[INFO]   35% of 4921 MB\n"}}}


def own_file(test, begins=True, gone="false", first="'GGUF'", **answers):
    return card(FILE % (first, gone) + test, **{
        BEGIN: {"json": {"id": "ab", "at": 0, "piece": 16}}, AT: {"json": OWN},
        PIECE: [{"json": {"at": n}} for n in (16, 32, 40)], **RUNS, **answers})


def test_a_file_of_this_computer():
    out = own_file("""const asked = t.question(), before = sent(); await t.click('#ask-ok'); await t.settle();
                      return [named, asked, before, sent(), t.posts('/api/admin/install_tool/model').map(c => c.body),
                              t.text('#oll-comes'), t.$('#oll-sends').hidden, t.$('#oll-name').value,
                              t.posts('/api/ai/ollama/upload').map(c => c.body), t.toasts()];""")
    assert out[0] == "my-model-v2.q4_k_m", "a name to begin with"
    for word in ("Install your model as my-model-v2.q4_k_m?", "qwen2, 3.1B parameters, Q4_K_M", "Keep this page open",
                 "fits into the memory of the GPU", "Until then llama3.2 answers"):
        assert word in out[1], word
    assert out[2] == [["0", 0, 16]], "what is in it is known from its first piece"
    assert out[3] == [["0", 0, 16], ["16", 16, 32], ["32", 32, 40]]
    assert out[4] == [{"upload": "ab", "model": "my-model-v2.q4_k_m:latest", "use": True}]
    assert out[5].startswith("my-model is being given to Ollama: 35%.") and out[6] is True and out[7] == ""
    assert out[8] == [{"model": "my-model-v2.q4_k_m", "size": 40}]


DROPPED = "t.calls.filter(c => c.path.endsWith('/upload/ab') && c.body && c.body.cancel).length"


def test_a_file_that_ollama_can_not_use_is_not_sent():
    out = own_file("return [t.question(), t.toasts().join(' '), t.posts('/api/ai/ollama/upload').length];",
                   first="'PK34'")
    assert out[0] == "" and "My Model v2.Q4_K_M.gguf is no GGUF file. Ollama takes" in out[1] and out[2] == 0
    out = own_file(f"return [t.question(), t.toasts().join(' '), sent().length, {DROPPED}];", **{
        AT: {"json": {**OWN, "can_start": False, "problems": [{"level": "stop", "text": "It is only an adapter."}]}}})
    assert out[0] == "" and "It is only an adapter." in out[1] and out[2:] == [1, 1]


def test_no_and_cancel_delete_what_was_sent():
    out = own_file(f"await t.click('#ask-cancel'); await t.settle(); return [sent().length, {DROPPED}, t.$('#oll-sends').hidden];")
    assert out == [1, 1, True]
    out = own_file(f"""await t.click('#ask-ok'); await t.settle(); const says = t.text('#oll-sent');
                       await t.click('#btn-oll-stop'); await t.advance(5000);
                       return [says, sent().length, {DROPPED}, t.$('#oll-sends').hidden, t.toasts().join(' '),
                               t.posts('/api/admin/install_tool/model').length];""", **{
        PIECE: [{"json": {"at": 16}}, {"json": {"at": 32}, "delay": 3000}, {"json": {}}]})
    assert "Looking into" in out[0] or "is being sent" in out[0]
    assert out[1:4] == [2, 1, True] and "Cancelled. The server has deleted what was sent." in out[4] and out[5] == 0


def test_cancel_does_not_wait_for_the_piece():
    """16 MB can take a minute on a slow line."""
    out = own_file(f"""await t.click('#ask-ok'); await t.settle(); await t.click('#btn-oll-stop'); await t.settle();
                       return [{DROPPED}, t.$('#oll-sends').hidden, t.toasts().join(' ')];""", **{
        PIECE: [{"json": {"at": 16}}, "hang", {"json": {}}]})
    assert out[:2] == [1, True] and "Cancelled. The server has deleted what was sent." in out[2]


def test_a_piece_that_gets_lost_comes_again():
    out = own_file("""await t.click('#ask-ok'); await t.settle(); const says = t.text('#oll-sent');
                      await t.advance(9000); return [says, sent(), t.posts('/api/admin/install_tool/model').length];""", **{
        PIECE: [{"json": {"at": 16}}, "down", {"json": {"at": 32}}, {"json": {"at": 40}}]})
    assert out == ["The server does not answer. Trying again…",
                   [["0", 0, 16], ["16", 16, 32], ["16", 16, 32], ["32", 32, 40]], 1]


def test_a_file_that_is_gone_meanwhile():
    out = own_file(f"return [t.toasts().join(' '), {DROPPED}, t.$('#oll-sends').hidden];", gone="true", **{PIECE: "down"})
    assert "can't be read any more" in out[0] and out[1:] == [1, True]


PATH = """t.$('#oll-offer').value = '@path'; t.$('#oll-offer').dispatch('change');
          t.$('#oll-path').value = '/data/Trained X.gguf'; t.$('#oll-path').dispatch('change');
          const named = t.$('#oll-name').value; t.$('#oll-new').dispatch('submit'); await t.settle();"""


def test_a_file_on_the_server():
    out = card(PATH + """const asked = t.question(); await t.click('#ask-ok'); await t.settle();
                  return [named, asked, t.calls.filter(c => c.path.includes('look_at'))[0].path,
                          t.posts('/api/admin/install_tool/model').map(c => c.body)];""", **{
        AT: {"json": {**OWN, "name": "trained-x:latest", "here": True, "problems": [
            {"level": "warn", "text": "The file has no chat template."}]}}, **RUNS})
    assert out[0] == "trained-x"
    for word in ("There is a model trained-x on this server already. This one takes its place.", "no chat template",
                 "/data/x.gguf", "Replace it", "The file stays as it is"):
        assert word in out[1], word
    assert out[2].endswith("look_at?file=%2Fdata%2FTrained+X.gguf&model=trained-x")
    assert out[3] == [{"file": "/data/Trained X.gguf", "model": "trained-x:latest", "use": True}]


HERE = "GET /api/ai/ollama/on_this_server"
MODELS = {"complete": True, "models": [
    {"path": "/root/runs/First Try/checkpoint-200/merged", "file": False, "about": "qwen2, 7.6B parameters",
     "whole": 15.2 * GB, "size": 8.1 * GB, "reason": ""},
    {"path": "/data/x.gguf", "file": True, "about": "llama, Q8_0", "whole": 3 * GB, "size": 3 * GB, "reason": ""},
    {"path": "/data/<b>lora", "file": False, "about": "adapter", "whole": 0, "size": 0, "reason": "It is only an adapter."}]}
PICK = "t.$('#oll-offer').value = '@path'; t.$('#oll-offer').dispatch('change');"
CHOOSE = """await t.click(t.all('#oll-here button[data-here]')[0]);"""


def test_the_models_of_the_server_can_be_chosen():
    """Nobody should have to know the path of a model that a training left."""
    out = card(PICK + """const looks = t.text('#oll-here'); await t.settle();
        const first = [t.all('#oll-here tbody tr').length, t.text('#oll-here button[data-here="all"]')];
        await t.click('#oll-here button[data-here="all"]');
        const rows = t.all('#oll-here tbody tr').map(r => r.textContent.replace(/\\s+/g, ' ').trim());
        const buttons = t.all('#oll-here button[data-here]').length, bold = t.all('#oll-here td b').length;""" + CHOOSE + """
        const chosen = [t.$('#oll-path').value, t.$('#oll-name').value];
        t.$('#oll-offer').value = '@file'; t.$('#oll-offer').dispatch('change'); const hidden = t.$('#oll-here').hidden;
        t.$('#oll-offer').value = '@path'; t.$('#oll-offer').dispatch('change'); await t.settle();
        const asked = () => t.calls.filter(c => c.path.endsWith('on_this_server')).length, once = asked();
        await t.click('#oll-here button[data-here="again"]'); await t.settle();
        return [looks, rows, buttons, bold, chosen, hidden, once, asked(), first];""", **{HERE: {"json": MODELS}})
    assert out[0].startswith("Looking for models")
    assert out[1][0].startswith("First Try-200 qwen2, 7.6B parameters") and "/root/runs/First Try/checkpoint-200/merged" in out[1][0]
    assert "15 GB" in out[1][0] and "8.1 GB in Ollama" in out[1][0] and "in Ollama" not in out[1][1]
    assert "It is only an adapter." in out[1][2] and "Not usable" in out[1][2] and "/data/<b>lora" in out[1][2]
    assert out[2:4] == [3, 3], "two to choose, and one to search again"
    assert out[4] == ["/root/runs/First Try/checkpoint-200/merged", "first-try-200"]
    assert out[5:8] == [True, 1, 2], "it is not looked for again by itself"
    assert out[8] == [2, "Show all 3, also 1 that can't be used as they are"], "the usable ones first"


def test_many_models_are_not_all_shown_at_once():
    out = card(PICK + """await t.settle(); const rows = () => t.all('#oll-here tbody tr').length, first = rows();
                         await t.click('#oll-here button[data-here="all"]');
                         return [first, rows(), t.all('#oll-here button[data-here="all"]').length];""",
               **{HERE: {"json": {**MODELS, "models": MODELS["models"] * 4}}})
    assert out == [8, 12, 0]
    out = card(PICK + """await t.settle(); return [t.all('#oll-here tbody tr').length, t.text('#oll-here')];""",
               **{HERE: {"json": {**MODELS, "models": MODELS["models"][2:] * 9}}})
    assert out[0] == 5 and "Show all 9" in out[1] and "It is only an adapter." in out[1], "the reason is to be seen"


def test_a_filter_for_many_models():
    """The versions of a training are called much the same."""
    many = [{**MODELS["models"][0], "path": f"/runs/r{n}-v{n}/adapters", "about": "adapter for Model-4B"} for n in range(20)]
    find = "t.$('#oll-find').value = {!r}; t.$('#oll-find').dispatch('input');"
    out = card(PICK + "const at = [t.$('#oll-find').hidden]; await t.settle(); at.push(t.$('#oll-find').hidden);"
               "const rows = () => t.all('#oll-here tbody tr').length, first = rows();" + find.format("V17 adapter")
               + "const one = rows();" + CHOOSE + "const chosen = t.$('#oll-path').value;" + find.format("v99")
               + """const none = t.text('#oll-here'); t.$('#oll-offer').value = '@file'; t.$('#oll-offer').dispatch('change');
               return [at, first, one, chosen, none, t.$('#oll-find').hidden];""", **{HERE: {"json": {**MODELS, "models": many}}})
    assert out[:4] == [[True, False], 12, 1, "/runs/r17-v17/adapters"] and out[5] is True
    assert out[4].startswith("No model here matches the filter. Is yours not there?")
    few = card(PICK + "await t.settle(); return t.$('#oll-find').hidden;", **{HERE: {"json": MODELS}})
    assert few is True


@pytest.mark.parametrize("answer, says", [
    ({"json": {"models": [], "complete": True}}, "No model was found on the disks of this server. Write the path above"),
    ({"json": {**MODELS, "complete": False}}, "There was no time to look everywhere."),
    ({"status": 500, "json": {"error": "It broke."}}, "It broke."), ("down", "Search again")])
def test_a_search_that_finds_little(answer, says):
    assert says in card(PICK + "await t.settle(); return t.text('#oll-here');", **{HERE: answer})


@pytest.mark.parametrize("path, name", [
    ("/data/My Model/merged/", "my-model"), ("/data/m/config.json", "m"), ("/data/m/model-00001-of-00002.safetensors", "m"),
    ("/root/.cache/huggingface/hub/models--Maker--Model-8B/snapshots/0a1b", "model-8b"), ("/x/final.gguf", "final"),
    ("/runs/a/checkpoint-9", "a-9"), ("/runs/a7/adapters", "a7"), ("/x/y/base_model", "y"), ("/merged", "merged")])
def test_the_name_of_a_folder(path, name):
    assert card(PICK + f"t.$('#oll-path').value = {path!r}; t.$('#oll-path').dispatch('change');"
                "return t.$('#oll-name').value;", **{HERE: {"json": MODELS}}) == name


def test_a_folder_is_converted_first():
    folder = {**OWN, "name": "first-try-200:latest", "file": "/root/runs/first", "whole": 15.2 * GB, "size": 8.1 * GB,
              "quantization": "", "room": "/data", "converter": False}
    log = "═══ Part 1 of 3: Converter ═══\n{}\n═══ Part 2 of 3: Conversion ═══\n[INFO]   35% of 8100 MB\n"
    ask = PICK + "await t.settle();" + CHOOSE + "t.$('#oll-new').dispatch('submit'); await t.settle();"
    out = card(ask + """const asked = t.question(); await t.click('#ask-ok'); await t.settle();
                        return [asked, t.posts('/api/admin/install_tool/model').map(c => c.body), t.text('#oll-comes')];""", **{
        HERE: {"json": MODELS}, AT: {"json": folder}, **RUNS,
        LOG: {"json": {**RUNS[LOG]["json"], "model": "first-try-200", "log": log}}})
    for word in ("/root/runs/first: 15 GB (qwen2, 3.1B parameters).", "with 8 bits for each number: about 8.1 GB",
                 "The folder stays as it is", "300 MB to download", "the converted file is in /data."):
        assert word in out[0], word
    assert out[1] == [{"file": "/root/runs/First Try/checkpoint-200/merged", "model": "first-try-200:latest", "use": True}]
    assert out[2].startswith("first-try-200 is being converted: 35%.")
    asked = card(ask + "return t.question();", **{HERE: {"json": MODELS}, AT: {
        "json": {**folder, "converter": True, "room": "/var/tmp"}}})
    assert "to download" not in asked and "Until Ollama has" not in asked and "adapter" not in asked
    asked = card(ask + "return t.question();", **{HERE: {"json": MODELS}, AT: {
        "json": {**folder, "base": "/hub/<b>base", "whole": 59e6}}})
    for word in ("It is an adapter: what the training added to its model. netgen adds it to the model in /hub/<b>base.",
                 "netgen converts both for Ollama", "Both folders stay as they are."):
        assert word in asked, word


@pytest.mark.parametrize("own, says, no", [
    (True, ["Cancel the install of my-model?", "Your own file or folder on the server stays as it is."], "goes on with it"),
    (False, ["Cancel the download of the language model?", "the next install goes on with it."], "converted")])
def test_what_cancel_does_to_ones_own_model(own, says, no):
    out = card(PATH + "await t.click('#ask-ok'); await t.settle(); await t.click('#btn-cancel-install'); return t.question();", **{
        AT: {"json": OWN}, **RUNS, LOG: {"json": {**RUNS[LOG]["json"], "own": own}}})
    assert all(text in out for text in says) and no not in out


@pytest.mark.parametrize("log, says", [
    ("", "is being prepared."), ("[INFO] Giving /data/m.gguf to Ollama", "is being given to Ollama."),
    ("═══ Part 1 of 3: Converter ═══\n[INFO] Downloading", "waits for the converter, which is being installed."),
    ("═══ Part 2 of 3: Conversion ═══\n[INFO]   95% of 8100 MB\n═══ Part 3 of 3: Ollama ═══\n[INFO] Giving the converted file",
     "is being given to Ollama."),
    ("═══ Part 3 of 3: Ollama ═══\n[INFO]   10% of 8100 MB", "is being given to Ollama: 10%.")])
def test_where_a_folder_is_on_its_way(log, says):
    out = card(PATH + "await t.click('#ask-ok'); await t.settle(); return t.text('#oll-comes');", **{
        HERE: {"json": MODELS}, AT: {"json": OWN}, **RUNS, LOG: {"json": {**RUNS[LOG]["json"], "log": log}}})
    assert out.startswith(f"my-model {says}")


@pytest.mark.parametrize("own, says", [(True, "Install of my-model finished"), (False, "Download of the language model finished")])
def test_what_the_page_says_at_the_end(own, says):
    out = card(PATH + "await t.click('#ask-ok'); await t.settle(); return t.text('#install-status');", **{
        AT: {"json": OWN}, **RUNS, LOG: {"json": {**RUNS[LOG]["json"], "own": own, "running": False, "return_code": 0}}})
    assert out.startswith(says)


def test_a_name_of_another_kind_does_not_stay():
    """It was the address at Hugging Face that a file of one's own got as its name."""
    out = card("""const pick = v => { t.$('#oll-offer').value = v; t.$('#oll-offer').dispatch('change'); return t.$('#oll-name').value; };
                  pick('?'); t.$('#oll-name').value = 'https://huggingface.co/a/b'; const other = pick('@file');
                  t.$('#oll-file').files = [{ name: 'Mine.gguf' }]; t.$('#oll-file').dispatch('change');
                  const mine = t.$('#oll-name').value; t.$('#oll-name').value = 'typed'; t.$('#oll-file').dispatch('change');
                  return [other, mine, t.$('#oll-name').value, pick('?'), pick('@file')];""")
    assert out == ["", "mine", "typed", "", "mine"]


@pytest.mark.parametrize("pick, says", [("@file", "Choose the file of the model first."),
                                        ("@path", "Choose a model of the server first, or write its path")])
def test_own_models_without_a_file_or_a_name(pick, says):
    out = card(f"""t.$('#oll-offer').value = '{pick}'; t.$('#oll-offer').dispatch('change');
                   const seen = ['file', 'path', 'name', 'how'].filter(x => !t.$('#oll-' + x).hidden);
                   t.$('#oll-new').dispatch('submit'); await t.settle(); const one = t.toasts().join(' ');
                   t.$('#oll-path').value = '/data/x.bin'; t.$('#oll-file').files = [{{ name: 'x' }}];
                   t.$('#oll-new').dispatch('submit'); await t.settle();
                   t.$('#oll-offer').value = 'llama3.1:8b'; t.$('#oll-offer').dispatch('change');
                   return [seen, one, t.toasts().join(' '), t.$('#oll-how').hidden, t.$('#oll-name').hidden];""")
    assert out[0] == [pick[1:], "name", "how"] and says in out[1] and "Give the model a name first" in out[2]
    assert out[3:] == [True, True]
