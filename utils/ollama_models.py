"""Ollama on this server, for the server console: whether it is well, which
language models are here, which of them is loaded and works on the GPU or the
CPU, and which one answers in Netgen AI. To ask a model is in utils/ai/model.py."""
from __future__ import annotations

import glob
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

from utils.ai import model as ai

logger = logging.getLogger(__name__)

STORE = "https://registry.ollama.ai"
FACE = "https://huggingface.co"         # Ollama gets a GGUF model from there too, as hf.co/user/model
KEEP = "30m"                # a model stays loaded that long after its last answer
LONGEST_LOAD = 600          # seconds; a big one from a slow disk
SPARE = 2e9                 # bytes of the disk that stay free
# name, bytes to download, for whom
OFFERS: Tuple[Tuple[str, float, str], ...] = (
    ("llama3.2:1b", 1.32e9, "the smallest, quick on any server"),
    ("llama3.2", 2.02e9, "what netgen installs"),
    ("gemma3:4b", 3.35e9, "small, writes well"),
    ("qwen2.5-coder:7b", 4.68e9, "for pytest and other code"),
    ("llama3.1:8b", 4.92e9, "better answers"),
    ("qwen2.5:14b", 8.99e9, "good answers, for a GPU"),
    ("gpt-oss:20b", 13.79e9, "very good answers, for a GPU"),
    ("qwen2.5:32b", 19.85e9, "very good answers, for a big GPU"),
    ("llama3.3:70b", 42.52e9, "the best answers, for a GPU of 48 GB or more"),
)


class Wrong(Exception):
    """With the reason, for the user"""


def _run(*command: str, seconds: float = 4) -> str:
    try:
        return subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=seconds).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _whole(text: Any) -> Optional[int]:
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------ the names of models

def name_of(said: Any) -> str:
    """As Ollama lists it, with its tag; also from the address of its page.
    Raises Wrong. A name with another address in front would make this server ask
    any computer."""
    name = str(said or "").strip().removeprefix("ollama pull ").removeprefix("ollama run ").strip()
    name = re.sub(r"^(?:https?://)?(?:www\.)?ollama\.com/(?:library/)?", "", name)
    name, face = re.subn(r"^(?:https?://)?(?:www\.)?(?:hf\.co|huggingface\.co)/", "", name)
    # The page of one file of it: the end of its name is the tag.
    file = re.fullmatch(r"([^/]+/[^/]+)/(?:blob|resolve)/[^/]+/.*?((?:IQ|Q|BF|F)\d+[A-Z0-9_]*)\.gguf(?:\?.*)?", name, re.I)
    name = f"{file[1]}:{file[2]}" if face and file else name.rstrip("/")
    word = r"[a-zA-Z0-9][\w.-]*"
    if not re.fullmatch(rf"{word}/{word}(:{word})?" if face else rf"{word}(/{word})?(:{word})?", name,
                        re.A) or len(name) > 150:
        raise Wrong("Write the name of a model as ollama.com shows it, for example llama3.1:8b, or one of Hugging Face, "
                    "for example hf.co/user/model-GGUF:Q4_K_M.")
    return ("hf.co/" if face else "") + (name if ":" in name else f"{name}:latest")


def short(name: str) -> str:
    return name.removesuffix(":latest")


# ------------------------------------------------------------------- the hardware

def cards() -> List[Dict[str, Any]]:
    """The NVIDIA GPUs with a driver. The sizes are bytes; None is not known."""
    found = []
    for line in _run("nvidia-smi", "--query-gpu=name,memory.total,memory.used,utilization.gpu,driver_version",
                     "--format=csv,noheader,nounits").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 5 and parts[0]:
            total, used = _whole(parts[1]), _whole(parts[2])
            found.append({"name": parts[0], "total": total and total << 20, "used": None if used is None else used << 20,
                          "busy": _whole(parts[3]), "driver": parts[4]})
    return found or [{"name": n, "total": None, "used": None, "busy": None, "driver": ""} for n in ai.gpus()]


def _folder_of_the_program() -> str:
    program = shutil.which("ollama") or ("/usr/local/bin/ollama" if os.path.exists("/usr/local/bin/ollama") else "")
    return os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(program))), "lib/ollama") if program else ""


