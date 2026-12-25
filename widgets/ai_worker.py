"""Requests of the AI windows: never in the window's own thread, and with
reasons that a user understands."""
import requests
from PyQt5.QtCore import QThread, pyqtSignal
from urllib3.exceptions import LocationParseError

from utils.server_errors import body_reason, request_error_reason, response_reason

AI_SETTINGS = "Tools > AI Assistant > AI Settings"
HOW_TO_GET_AI = ("Start Ollama on the server, or turn on Cloud AI in "
                 f"{AI_SETTINGS}: with an API key, and Hybrid as the mode.")
NO_SERVER = "There is no server yet. Add one: Server > Add TGEN Chassis."


def server_of(window) -> str:
    """The server that an AI window asks: the chosen one, else the one that is
    selected in the tree, else the first of the list that is not offline.
    Empty when there is no server."""
    servers = sorted(getattr(window, "server_interfaces", None) or (),
                     key=lambda s: not s.get("online", True))
    listed = [s["address"] for s in servers
              if (s.get("address") or "").startswith(("http://", "https://"))]
    wanted = [getattr(window, "server_url", None)]
    try:
        for item in window.server_tree.selectedItems()[:1]:
            wanted.append((item.parent() or item).text(1))
    except Exception:  # noqa: BLE001 - not the main window
        pass
    # server_url can still name a server that was removed from the list.
    return next((a for a in wanted + listed if a in listed), "")


def _sentence(text: str) -> str:
    text = text[:1].upper() + text[1:]
    return text if text.endswith((".", "!", "?", "…")) else text + "."


def refusal(response) -> str:
    """Why the server gave no answer, and what to do about it."""
    status, reason = response.status_code, response_reason(response)
    if status == 401:
        return ("The server asks for a login. Enter its token in "
                "Server > Add TGEN Chassis.")
    if status == 403:
        return f"Your login is not allowed to do this: {_sentence(reason)}"
    if status == 404 and reason == body_reason(None, 404):
        return "This server does not have this AI function. Update the server."
    if status == 503:
        return f"The AI on the server is not ready: {_sentence(reason)}"
    return _sentence(reason)


def failure(exc: BaseException, address: str) -> str:
    """Why no answer came."""
    if not address:
        return NO_SERVER
    if isinstance(exc, (requests.exceptions.MissingSchema, requests.exceptions.InvalidSchema,
                        requests.exceptions.InvalidURL, LocationParseError)):
        return (f"{address} is not a complete address. Write it like "
                "http://name:port or https://name:port.")
    if isinstance(exc, requests.exceptions.ConnectionError):
        return f"Could not reach {address}. Is it running?"
    if isinstance(exc, requests.exceptions.Timeout):
        return ("The server did not answer in time. It may still be working "
                "on it: try again in a few minutes.")
    if isinstance(exc, requests.exceptions.JSONDecodeError):
        return f"{address} sent an answer that the client can't read."
    return _sentence(request_error_reason(exc))


class AIRequest(QThread):
    """One POST to a server."""
    answered = pyqtSignal(object)   # the JSON of the answer
    failed = pyqtSignal(str)        # why there is none

    def __init__(self, address, path, body, timeout):
        super().__init__()
        self.address, self.path = address, path
        self.body, self.timeout = body, timeout

    def run(self):
        try:
            response = requests.post(self.address + self.path, json=self.body,
                                     timeout=self.timeout)
            answer = response.json() if response.status_code == 200 else None
        except Exception as e:  # noqa: BLE001
            self.failed.emit(failure(e, self.address))
            return
        if response.status_code == 200:
            self.answered.emit(answer)
        else:
            self.failed.emit(refusal(response))


def drop(worker) -> None:
    """Forget a request: its answer goes nowhere, and the thread ends by
    itself. terminate() can stop it while it holds a lock of Python, and then
    the whole client stands still."""
    if worker is not None:
        try:
            worker.disconnect()
        except TypeError:       # nobody listens
            pass
