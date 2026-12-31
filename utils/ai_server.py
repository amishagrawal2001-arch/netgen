"""Whether a netgen server has an AI for the assistant (Netgen AI): Ollama with
a language model on that server, or a cloud AI that it asks."""
from typing import NamedTuple, Tuple

from utils import ai_client
from utils import telemetry_client as tc


class Look(NamedTuple):
    # "ready", "old" (answers, but its netgen is older), "none", "no_model", "no_key",
    # "older" (can't install it from here), "comes" (is being installed), "unknown"
    state: str
    text: str       # for the user
    kind: str = ""  # "comes": what is installed now, "ollama" or "model"


def look(server: str) -> Look:
    """Asks the server. Not in the window's thread. Never raises."""
    found = _look(server)
    if found.state not in ("none", "no_model"):
        return found
    for kind, what in (("model", "Its language model is being downloaded"), ("ollama", "It is being installed")):
        now = tc.ask(server, f"/api/admin/install_tool/{kind}/log")
        if not now.error and isinstance(now.data, dict) and now.data.get("running"):
            return Look("comes", f"This server can't answer yet. {what} in the background: you are told when it is "
                                 "ready.", kind)
    return found


def _look(server: str) -> Look:
    said = ai_client.status(server)
    if said.error or "answers" not in said.data:
        return _look_of_an_older_one(server)
    now = said.data
    text = str(now.get("text") or "")
    if now["answers"]:
        return Look("ready", text)
    if ai_client.settings()["preferred_ai_mode"] == "cloud":
        return Look("no_key", text)
    return Look("no_model" if now["local"]["running"] else "none", text)


class Own(NamedTuple):
    """The AI on the server itself, whatever a cloud AI could do"""
    installed: bool                 # with a language model
    models: Tuple[str, ...] = ()    # () also when they are not known
    ollama: bool = False            # the program is there and runs


def own(server: str) -> Own:
    """Asks the server. Not in the window's thread. Never raises."""
    said = ai_client.status(server)
    if said.error or "local" not in said.data:
        state = _look_of_an_older_one(server).state
        return Own(state == "old", (), state in ("old", "no_model"))
    local = said.data["local"]
    models = tuple(str(m).removesuffix(":latest") for m in local["models"])
    return Own(bool(models), models, bool(local["running"]))


def _look_of_an_older_one(server: str) -> Look:
    said = tc.ask(server, "/api/admin/deps", seconds=20)
    rows = said.data.get("packages") if isinstance(said.data, dict) else None
    row = next((r for r in rows or () if isinstance(r, dict) and r.get("name") == "Ollama"), None)
    if said.error or row is None:
        return Look("unknown", tc.sentence(said.error or "The server doesn't say whether it has an AI"))
    if "install" not in row and not row.get("installed"):
        return Look("older", "This server has no AI yet, and its netgen is too old to install one from "
                             "here. Upgrade it first: Install → Install / Upgrade Server….")
    if not row.get("installed"):
        return Look("none", "This server has no AI yet, so nobody answers here.")
    if row.get("install"):
        return Look("no_model", "The AI of this server has no language model yet, so it can't answer.")
    return Look("old", "The netgen of this server is older than this client. Its AI answers mostly in general "
                       "terms: it sees little of your devices, streams and ports. Upgrade it: Install → "
                       "Install / Upgrade Server…, tab Upgrade running server.")