def can_use_a_gpu() -> Optional[bool]:
    """Whether Ollama has its files for an NVIDIA GPU. netgen leaves them out
    where there is no GPU. None: not known."""
    folder = _folder_of_the_program()
    return bool(glob.glob(f"{folder}/cuda*")) if folder and os.path.isdir(folder) else None


def free_memory() -> int:
    try:
        with open("/proc/meminfo", encoding="ascii") as file:
            return int(re.search(r"^MemAvailable:\s+(\d+)", file.read(), re.M)[1]) << 10
    except (OSError, TypeError, ValueError):
        return 0


def fits(size: float, here: List[Dict[str, Any]], memory: int) -> str:
    """Where a model of this size would work: "gpu", "both", "cpu", "no", or ""
    when that is not known. It needs more than its size: what it reads and
    writes is kept beside it."""
    need = size * 1.15 + 8e8
    on_cards = sum(c["total"] or 0 for c in here)
    if on_cards and need <= on_cards * .95:
        return "gpu"
    if not memory:
        return ""
    if need <= memory + on_cards:
        return "both" if on_cards else "cpu"
    return "no"


# -------------------------------------------------------------------- the service

def service() -> Dict[str, Any]:
    """What systemd says about ollama.service; {} when it knows none"""
    said = dict(line.split("=", 1) for line in _run(
        "systemctl", "show", "ollama.service", "-p", "LoadState,ActiveState,SubState,NRestarts,"
        "ActiveEnterTimestampMonotonic,Environment").splitlines() if "=" in line)
    if said.get("LoadState") != "loaded":
        return {}
    since = _whole(said.get("ActiveEnterTimestampMonotonic"))
    active = said.get("ActiveState") == "active"
    own = re.search(r'(?:^|[\s"])OLLAMA_MODELS=([^\s"]+)', said.get("Environment", ""))
    return {"state": said.get("ActiveState", ""), "restarts": _whole(said.get("NRestarts")) or 0,
            "since": max(0, int(time.monotonic() - since / 1e6)) if active and since else None,
            "folder": own[1] if own else ""}


def why_it_fails() -> str:
    lines = _run("journalctl", "-u", "ollama.service", "-n", "40", "-o", "cat", "--no-pager").splitlines()
    for line in reversed(lines):
        found = re.search(r"^Error: (.+)", line) or re.search(r'level=ERROR .*?(?:err|error)="?([^"]+)', line)
        if found:
            return found[1].strip()[:250]
    return ""


def _folder(own: str) -> str:
    for folder in (own, "/usr/share/ollama/.ollama/models", os.path.expanduser("~/.ollama/models")):
        if folder and os.path.isdir(folder):
            return folder
    return ""


def disk() -> Dict[str, Any]:
    """The one for the models: {folder, free, total}"""
    return _disk(_folder(service().get("folder", "")))


def _disk(folder: str) -> Dict[str, Any]:
    if not folder:
        folder = "/usr/share"       # where it will be
    try:
        disk = shutil.disk_usage(folder)
        return {"folder": folder, "free": disk.free, "total": disk.total}
    except OSError:
        return {"folder": folder, "free": None, "total": None}


# ----------------------------------------------------------------- how it is now

_loads: Dict[str, Any] = {"name": "", "since": 0.0, "error": ""}
_turn = threading.Lock()


def _ask(url: str, what: str, body: Any = None, method: str = "", seconds: float = 5) -> Dict[str, Any]:
    """Raises Wrong with the words of Ollama."""
    try:
        with ai._session(url) as session:
            said = session.request(method or ("GET" if body is None else "POST"), f"{url}/api/{what}",
                                   json=body, timeout=(5, seconds))
    except requests.Timeout:
        raise Wrong("Ollama does not answer in time.") from None
    except requests.RequestException:
        raise Wrong("Ollama does not answer.") from None
    if said.status_code != 200:
        raise Wrong(f"Ollama says: {ai._reason(said)}")
    try:
        answer = said.json() if said.content else {}
    except ValueError:
        answer = {}
    return answer if isinstance(answer, dict) else {}


def _until(text: Any) -> Optional[int]:
    """Seconds from now; None: it stays"""
    try:
        # Ollama writes nanoseconds, which Python 3.10 can't read.
        when = datetime.fromisoformat(re.sub(r"\.\d+", "", str(text)).replace("Z", "+00:00"))
    except ValueError:
        return None
    left = (when - datetime.now(timezone.utc)).total_seconds()
    return int(max(0, left)) if left < 86400 * 365 else None


