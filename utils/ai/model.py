"""The one way to ask a language model: Ollama on this server, or a cloud AI
with the interface of OpenAI. Who asks gets the text, or a NoAnswer that says
in plain words why there is none and what helps."""
from __future__ import annotations

import glob
import json
import logging
import os
import re
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional

import requests

logger = logging.getLogger(__name__)

OPENAI = "https://api.openai.com/v1"
SETTINGS = "Tools → Netgen AI → Settings"
INSTALL = "Install → Install Netgen AI…"
# Of several models the first of these that is there; else the smallest one.
LOCAL_FIRST = ("llama3.2:latest", "llama3.1:8b", "llama3.3:latest")
CLOUD_FIRST = ("gpt-4o", "gpt-4o-mini", "gpt-4.1", "gpt-4-turbo", "gpt-4",
               "llama-3.3-70b-versatile", "llama-3.1-8b-instant")
# The model runs on the server that sends the traffic: it gets some of the
# cores, not all. With more than 16 it is hardly faster.
CORES = min(16, max(1, (os.cpu_count() or 2) // 2))
MEMORY = 8192           # tokens: what it reads and what it writes
SILENCE = 120           # seconds without a word; a big model is loaded first
LONGEST = 300           # seconds for a whole answer


# Which model of Ollama answers, chosen in the server console.
CHOICE = os.environ.get("NETGEN_AI_MODEL_FILE") or "/var/lib/netgen-server/ai-model.json"


class NoAnswer(Exception):
    """`nobody`: no model is set up that could be asked."""

    def __init__(self, why: str, nobody: bool = False):
        super().__init__(why)
        self.nobody = nobody


class Answer(NamedTuple):
    text: str
    model: str
    source: str         # "local_llm" or "cloud_api"
    note: str = ""      # why the cloud AI did not answer, when Ollama did
    cut: bool = False   # it was longer than it may be


class Settings(NamedTuple):
    mode: str = "hybrid"        # "local", "cloud", "hybrid": the cloud AI first, then Ollama
    key: str = ""
    base: str = ""              # address of the cloud AI, "" is OpenAI
    cloud_model: str = ""       # "" is the first good one that it has
    ollama_url: str = ""
    ollama_model: str = ""


def chosen_model() -> str:
    """The one that was chosen in the server console, "" when none was"""
    try:
        with open(CHOICE, encoding="utf-8") as file:
            return str(json.load(file).get("model") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def choose_model(name: str) -> None:
    """name: "" lets netgen choose again."""
    os.makedirs(os.path.dirname(CHOICE), exist_ok=True)
    with open(f"{CHOICE}.new", "w", encoding="utf-8") as file:
        json.dump({"model": name}, file)
    os.replace(f"{CHOICE}.new", CHOICE)


def settings(asked: Optional[Dict[str, Any]] = None, key: str = "", base: str = "") -> Settings:
    """What the request says (the client sends its own choice), else what is
    set on this server."""
    asked = asked if isinstance(asked, dict) else {}
    here: Dict[str, Any] = {}
    try:
        with open(os.path.expanduser("~/.ostg_ai_settings.json"), encoding="utf-8") as file:
            here = json.load(file)
    except (OSError, ValueError):
        pass
    if not isinstance(here, dict):
        here = {}

    def pick(*names: str) -> str:
        for source in (asked, here):
            for name in names:
                if isinstance(source.get(name), str) and source[name].strip():
                    return source[name].strip()
        return ""
    mode = asked.get("ai_mode_preference")
    return Settings(
        mode=mode if mode in ("local", "cloud", "hybrid") else "hybrid",
        key=key or "", base=(base or "").rstrip("/"),
        cloud_model=pick("agent_model", "cloud_model"),
        # Never from the request: it would make this server ask any address.
        ollama_url=(str(here.get("ollama_url") or "").strip()
                    or os.environ.get("OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/"),
        # A client can choose another one for itself.
        ollama_model=str(asked.get("ollama_model") or "").strip() or chosen_model()
        or pick("ollama_model") or os.environ.get("LOCAL_LLM_MODEL", ""))


# ---------------------------------------------------------------- which models

def _session(address: str) -> requests.Session:
    """Never through the proxy of a company network to this server itself."""
    session = requests.Session()
    if re.match(r"https?://(localhost|127\.|\[::1\])", address):
        session.trust_env = False
    return session


def ollama(url: str) -> Optional[Dict[str, Any]]:
    """{version, models: [names, small ones first]}, None when it doesn't run"""
    try:
        with _session(url) as session:
            version = session.get(f"{url}/api/version", timeout=3).json().get("version", "")
            found = session.get(f"{url}/api/tags", timeout=5).json().get("models") or []
    except (requests.RequestException, ValueError, AttributeError):
        return None
    # Some only turn text into numbers.
    able = [m for m in found if m.get("name") and
            "completion" in (m.get("capabilities") or ["completion"]) and "embed" not in m["name"]]
    return {"version": version,
            "models": [m["name"] for m in sorted(able, key=lambda m: m.get("size") or 0)]}


def gpus() -> List[str]:
    """The NVIDIA GPUs of this server whose driver is loaded, each name once"""
    names = []
    for path in sorted(glob.glob("/proc/driver/nvidia/gpus/*/information")):
        try:
            with open(path, encoding="utf-8", errors="replace") as file:
                name = re.search(r"^Model:\s*(\S.*?)\s*$", file.read(), re.M)
        except OSError:
            continue
        if name and name[1] not in names:
            names.append(name[1])
    return names


def gpu_without_driver() -> bool:
    for path in glob.glob("/sys/bus/pci/devices/*/vendor"):
        try:
            with open(path, encoding="ascii") as vendor, open(f"{path[:-6]}class", encoding="ascii") as kind:
                if vendor.read().strip() == "0x10de" and kind.read().startswith("0x03"):
                    return not gpus()
        except (OSError, ValueError):
            continue
    return False


def _other_gpu() -> bool:
    """Of another maker, with its driver: one that only draws the screen of a server has no such file"""
    return bool(glob.glob("/dev/kfd") or glob.glob("/dev/dri/renderD*"))


def _ollama_on_nvidia() -> bool:
    """Whether one of the programs that NVIDIA's driver names is Ollama's. True when it can't be asked."""
    try:
        said = subprocess.run(["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"],
                              capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return True
    if said.returncode:
        return True
    for pid in re.findall(r"^\d+", said.stdout, re.M):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as file:
                if b"ollama" in file.read():
                    return True
        except OSError:
            continue
    return False


def runs_on(url: str, name: str = "", wait: float = 2) -> Dict[str, Any]:
    """Where the model does its work: {on: "gpu", "cpu", "both" or "", gpus,
    text}. Ollama decides that when it loads the model, so before the first
    question, and half an hour after the last one, it is not known ("").
    name: "" is whichever is loaded."""
    here = bool(re.match(r"https?://(localhost|127\.|\[::1\])", url)) and os.path.isdir("/sys/bus/pci")
    cards = gpus() if here else []
    size = used = 0
    try:
        with _session(url) as session:
            for m in session.get(f"{url}/api/ps", timeout=wait).json().get("models") or []:
                if m.get("name") == name or not (name or size):
                    size, used = int(m.get("size") or 0), int(m.get("size_vram") or 0)
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        pass
    called = f" ({', '.join(cards)})" if cards else ""
    idle = here and not cards and gpu_without_driver()
    other = here and not cards and not idle and _other_gpu()
    # On an Intel processor with AMX, Ollama counts most of the model as memory of
    # a GPU, also on a server that has none.
    if used and here and not (_ollama_on_nvidia() if cards else other):
        used = 0
    if not size:
        text = (f"This server has a GPU{called}. Whether it is used shows after a question." if cards else
                "This server has an NVIDIA GPU without a driver, so the CPU does the work." if idle else
                "Whether the GPU of this server is used shows after a question." if other else
                "This server has no NVIDIA GPU, so the CPU does the work." if here else "")
        return {"on": "", "gpus": cards, "text": text}
    if used >= size:
        on, text = "gpu", f"It runs on the GPU{called}."
    elif used:
        on, text = "both", f"A part of it runs on the GPU{called}, the rest on the CPU."
    else:
        on, text = "cpu", (f"It runs on the CPU, although this server has a GPU{called}." if cards else
                           "It runs on the CPU: the NVIDIA GPU of this server has no driver." if idle else
                           "It runs on the CPU.")
    return {"on": on, "gpus": cards, "text": text}


def _of(models: List[str], wanted: str, first) -> str:
    """The wanted one if it is there, else a good one."""
    if wanted:
        for name in (wanted, f"{wanted}:latest"):
            if name in models:
                return name
    return next((m for m in first if m in models), models[0] if models else "")


_seen: Dict[tuple, tuple] = {}      # (base, key) -> (when, models)


def cloud_models(chosen: Settings) -> List[str]:
    """What the cloud AI offers, [] when it doesn't say. Kept for ten minutes."""
    at = (chosen.base, chosen.key)
    when, models = _seen.get(at, (-9e9, []))
    if time.monotonic() - when < 600:
        return models
    try:
        said = _session(chosen.base or OPENAI).get(
            f"{chosen.base or OPENAI}/models", timeout=8,
            headers={"Authorization": f"Bearer {chosen.key}"})
        models = sorted(m["id"] for m in said.json()["data"]) if said.ok else []
    except (requests.RequestException, ValueError, KeyError, TypeError):
        models = []
    if models:
        _seen.clear()
        _seen[at] = (time.monotonic(), models)
    return models


# ---------------------------------------------------------------- to ask

def ask(chosen: Settings, messages: List[Dict[str, str]], shape: Optional[Dict[str, Any]] = None,
        words: int = 1500, warm: float = 0.3, heard: Optional[Callable[[str], None]] = None,
        cloud: Optional[List[Dict[str, str]]] = None) -> Answer:
    """messages: [{"role": "system" | "user" | "assistant", "content": …}].
    shape: a JSON schema that the answer must have. words: its longest length,
    in tokens. heard(text): each piece as it comes. cloud: the messages for a
    cloud AI, when it may not see everything."""
    if chosen.mode == "cloud" and not chosen.key:
        raise NoAnswer(f"A cloud AI is chosen, but there is no API key yet. Enter it in {SETTINGS}, "
                       f"or choose the AI of the server there.", nobody=True)
    note = ""
    if chosen.key and chosen.mode != "local":
        try:
            return _ask_cloud(chosen, messages if cloud is None else cloud, shape, words, warm, heard)
        except NoAnswer as exc:
            if chosen.mode == "cloud":
                raise
            note = str(exc)
            logger.warning("[AI] the cloud AI did not answer: %s", note)
    try:
        return _ask_ollama(chosen, messages, shape, words, warm, heard)._replace(note=note)
    except NoAnswer as exc:
        if note:        # both were asked
            raise NoAnswer(f"{note} The AI of this server can't answer either: {exc}") from exc
        raise


def _ask_ollama(chosen, messages, shape, words, warm, heard) -> Answer:
    here = ollama(chosen.ollama_url)
    if here is None:
        raise NoAnswer(f"This server has no AI yet, or it doesn't run. Install it: {INSTALL}. "
                       f"Or use a cloud AI: {SETTINGS}.", nobody=True)
    model = _of(here["models"], chosen.ollama_model, LOCAL_FIRST)
    if not model:
        raise NoAnswer(f"The AI of this server has no language model yet. Get one: {INSTALL}.", nobody=True)
    body = {"model": model, "messages": messages, "stream": True, "keep_alive": "30m",
            "options": {"temperature": warm, "num_predict": words, "num_ctx": MEMORY, "num_thread": CORES}}
    if shape:
        body["format"] = shape
    pieces, cut, start = [], False, time.monotonic()
    try:
        with _session(chosen.ollama_url) as session, session.post(
                f"{chosen.ollama_url}/api/chat", json=body, stream=True, timeout=(5, SILENCE)) as said:
            if said.status_code != 200:
                raise NoAnswer(f"The AI of this server refused: {_reason(said)}")
            for line in said.iter_lines():
                if not line:
                    continue
                piece = json.loads(line)
                if piece.get("error"):
                    raise NoAnswer(f"The AI of this server stopped: {piece['error']}")
                text = (piece.get("message") or {}).get("content") or ""
                if text:
                    pieces.append(text)
                    if heard:
                        heard(text)
                cut = piece.get("done_reason") == "length" or cut
                if time.monotonic() - start > LONGEST:
                    cut = True
                    break
    except requests.Timeout:
        raise NoAnswer(f"The AI of this server said nothing for {SILENCE} seconds. The server may be busy, "
                       f"or the model {model} is too big for it.") from None
    except (requests.RequestException, ValueError) as exc:
        logger.warning("[AI] Ollama: %s", exc)
        raise NoAnswer("The AI of this server stopped in the middle of its answer. Ask again.") from exc
    return _answer("".join(pieces), model, "local_llm", cut)


def _ask_cloud(chosen, messages, shape, words, warm, heard) -> Answer:
    base = chosen.base or OPENAI
    host = re.sub(r"^https?://|/.*$", "", base)
    models = cloud_models(chosen)
    # One that was typed can be newer than the list.
    model = chosen.cloud_model or _of(models, "", CLOUD_FIRST) or CLOUD_FIRST[0]
    body: Dict[str, Any] = {"model": model, "messages": messages, "stream": True,
                            "temperature": warm, "max_tokens": words}
    if shape:
        body["response_format"] = {"type": "json_object"}
        body["messages"] = messages + [{"role": "system", "content":
                                        "Answer with JSON only. Its JSON schema: " + json.dumps(shape)}]
    pieces, cut, start = [], False, time.monotonic()
    try:
        with _session(base) as session:
            for _try in range(4):
                said = session.post(f"{base}/chat/completions", json=body, stream=True,
                                    timeout=(10, SILENCE), headers={"Authorization": f"Bearer {chosen.key}"})
                if said.status_code != 400 or not _without(body, _reason(said)):
                    break
            if said.status_code != 200:
                raise NoAnswer(_refusal(said, host, model))
            for line in said.iter_lines():
                if not line.startswith(b"data:") or line[5:].strip() == b"[DONE]":
                    continue
                piece = json.loads(line[5:])
                if piece.get("error"):
                    raise NoAnswer(f"The cloud AI ({host}) stopped: {_words(piece)}")
                choice = (piece.get("choices") or [{}])[0]
                text = (choice.get("delta") or {}).get("content") or ""
                if text:
                    pieces.append(text)
                    if heard:
                        heard(text)
                cut = choice.get("finish_reason") == "length" or cut
                if time.monotonic() - start > LONGEST:
                    cut = True
                    break
    except requests.Timeout:
        raise NoAnswer(f"The cloud AI ({host}) did not answer in time.") from None
    except requests.ConnectionError:
        raise NoAnswer(f"This server can't reach the cloud AI ({host}). Has the server internet?") from None
    except (requests.RequestException, ValueError) as exc:
        logger.warning("[AI] cloud: %s", exc)
        raise NoAnswer(f"The cloud AI ({host}) gave an answer that can't be read.") from exc
    return _answer("".join(pieces), model, "cloud_api", cut)


def _answer(text: str, model: str, source: str, cut: bool) -> Answer:
    # What some models think aloud first is not the answer.
    text = re.sub(r"<think>.*?(</think>|\Z)", "", text, flags=re.S).strip()
    if not text:
        raise NoAnswer("The AI gave an empty answer. Ask again, or in other words.")
    return Answer(text, model, source, cut=cut)


def _without(body: Dict[str, Any], why: str) -> bool:
    """Not every cloud model knows every setting. True when one of them was
    changed, so that it is worth another try."""
    if "max_tokens" in why and "max_tokens" in body:
        body["max_completion_tokens"] = body.pop("max_tokens")
        return True
    for name in ("temperature", "response_format"):
        if name in why and name in body:
            del body[name]
            return True
    return False


def _words(said: Any) -> str:
    error = said.get("error") if isinstance(said, dict) else None
    error = error.get("message") if isinstance(error, dict) else error
    return " ".join(str(error or "it gave no reason").split())[:300]


def _reason(response) -> str:
    try:
        return _words(response.json())
    except ValueError:
        return f"HTTP {response.status_code}"


def _refusal(said, host: str, model: str) -> str:
    code, why = said.status_code, _reason(said)
    if code in (401, 403):
        return f"The cloud AI ({host}) refused the API key. Check it in {SETTINGS}."
    if code == 404 or "model" in why and code == 400:
        return (f"The cloud AI ({host}) does not have the model {model}, or its address is wrong. "
                f"Check both in {SETTINGS}. It said: {why}")
    if code == 429:
        return f"The cloud AI ({host}) has a limit, and it is reached: {why}"
    return f"The cloud AI ({host}) refused: {why}"


def json_of(answer: Answer) -> Dict[str, Any]:
    """The object in an answer that was asked for with a shape."""
    text = re.sub(r"^```\w*\n|\n```$", "", answer.text.strip())
    try:
        found = json.loads(text)
    except ValueError:
        found = None
    if not isinstance(found, dict):
        raise NoAnswer("The AI was cut off before its answer was complete. Ask for less at once." if answer.cut
                       else "The AI gave an answer that can't be used. Ask again.")
    return found


def state(chosen: Settings) -> Dict[str, Any]:
    """Who would answer now, for the windows of the client."""
    here = ollama(chosen.ollama_url)
    models = here["models"] if here else []
    cloud = bool(chosen.key)
    from_cloud = cloud and chosen.mode != "local"
    from_here = bool(models) and chosen.mode != "cloud"
    offered = cloud_models(chosen) if cloud else []
    mine = _of(models, chosen.ollama_model, LOCAL_FIRST)
    return {"answers": from_cloud or from_here,
            "local": {"running": here is not None, "version": here["version"] if here else "",
                      "models": models, "model": mine,
                      # What answers a client that chose none for itself: see the server console.
                      "active": _of(models, settings().ollama_model, LOCAL_FIRST), "runs_on": runs_on(chosen.ollama_url, mine)},
            "cloud": {"key": cloud, "address": chosen.base or OPENAI, "models": offered,
                      "model": chosen.cloud_model or _of(offered, "", CLOUD_FIRST)}}


if __name__ == "__main__":      # for install_tool.sh, right after a question
    where = runs_on(sys.argv[1], wait=5)
    print(where["text"] if where["on"] else "")
