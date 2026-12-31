"""A language model of one's own for the Ollama of this server: a GGUF file that
is on this server already, or that the server console sends in pieces. What is in
it is read before Ollama gets it. To give it to Ollama is a job like every other
install: own_model() in resources/dpdk/install_tool.sh."""
from __future__ import annotations

import logging
import os
import re
import secrets
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from utils import ollama_models as models
from utils.ollama_models import Wrong

logger = logging.getLogger(__name__)

PIECE = 16 << 20            # bytes that the console sends at once; the head of most files fits
FORGOTTEN = 3600            # seconds without a new piece
FOLDER = "netgen-uploads"   # beside the models of Ollama. install_tool.sh deletes only what is in one

# How exact the numbers of a model are, by general.file_type
_EXACT = {0: "F32", 1: "F16", 2: "Q4_0", 3: "Q4_1", 7: "Q8_0", 8: "Q5_0", 9: "Q5_1", 10: "Q2_K", 11: "Q3_K_S",
          12: "Q3_K_M", 13: "Q3_K_L", 14: "Q4_K_S", 15: "Q4_K_M", 16: "Q5_K_S", 17: "Q5_K_M", 18: "Q6_K", 32: "BF16"}
# {kind of number: (how many in a block, bytes of a block)}
_BLOCKS = {0: (1, 4), 1: (1, 2), 2: (32, 18), 3: (32, 20), 6: (32, 22), 7: (32, 24), 8: (32, 34), 10: (256, 84),
           11: (256, 110), 12: (256, 144), 13: (256, 176), 14: (256, 210), 30: (1, 2)}
_SIMPLE = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}


class _Short(Exception):
    """The file ends before its head does"""


# ---------------------------------------------------------------- what is in it