def _can_chat(m: Dict[str, Any]) -> bool:
    return "completion" in (m.get("capabilities") or ["completion"]) and "embed" not in m["name"]


def state() -> Dict[str, Any]:
    """All of it. Never raises for an Ollama that does not answer."""
    mine = ai.settings()
    url = mine.ollama_url
    here = bool(re.match(r"https?://(localhost|127\.|\[::1\])", url))
    unit, program = (service(), bool(_folder_of_the_program())) if here else ({}, False)
    try:
        version = str(_ask(url, "version").get("version") or "")
        found = [m for m in _ask(url, "tags").get("models") or [] if m.get("name")]
        runs = True
    except Wrong:
        version, found, runs = "", [], False
    try:
        loaded = [m for m in _ask(url, "ps").get("models") or [] if m.get("name")] if runs else []
    except Wrong:
        loaded = []
    able = sorted((m for m in found if _can_chat(m)), key=lambda m: m.get("size") or 0)
    active = ai._of([m["name"] for m in able], mine.ollama_model, ai.LOCAL_FIRST)
    gpus, memory = cards() if here else [], free_memory() if here else 0
    now = {}
    for m in loaded:
        where, size = ai.runs_on(url, m["name"]), int(m.get("size") or 0)
        share = {"gpu": 100, "both": round(100 * int(m.get("size_vram") or 0) / (size or 1)), "cpu": 0}.get(where["on"])
        now[m["name"]] = {"name": m["name"], "size": size, "on": where["on"], "gpu_percent": share,
                          "text": where["text"], "until": _until(m.get("expires_at")),
                          "context": _whole(m.get("context_length"))}
    with _turn:
        loads = dict(_loads)
    disk = _disk(_folder(unit.get("folder", ""))) if here else {}
    said = {
        "installed": runs or program or bool(unit), "running": runs, "version": version, "here": here, "address": url,
        "service": unit, "disk": disk, "active": active, "chosen": ai.chosen_model(),
        "models": [{"name": m["name"], "size": int(m.get("size") or 0), "chat": _can_chat(m),
                    "parameters": str((m.get("details") or {}).get("parameter_size") or ""),
                    "quantization": str((m.get("details") or {}).get("quantization_level") or ""),
                    "active": m["name"] == active, "loaded": m["name"] in now} for m in sorted(
                        found, key=lambda m: (m["name"] != active, m.get("size") or 0))],
        "loaded": list(now.values()),
        "loading": loads["name"], "load_error": loads["error"],
        "hardware": {"gpus": gpus, "gpu_files": can_use_a_gpu() if here else None, "memory": memory,
                     "processors": os.cpu_count() if here else None, "used_processors": ai.CORES,
                     "gpu_without_driver": here and not gpus and ai.gpu_without_driver()},
        "offers": [{"name": n, "size": int(s), "about": about, "fits": fits(s, gpus, memory)}
                   for n, s, about in OFFERS if name_of(n) not in [m["name"] for m in found]]}
    said["state"], said["text"] = _health(said)
    said["works_on"] = _works_on(said, now.get(active))
    return said


def _health(now: Dict[str, Any]) -> Tuple[str, str]:
    if not now["running"]:
        if not now["here"]:
            return "stopped", f"Ollama on another computer ({now['address']}) does not answer."
        if not now["installed"]:
            return "not_installed", ("Ollama answers in Netgen AI without a cloud service. It is not on this "
                                     "server yet.")
        unit = now["service"].get("state")
        if unit in ("activating", "reloading"):
            return "starts", "Ollama starts right now."
        why = why_it_fails() if unit in ("failed", "active") else ""
        return "stopped", ("Ollama runs, but it does not answer" if unit == "active" else "Ollama does not run") + (
            f": {why.rstrip('.')}." if why else ".")
    if now["loading"]:
        return "ready" if now["active"] else "no_model", f"{short(now['loading'])} is being loaded."
    if not now["active"]:
        return "no_model", ("Ollama runs, but it has no language model that can answer. Install one below."
                            if now["models"] else "Ollama runs, but it has no language model yet. Install one below.")
    restarts = now["service"].get("restarts") or 0
    return "ready", f"Ollama runs, and {short(now['active'])} answers in Netgen AI." + (
        f" Ollama ended by itself {restarts} times since it was started." if restarts > 1 else "")


