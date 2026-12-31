"""Language models in the format of Hugging Face: a folder with config.json and
safetensors files, as every training leaves one. Ollama takes only a GGUF file,
so netgen makes one of it with the converter of llama.cpp: convert_folder() in
resources/dpdk/install_tool.sh. Here is what is known before that: what is in the
folder, how much room it needs, and which models there are on this server."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import struct
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

from utils import ollama_models as models
from utils.ollama_models import Wrong

logger = logging.getLogger(__name__)

CONVERTER = "/opt/netgen-convert"       # that of install_tool.sh
CONVERTER_NEEDS = 1.6e9                 # bytes on the disk while it is installed
WORK = "/var/tmp"                       # where the converted file is until Ollama has its copy
LONGEST_LOOK = 15                       # seconds to look for models on this server
MOST = 200                              # models in the list
DEEPEST = 9

# File systems that are on a disk of this server. Another one can be slow, or
# hang when its server is gone.
_LOCAL = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "jfs"}
_NO_MODELS = {"/proc", "/sys", "/dev", "/run", "/boot", "/snap", "/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64",
              "/libx32", "/etc", "/var", "/lost+found", "/cdrom"}
_SKIPPED = {"node_modules", "site-packages", "dist-packages", "__pycache__", "blobs", "netgen-uploads", "lost+found"}
_CHATS = ("ForCausalLM", "ForConditionalGeneration", "LMHeadModel", "ForCausalLMV", "ModelLM", "ChatGLMModel")
_TOKENIZERS = ("tokenizer.json", "tokenizer.model", "vocab.json", "tekken.json", "spiece.model", "vocab.txt")


def gb(size: float) -> str:
    return f"{size / 1e9:.1f} GB" if size >= 1e9 else f"{size / 1e6:.0f} MB"


def in_words(numbers: int) -> str:
    return f"{numbers / 1e9:.1f}B" if numbers >= 1e9 else f"{numbers / 1e6:.0f}M" if numbers else ""


# ------------------------------------------------------------ what is in a folder

def _json(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as file:
            said = json.load(file)
    except (OSError, ValueError):
        return {}
    return said if isinstance(said, dict) else {}


def _numbers(path: str) -> Tuple[int, float]:
    """(numbers in a safetensors file, bytes that they need with 8 bits each).
    Raises Wrong when the file is not complete."""
    name = os.path.basename(path)
    size = os.path.getsize(path)
    with open(path, "rb") as file:
        start = file.read(8)
        length = struct.unpack("<Q", start)[0] if len(start) == 8 else 0
        if length < 2 or length > 1 << 28:
            raise Wrong(f"{name} is damaged or empty. Copy it again.")
        try:
            head = json.loads(file.read(length)) if length + 8 <= size else None
            parts = [p for key, p in head.items() if key != "__metadata__"] if head is not None else []
            end = 8 + length + max((p["data_offsets"][1] for p in parts), default=0)
            many = need = 0
            for part in parts:
                count = 1
                for side in part["shape"]:
                    count *= side
                many += count
                # The converter leaves short lists of numbers as they are.
                need += count * (34 / 32 if len(part["shape"]) > 1 else 4)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            raise Wrong(f"{name} is damaged: its head makes no sense. Copy it again.") from None
    if head is None or end > size:
        raise Wrong(f"{name} is not complete: it ends in the middle. Copy it again.")
    return many, need


def _parts(folder: str, inside: List[str]) -> List[str]:
    """The files with the numbers of the model. Raises Wrong when one is missing."""
    listed = _json(os.path.join(folder, "model.safetensors.index.json")).get("weight_map")
    if isinstance(listed, dict) and listed:
        names = sorted({str(name) for name in listed.values()})
        # A link of the store of Hugging Face can lead to a file that is gone.
        gone = [n for n in names if os.path.basename(n) != n or not os.path.isfile(os.path.join(folder, n))]
        if gone:
            raise Wrong(f"The model is not complete: {len(gone)} of its {len(names)} files "
                        f"{'is' if len(gone) == 1 else 'are'} missing, such as {gone[0]}.")
        return names
    names = [n for n in inside if n.endswith(".safetensors") and not n.startswith("adapter_")]
    whole = [n for n in names if n == "model.safetensors"]
    return whole or names


def _snapshot(path: str) -> str:
    """The store of Hugging Face keeps a model as models--NAME/snapshots/VERSION."""
    shots = os.path.join(path, "snapshots")
    if not os.path.basename(path).startswith("models--") or not os.path.isdir(shots):
        return path
    try:
        with open(os.path.join(path, "refs", "main"), encoding="utf-8") as file:
            now = os.path.join(shots, os.path.basename(file.read().strip()))
        if os.path.isdir(now):
            return now
    except OSError:
        pass
    there = sorted((e.path for e in os.scandir(shots) if e.is_dir()), key=os.path.getmtime)
    return there[-1] if there else path


def look_in(path: str) -> Dict[str, Any]:
    """{folder, architecture, parameters, whole: bytes of its files, size: bytes
    after the conversion, problems}. Raises Wrong when it is no model at all."""
    folder = _snapshot(path)
    problems: List[Dict[str, str]] = []

    def say(level: str, text: str) -> None:
        problems.append({"level": level, "text": text})
    try:
        inside = sorted(os.listdir(folder))
    except OSError as exc:
        raise Wrong(f"{folder} can't be read: {exc.strerror}.") from None
    about: Dict[str, Any] = {"folder": folder, "architecture": "", "parameters": "", "quantization": "", "whole": 0,
                             "size": 0, "problems": problems}
    adapter = _json(os.path.join(folder, "adapter_config.json"))
    if "config.json" not in inside and adapter:
        base = os.path.basename(str(adapter.get("base_model_name_or_path") or "").rstrip("/"))
        about["architecture"] = "adapter"
        say("stop", f"It is only an adapter (LoRA), not a whole model. Merge it with its model"
                    f"{f' {base}' if base else ''} first, for example with merge_and_unload() of peft, and save both as "
                    f"one.")
        return about
    if "config.json" not in inside:
        ggufs = [n for n in inside if n.lower().endswith(".gguf")]
        if ggufs:
            more = f", and {len(ggufs) - 6} more" if len(ggufs) > 6 else ""
            raise Wrong(f"{path} is a folder. Write one of its files too: {', '.join(ggufs[:6])}{more}.")
        raise Wrong(f"There is no model in the folder {path}. A model is a GGUF file, or a folder with config.json and "
                    f"safetensors files.")
    config = _json(os.path.join(folder, "config.json"))
    kinds = config.get("architectures")
    kind = str(kinds[0]) if isinstance(kinds, list) and kinds else ""
    about["architecture"] = str(config.get("model_type") or kind)
    try:
        parts = _parts(folder, inside)
        if not parts:
            old = any(n.endswith((".bin", ".pt", ".pth")) for n in inside)
            raise Wrong("Its files are in the old format of PyTorch (.bin). Save the model again with "
                        "safe_serialization=True." if old else "The model is not here: there is no safetensors file.")
        many = need = 0
        for name in parts:
            count, size = _numbers(os.path.join(folder, name))
            many, need = many + count, need + size
            about["whole"] += os.path.getsize(os.path.join(folder, name))
        about.update(parameters=in_words(many), size=int(need + 1e7))      # with the words that it knows
    except OSError as exc:
        say("stop", f"The model can't be read: {exc.strerror}.")
    except Wrong as exc:
        say("stop", str(exc))
    reduced = config.get("quantization_config")
    how = str(reduced.get("quant_method") or "").lower() if isinstance(reduced, dict) else ""
    if kind and not kind.endswith(_CHATS):
        say("stop", f"It is no model that answers questions ({kind}).")
    elif how in ("awq", "bitsandbytes"):
        say("stop", f"It was made smaller with {how} already, which can't be converted. Take the model as it was before.")
    elif not any(name in _TOKENIZERS or name.endswith(".tiktoken") for name in inside):
        say("stop", "It has no tokenizer (tokenizer.json). Copy the files of its tokenizer into the folder too.")
    elif not _can_chat(folder, inside):
        say("warn", "It has no chat template: it is probably a base model, which goes on with a text instead of answering "
                    "a question. For Netgen AI take one that was made for a chat.")
    return about


def _can_chat(folder: str, inside: List[str]) -> bool:
    return "chat_template.jinja" in inside or "chat_template.json" in inside or bool(
        _json(os.path.join(folder, "tokenizer_config.json")).get("chat_template"))


# ------------------------------------------------------------------ room for it

def _mounts() -> List[Tuple[str, str, bool]]:
    """[(folder, kind of file system, whether it can be written)]"""
    try:
        with open("/proc/mounts", encoding="utf-8") as file:
            lines = [line.split() for line in file]
    except OSError:
        return []
    return [(re.sub(r"\\(\d{3})", lambda m: chr(int(m[1], 8)), at), kind, "rw" in options.split(","))
            for _, at, kind, options, *_ in lines]


def _disks() -> List[str]:
    """One folder of each disk of this server that has room, the biggest first"""
    found = []
    for at, kind, writable in _mounts():
        if kind in _LOCAL and writable and at != "/" and not re.match(r"/(boot|snap|var|run|tmp|etc|usr)(/|$)", at):
            try:
                found.append((-os.statvfs(at).f_bavail * os.statvfs(at).f_frsize, at))
            except OSError:
                continue
    return [at for _, at in sorted(found)]


def has_converter() -> bool:
    try:
        return any(os.path.isfile(os.path.join(CONVERTER, name, "ready")) for name in os.listdir(CONVERTER))
    except OSError:
        return False


def room(size: int) -> Tuple[str, List[Dict[str, str]]]:
    """Where the converted file can be until Ollama has its copy: ("/var/tmp" or a
    folder of another disk, what is in the way)."""
    def disk_of(folder: str) -> Tuple[Optional[int], float]:
        while not os.path.isdir(folder) and folder != "/":
            folder = os.path.dirname(folder)
        try:
            space = os.statvfs(folder)
            return os.stat(folder).st_dev, space.f_bavail * space.f_frsize
        except OSError:
            return None, 0
    store = models.disk()["folder"]
    its, its_free = disk_of(store)
    where, where_free = disk_of(os.path.dirname(CONVERTER))
    new = 0 if has_converter() else CONVERTER_NEEDS
    here = size + models.SPARE + (new if where == its else 0)
    if its is not None and here > its_free:
        return WORK, [{"level": "stop", "text": f"Ollama needs {gb(here - models.SPARE)} for it, and 2 GB of the disk stay "
                                                f"free. {gb(its_free)} are free in {store}."}]
    if where != its and where is not None and new + models.SPARE > where_free:
        return WORK, [{"level": "stop", "text": f"The converter needs {gb(new)}, and 2 GB of the disk stay free. "
                                                f"{gb(where_free)} are free in {os.path.dirname(CONVERTER)}."}]
    for folder in (WORK, store, *_disks()):
        on, free = disk_of(folder)
        if on is not None and os.path.isdir(folder) and free >= size + models.SPARE + (size if on == its else 0) + (
                new if on == where else 0):
            return folder, []
    return WORK, [{"level": "stop", "text": f"It needs {gb(2 * size + new)} for a while: the converted file, and the copy "
                                            f"that Ollama makes of it. No disk of this server has that much room. "
                                            f"{gb(disk_of(WORK)[1])} are free in {WORK}."}]


def clean() -> None:
    """Delete what a conversion left that ended together with the server. Only
    when none runs."""
    note = os.path.join(CONVERTER, "room")
    try:
        with open(note, encoding="utf-8") as file:
            folder = file.read().strip()
        if re.fullmatch(r"/.+/netgen-convert\.\w{6}", folder) and ".." not in folder:
            shutil.rmtree(folder, ignore_errors=True)
        os.remove(note)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("[OLLAMA] what a conversion left is not deleted: %s", exc)


# ------------------------------------------------------ the models of this server

def _folders(until: float) -> Iterator[Optional[Tuple[str, List[str]]]]:
    """(folder, names of its files) of this server, those near the top first.
    None at the end when the time was over before."""
    elsewhere = {at for at, kind, _ in _mounts() if kind not in _LOCAL}
    row = [("/", 0)]
    while row:
        after = []
        for folder, deep in row:
            if time.monotonic() > until:
                yield None
                return
            files, folders = [], []
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        (folders if entry.is_dir(follow_symlinks=False) else files).append(entry.name)
            except OSError:
                continue
            if "pyvenv.cfg" in files:
                continue
            yield folder, files
            for name in folders if deep < DEEPEST else ():
                path = os.path.join(folder, name)
                hidden = name.startswith(".") and not (name == ".cache" and deep < 4)
                if not (hidden or name in _SKIPPED or name.startswith("netgen-convert.") or path in _NO_MODELS or path in elsewhere) and (
                        os.path.basename(folder) != ".cache" or name == "huggingface"):
                    after.append((path, deep + 1))
        row = after


_turn = threading.Lock()


def on_this_server() -> Dict[str, Any]:
    """{models: [{path, file, about, whole, size, reason}], complete}. "size" is
    what Ollama will need, "reason" why one can't be used. The usable ones first,
    then the newest."""
    from utils import own_models
    found, complete = [], True
    with _turn:
        for it in _folders(time.monotonic() + LONGEST_LOOK):
            if it is None:
                complete = False
                break
            folder, files = it
            if ("config.json" in files or "adapter_config.json" in files) and any(
                    n.endswith((".safetensors", ".safetensors.index.json")) for n in files):
                try:
                    about = look_in(folder)
                except Wrong:
                    continue
                found.append(_line(folder, False, about, about["whole"], about["size"]))
            for name in files:
                path = os.path.join(folder, name)
                try:
                    if name.lower().endswith(".gguf") and os.path.getsize(path) > 1e7:
                        size = os.path.getsize(path)
                        about, problems = own_models._about(path, size)
                        found.append(_line(path, True, {**about, "problems": problems}, size, size))
                except OSError:
                    continue
    found.sort(key=lambda m: (bool(m["reason"]), -m.pop("changed")))
    return {"models": found[:MOST], "complete": complete and len(found) <= MOST}


def _line(path: str, file: bool, about: Dict[str, Any], whole: int, size: int) -> Dict[str, Any]:
    try:
        changed = os.path.getmtime(path)
    except OSError:
        changed = 0
    return {"path": path, "file": file, "whole": whole, "size": size, "changed": changed,
            "about": ", ".join(x for x in (about["architecture"], about["parameters"] and
                                           f"{about['parameters']} parameters", about["quantization"], any(
                                               p["level"] == "warn" for p in about["problems"]) and "no chat template") if x),
            "reason": " ".join(p["text"] for p in about["problems"] if p["level"] == "stop")}