def _head(file, size: int) -> Dict[str, Any]:
    """The head of a GGUF file: {fields, numbers, end}. "end" is how long the
    file has to be. Raises _Short, or Wrong when it is no such file."""
    def read(count: int) -> bytes:
        if count > min(size, 1 << 28):
            raise Wrong("It is damaged: its head makes no sense.")
        got = file.read(count)
        if len(got) < count:
            raise _Short
        return got

    def one(form: str):
        return struct.unpack(form, read(struct.calcsize(form)))[0]

    def value(kind: int, deep: int = 0):
        if kind in _SIMPLE:
            return one(_SIMPLE[kind])
        if kind == 8:
            return read(one("<Q")).decode("utf-8", "replace")
        if kind != 9 or deep > 3:
            raise Wrong("It is damaged: its head makes no sense.")
        inner, count = one("<I"), one("<Q")
        if inner in _SIMPLE:        # nobody needs the lists
            read(count * struct.calcsize(_SIMPLE[inner]))
        elif count > 1 << 22:
            raise Wrong("It is damaged: its head makes no sense.")
        else:
            for _ in range(count):
                value(inner, deep + 1)
        return None

    if read(4) != b"GGUF":
        raise Wrong("It is no GGUF file.")
    if one("<I") not in (2, 3):
        raise Wrong("It has an old or unknown version of the GGUF format, which Ollama does not read.")
    tensors, count = one("<Q"), one("<Q")
    if tensors > 1 << 20 or count > 1 << 16:
        raise Wrong("It is damaged: its head makes no sense.")
    fields = {}
    for _ in range(count):
        key = value(8)
        fields[key] = value(one("<I"))
    numbers, ends = 0, 0
    for _ in range(tensors):
        value(8)
        many = 1
        for _ in range(min(one("<I"), 8)):
            many *= one("<Q")
        kind, at = one("<I"), one("<Q")
        block, bytes_ = _BLOCKS.get(kind, (1, 0))
        numbers, ends = numbers + many, max(ends, at + many // block * bytes_)
    step = fields.get("general.alignment") or 32
    start = (file.tell() + step - 1) // step * step
    return {"fields": fields, "numbers": numbers, "end": start + ends}


def _in_words(numbers: int) -> str:
    return f"{numbers / 1e9:.1f}B" if numbers >= 1e9 else f"{numbers / 1e6:.0f}M" if numbers else ""


def _about(path: str, size: int) -> Tuple[Dict[str, Any], List[Dict[str, str]]]:
    """What the file says about itself, and what is wrong with it. `size` is
    that of the whole file: of one that is being sent only the start is here."""
    problems: List[Dict[str, str]] = []

    def stop(text):
        problems.append({"level": "stop", "text": text})
    about: Dict[str, Any] = {"parameters": "", "quantization": "", "architecture": ""}
    here = os.path.getsize(path)
    try:
        with open(path, "rb", buffering=1 << 20) as file:
            head = _head(file, size)
    except _Short:
        if here >= size:
            stop("The file is not complete: it ends in the middle. Copy it again.")
        return about, problems
    except Wrong as exc:
        stop(f"{exc} Ollama takes a language model as a GGUF file.")
        return about, problems
    fields = head["fields"]
    about.update(architecture=str(fields.get("general.architecture") or ""), parameters=_in_words(head["numbers"]),
                 quantization=_EXACT.get(fields.get("general.file_type"), ""))
    kind = str(fields.get("general.type") or "model")
    if (fields.get("split.count") or 0) > 1:
        stop(f"It is one of {fields['split.count']} parts of a model. Join them first, with llama-gguf-split --merge "
             f"of llama.cpp.")
    elif kind == "adapter":
        stop("It is only an adapter (LoRA), not a whole model. Merge it with its model first.")
    elif kind == "mmproj" or about["architecture"] == "clip":
        stop("It is only the part of a model that looks at pictures, not a whole model.")
    elif head["end"] > size:
        stop(f"The file is not complete: it has {_gb(size)} of {_gb(head['end'])}. Copy it again.")
    elif "tokenizer.chat_template" not in fields:
        problems.append({"level": "warn", "text": (
            "The file does not say how to talk to the model (it has no chat template). It may answer, but not well. "
            "A model that was made for a chat usually has one.")})
    return about, problems


def _gb(size: float) -> str:
    return f"{size / 1e9:.1f} GB" if size >= 1e9 else f"{size / 1e6:.0f} MB"


def _no_file(path: str) -> str:
    """Why `path` is no model, with what there is instead"""
    if not os.path.isdir(path):
        return f"There is no file {path} on this server."
    try:
        inside = sorted(os.listdir(path))
    except OSError as exc:
        return f"{path} can't be read: {exc.strerror}."
    files = [name for name in inside if name.lower().endswith(".gguf")]
    if files:
        more = f", and {len(files) - 6} more" if len(files) > 6 else ""
        return f"{path} is a folder. Write one of its files too: {', '.join(files[:6])}{more}."
    if any(name.endswith((".safetensors", ".bin")) for name in inside):
        return (f"{path} has a model in the format of Hugging Face. Ollama on a server takes only a GGUF file. Make one "
                f"with llama.cpp: python3 convert_hf_to_gguf.py {path} --outtype q8_0 --outfile model.gguf")
    return f"{path} is a folder without a GGUF file."


def name_of(said: Any) -> str:
    """The name that one's own model gets. Raises Wrong."""
    name = str(said or "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9][\w.-]*(:[a-zA-Z0-9][\w.-]*)?", name, re.A) or len(name) > 80:
        raise Wrong("Give the model a name of letters, digits, dots and dashes, for example my-model or my-model:v2.")
    return name if ":" in name else f"{name}:latest"


def look_at(path: Any, name: Any, sent: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """What a model of one's own needs, before Ollama gets it: the answer of
    ollama_models.look_up(). `sent`: it comes from the console."""
    name = name_of(name)
    path = str(path or "").strip()
    if not sent:
        path = os.path.expanduser(path)
        if not path.startswith("/") or re.search(r"[\x00-\x1f]", path):
            raise Wrong("Write the whole path of the file on this server, for example /data/my-model.gguf.")
        if not os.path.isfile(path):
            raise Wrong(_no_file(path))
        path = os.path.realpath(path)
    try:
        size = sent["size"] if sent else os.path.getsize(path)
        about, problems = _about(path, size)
    except OSError as exc:
        raise Wrong(f"{path} can't be read: {exc.strerror}.") from None
    here, disk = False, models.disk()
    try:
        here = name in models.names()
    except Wrong as exc:
        problems.append({"level": "stop", "text": f"{exc} Start it first."})
    # Ollama makes its own copy. Of a file that is sent, what is missing yet is needed too.
    need = size + (size - os.path.getsize(path) if sent else 0)
    if disk["free"] is not None and need + models.SPARE > disk["free"]:
        problems.append({"level": "stop", "text": _no_room(need, disk)})
    where = models.fits(size, models.cards(), models.free_memory())
    problems += models.too_big(where, size)
    return {"name": name, "file": path, "size": size, **about, "here": here, "fits": where, "free": disk["free"],
            "problems": problems, "can_start": not any(p["level"] == "stop" for p in problems)}


def _no_room(need: float, disk: Dict[str, Any]) -> str:
    return (f"It needs {_gb(need)} for a while, because Ollama makes its own copy, and 2 GB of the disk stay free. "
            f"{_gb(disk['free'])} are free in {disk['folder']}.")


# -------------------------------------------------------- a file from the console

_sent: Dict[str, Dict[str, Any]] = {}       # {id: {path, size, last, lock}}
_turn = threading.Lock()
_busy: Callable[[], bool] = lambda: False   # whether Ollama gets a model right now


def configure(busy: Callable[[], bool]) -> None:
    global _busy
    _busy = busy


def _folder() -> str:
    return os.path.join(models.disk()["folder"], FOLDER)


def begin(size: Any, name: Any) -> Dict[str, Any]:
    """A file of that size will come, in pieces: {id, at, piece}"""
    name_of(name)
    if not isinstance(size, int) or isinstance(size, bool) or size < 32:
        raise Wrong("This file is empty. Ollama takes a language model as a GGUF file.")
    if not models.running():
        raise Wrong("Ollama does not run on this server. Start it first.")
    clean()
    disk = models.disk()
    if disk["free"] is not None and 2 * size + models.SPARE > disk["free"]:
        raise Wrong(_no_room(2 * size, disk))
    key, folder = secrets.token_hex(8), _folder()
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = os.path.join(folder, f"{key}.gguf")
    with open(path, "xb"):
        pass
    with _turn:
        _sent[key] = {"path": path, "size": size, "last": time.time(), "lock": threading.Lock()}
    return {"id": key, "at": 0, "piece": PIECE}


def _of(key: Any) -> Dict[str, Any]:
    with _turn:
        it = _sent.get(str(key))
    if not it or not os.path.isfile(it["path"]):
        raise Wrong("This server does not know the file any more. Send it again.")
    return it


def add(key: str, at: int, stream, length: int) -> int:
    """The next piece. Returns how much of the file is here; a piece that starts
    somewhere else is not taken, so that a lost answer does no harm."""
    it = _of(key)
    with it["lock"]:
        have = os.path.getsize(it["path"])
        if at != have:
            return have
        if length <= 0 or have + length > it["size"]:
            raise Wrong("The file became longer while it was sent. Send it again.")
        try:
            with open(it["path"], "r+b") as file:      # not a new one when it was cancelled right now
                file.seek(have)
                left = length
                while left:
                    part = stream.read(min(left, 1 << 20))
                    if not part:
                        break       # the line was cut: the console asks how much is here
                    file.write(part)
                    left -= len(part)
        except OSError as exc:
            drop(key)
            raise Wrong(f"The file can't be stored on this server: {exc.strerror}.") from None
        it["last"] = time.time()
        return os.path.getsize(_of(key)["path"])


def sent(key: Any) -> Dict[str, Any]:
    """{path, size} of a file that is sent"""
    return _of(key)


def whole(key: Any) -> Dict[str, Any]:
    it = _of(key)
    if os.path.getsize(it["path"]) != it["size"]:
        raise Wrong("The file is not here completely. Send it again.")
    return it


def drop(key: Any) -> None:
    with _turn:
        it = _sent.pop(str(key), None)
    if it:
        _delete(it["path"])


def _delete(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("[OLLAMA] %s not deleted: %s", path, exc)


def clean() -> None:
    """Delete the files of consoles that were closed in the middle."""
    try:
        folder = _folder()
        if _busy() or not os.path.isdir(folder):
            return
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            if name.endswith(".gguf") and time.time() - os.path.getmtime(path) > FORGOTTEN:
                with _turn:
                    for key in [k for k, it in _sent.items() if it["path"] == path]:
                        del _sent[key]
                _delete(path)
    except OSError as exc:
        logger.warning("[OLLAMA] old files not deleted: %s", exc)


def clean_now_and_then() -> None:
    def work():
        while True:
            time.sleep(FORGOTTEN)
            clean()
    threading.Thread(target=work, daemon=True, name="model-files").start()