def _works_on(now: Dict[str, Any], loaded: Optional[Dict[str, Any]]) -> str:
    """Whether the active model works on the GPU or the CPU, and why not on the GPU"""
    if not now["here"]:
        return "Ollama is on another computer."
    if not now["running"]:
        return ""
    gpus, files = now["hardware"]["gpus"], now["hardware"]["gpu_files"]
    if gpus and files is False:
        return ("The CPU does the work, although this server has a GPU: Ollama was installed without its files "
                "for one. Install Ollama again.")
    if loaded:
        text = loaded["text"]
        most = max((g["total"] or 0 for g in gpus), default=0)
        if loaded["on"] in ("cpu", "both") and most and loaded["size"] > sum(g["total"] or 0 for g in gpus):
            text += " It is too big for the memory of the GPU."
        elif loaded["on"] == "cpu" and gpus and any((g["used"] or 0) > (g["total"] or 0) / 2 for g in gpus):
            text += " Other programs use the memory of the GPU."
        elif loaded["on"] == "cpu" and gpus:
            text += " The log of Ollama says why: journalctl -u ollama"
        return text
    if gpus and not now["active"]:
        return "This server has a GPU. A language model works on it if it fits into its memory."
    if gpus:
        return "No model is loaded. The next one works on the GPU if it fits into its memory. Press Load to see it."
    return ai.runs_on(now["address"])["text"]


# ------------------------------------------------------------------- to change it

def names() -> List[str]:
    """The models that Ollama has. Raises Wrong when it does not answer."""
    return [m["name"] for m in _ask(ai.settings().ollama_url, "tags").get("models") or [] if m.get("name")]


def running() -> bool:
    try:
        return bool(_ask(ai.settings().ollama_url, "version"))
    except Wrong:
        return False


def _is_here(name: str) -> str:
    """With its tag. Raises Wrong when Ollama does not have it."""
    here = names()
    if name in here:        # also one with a name that netgen would not install
        return name
    name = name_of(name)
    if name not in here:
        raise Wrong(f"{short(name)} is not on this server. Install it first.")
    return name


def installed(name: str) -> Optional[bool]:
    """Whether the Ollama that netgen installs has it. None: it does not say."""
    try:
        there = _ask("http://127.0.0.1:11434", "tags", seconds=2).get("models") or []
        return name_of(name) in [m.get("name") for m in there]
    except Wrong:
        return None


def use(name: str) -> str:
    """Netgen AI asks this one from now on."""
    name = _is_here(name)
    if not any(m.get("name") == name and _can_chat(m) for m in _ask(ai.settings().ollama_url, "tags")["models"]):
        raise Wrong(f"{short(name)} only turns text into numbers. It can't answer questions.")
    ai.choose_model(name)
    return name


def load(name: str) -> str:
    """In the background: a big one takes minutes. state() has how it goes on."""
    name, url = _is_here(name), ai.settings().ollama_url
    with _turn:
        if _loads["name"]:
            raise Wrong(f"{short(_loads['name'])} is being loaded right now. Wait until it is there.")
        _loads.update(name=name, since=time.monotonic(), error="")

    def work():
        why = ""
        try:
            # With the settings of a question, else Ollama loads it again for that.
            _ask(url, "generate", {"model": name, "keep_alive": KEEP, "stream": False, "options": {
                "num_ctx": ai.MEMORY, "num_thread": ai.CORES}}, seconds=LONGEST_LOAD)
        except Wrong as exc:
            why = f"{short(name)} could not be loaded. {exc}"
        except Exception as exc:  # noqa: BLE001
            logger.exception("[OLLAMA] %s not loaded", name)
            why = f"{short(name)} could not be loaded: {exc}"
        with _turn:
            _loads.update(name="", error=why)
    threading.Thread(target=work, daemon=True, name="ollama-load").start()
    return name


def unload(name: str) -> str:
    """Its memory is free then. The next question loads it again."""
    name = _is_here(name)
    _ask(ai.settings().ollama_url, "generate", {"model": name, "keep_alive": 0, "stream": False}, seconds=30)
    return name


def delete(name: str) -> str:
    name = _is_here(name)
    _ask(ai.settings().ollama_url, "delete", {"model": name}, method="DELETE", seconds=60)
    if ai.chosen_model() == name:
        ai.choose_model("")
    return name


def restart() -> None:
    if not service():
        raise Wrong("Ollama is no service of this server, so netgen can't start it.")
    done = subprocess.run(["systemctl", "restart", "ollama.service"], capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise Wrong(f"Ollama could not be started: {(why_it_fails() or done.stderr.strip() or 'no reason given')[:300]}")
    url, end = ai.settings().ollama_url, time.monotonic() + 20
    while time.monotonic() < end:
        try:
            _ask(url, "version", seconds=2)
            return
        except Wrong:
            time.sleep(.5)
    raise Wrong(f"Ollama was started, but it does not answer. {why_it_fails()}".strip())


# ---------------------------------------------------------- before a new one comes

def too_big(where: str, size: float) -> List[Dict[str, str]]:
    """What is to be said about a model of this size that would work `where`"""
    text = ""
    if where == "no":
        text = "It is too big for the memory of this server. It would be stored, but it could not be loaded."
    elif where == "both":
        text = "It is too big for the memory of the GPU. The CPU would do a part of the work, which is slow."
    elif where == "cpu" and size > 3e9:
        text = ("This server has no GPU for it. On the CPU an answer can take minutes, and the traffic has fewer "
                "processors meanwhile.")
    return [{"level": "warn", "text": text}] if text else []


def _not_there(name: str, code: int, why: str) -> str:
    """The reason of the site that has the models, or "" when it is not about this model"""
    if not name.startswith("hf.co/"):
        return "" if code != 404 else (f"There is no model {short(name)} at ollama.com. Look at its name there: "
                                       f"ollama.com/library")
    if code in (401, 403, 404):
        return (f"Hugging Face has no open model {short(name)}. Look at its name, or whether it asks for a login: "
                f"netgen can only get those that need none.")
    if code == 400 and "not GGUF" in why:
        return f"{short(name)} has no GGUF file, which Ollama needs. Many models have a second page that ends in -GGUF."
    if code == 400 and "quantization" in why:
        return f"This model has no {name.partition(':')[2]}. Its page at Hugging Face shows which ones there are."
    return f"Hugging Face does not give {short(name)}: {why.rstrip('.')}." if code == 400 and why else ""


def look_up(said: Any) -> Dict[str, Any]:
    """What a model needs, before it is downloaded: {name, size, here, fits,
    free, problems: [{level, text}], can_start}. level "stop" or "warn"."""
    name = name_of(said)
    face = name.startswith("hf.co/")
    path, _, tag = name.removeprefix("hf.co/").partition(":")
    path, store = path if "/" in path else f"library/{path}", FACE if face else STORE
    problems, size, parameters = [], 0, ""

    def add(level, text):
        problems.append({"level": level, "text": text})
    try:
        with requests.Session() as session:
            got = session.get(f"{store}/v2/{path}/manifests/{tag}", timeout=(6, 10), headers={
                "Accept": "application/vnd.docker.distribution.manifest.v2+json"})
            if got.status_code != 200:
                why = _not_there(name, got.status_code, ai._reason(got) if face else "")
                if why:
                    raise Wrong(why)
            got.raise_for_status()
            size = sum(int(layer.get("size") or 0) for layer in got.json().get("layers") or [])
            about = session.get(f"{store}/v2/{path}/blobs/{got.json()['config']['digest']}", timeout=(6, 10)).json()
            parameters = str(about.get("model_type") or "")
            if about.get("remote_host") or not size:
                raise Wrong(f"{short(name)} does its work at ollama.com, not on this server. Choose another one.")
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.info("[OLLAMA] %s can't be looked up: %s", name, exc)
        if not size:
            add("warn", f"This server can't look it up at {store.split('//')[1]}. If the download fails too, look "
                        f"whether the firewall of your network lets this server reach it.")
    here = False
    try:
        here = name in names()
    except Wrong as exc:
        add("stop", f"{exc} Start it first.")
    space, where = disk(), fits(size, cards(), free_memory()) if size else ""
    if size and space["free"] is not None and size + SPARE > space["free"] and not here:
        add("stop", f"It needs {size / 1e9:.1f} GB, and 2 GB of the disk stay free. {space['free'] / 1e9:.1f} GB are "
                    f"free in {space['folder']}.")
    problems += too_big(where, size)
    return {"name": name, "size": size, "parameters": parameters, "here": here, "fits": where, "free": space["free"],
            "problems": problems, "can_start": not any(p["level"] == "stop" for p in problems)}
