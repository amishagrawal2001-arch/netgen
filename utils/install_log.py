"""What a line of an install log means: its level, and what the installer
said about DPDK at the end.

The level decides the colour in the log window and which lines the failure
box quotes. It comes from the line's own level or tag, never from words in
the text: an INFO line or an echoed command may well contain "failed" or
"--warning=...". No Qt import, so it can be tested without a display.
"""
from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from typing import List, Optional

ERROR, WARNING, SUCCESS, NORMAL = "error", "warning", "success", ""

# The installers colour their terminal output; we colour by level instead.
ANSI_RX = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

_STAMP_RX = re.compile(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[.,]\d+)?Z?\s*")
# "- WARNING - text", as the old installer's log file has it.
_DASH_LEVEL_RX = re.compile(r"-\s*([A-Z]+)\s*-\s*")
_TAG_RX = re.compile(r"\[([^\[\]\s][^\[\]]{0,39})\]\s*")
# "ERROR: text" and "error: text", as pip, git and others print it.
_WORD_LEVEL_RX = re.compile(r"(error|fatal|critical|warning)\s*:", re.IGNORECASE)

_LEVELS = {
    "ERROR": ERROR, "ERR": ERROR, "CRITICAL": ERROR, "FATAL": ERROR,
    "✗": ERROR, "✘": ERROR, "❌": ERROR,
    "WARNING": WARNING, "WARN": WARNING, "!": WARNING, "⚠": WARNING,
}
_ERROR_STARTS = ("Traceback (most recent call last)", "✗", "✘", "❌", "E: ")
_WARNING_STARTS = ("⚠", "W: ")
# Green only for the end of the whole thing, not for every step.
_SUCCESS_RX = re.compile(
    r"\binstallation (?:is )?complete(?:d successfully)?\b"
    r"|\bupgrade (?:verified|complete)\b"
    r"|\binstaller exit rc=0\b", re.IGNORECASE)
_EXIT_RX = re.compile(r"\binstaller exit rc=(-?\d+)")
_RESULT_RX = re.compile(r"\bNETGEN-RESULT\s+(\w+)=([\w-]+)(?:\s+reason=(.*))?$")


def clean(line: str) -> str:
    """The line without terminal colours. Of a progress line that rewrote
    itself, what it showed last."""
    return ANSI_RX.sub("", line).rstrip("\r\n").rsplit("\r", 1)[-1]


def _split(line: str):
    """(levels named at the start of the line, the text after them)."""
    text = line.strip()
    stamp = _STAMP_RX.match(text)
    if stamp:
        text = text[stamp.end():]
        dashed = _DASH_LEVEL_RX.match(text)
        if dashed:
            return [_LEVELS.get(dashed.group(1), NORMAL)], text[dashed.end():].strip()
    levels = []
    while True:
        tag = _TAG_RX.match(text)
        if not tag:
            return levels, text.strip()
        levels.append(_LEVELS.get(tag.group(1).strip().upper(), NORMAL))
        text = text[tag.end():]


def level_of(line: str) -> str:
    """ERROR, WARNING, SUCCESS or NORMAL for one line without colours."""
    levels, text = _split(line)
    if ERROR in levels:
        return ERROR
    # A warning stays a warning, whatever its text says ("✗", "Failed").
    if WARNING in levels:
        return WARNING
    result = _RESULT_RX.search(text)
    if result:
        part, value = result.group(1), result.group(2)
        if value == "ok":  # with a reason: a card that it can't use
            return WARNING if (result.group(3) or "").strip() else SUCCESS
        if value == "skipped":
            return NORMAL
        return ERROR if part == "server" else WARNING
    ended = _EXIT_RX.search(text)
    if ended:
        return SUCCESS if ended.group(1) == "0" else ERROR
    if text.startswith(_ERROR_STARTS):
        return ERROR
    if text.startswith(_WARNING_STARTS):
        return WARNING
    word = _WORD_LEVEL_RX.match(text)
    if word:
        return WARNING if word.group(1).lower() == "warning" else ERROR
    if _SUCCESS_RX.search(text) and not text.startswith("$"):
        return SUCCESS
    return NORMAL


_STEP_RX = re.compile(r"\[(?:INFO|WARNING|ERROR|DEBUG)\]\s+(.*\w.*)$"
                      r"|-\s*(?:INFO|WARNING|ERROR|DEBUG)\s*-\s*(.*\w.*)$")


def step_of(line: str) -> str:
    """The installer's own words in "[INFO] Installing ...", for the status
    line; "" for anything else, such as a program's output."""
    text = clean(line).strip()
    stamp = _STAMP_RX.match(text)
    if stamp:
        text = text[stamp.end():]
    m = _STEP_RX.match(text)
    step = (m.group(1) or m.group(2)).strip() if m else ""
    return "" if step.startswith(("$ ", "NETGEN-RESULT")) else step


class Reader:
    """Turns the stream of text into (line, level) pairs and remembers what
    a failure box should quote."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._rest = ""
        self._in_traceback = False
        self.errors: deque = deque(maxlen=20)
        self.warnings: deque = deque(maxlen=20)
        self.last_lines: deque = deque(maxlen=4)

    def feed(self, text: str) -> list:
        """The complete lines in ``text``; a partial one waits for the rest
        (SSH data arrives cut anywhere)."""
        *lines, self._rest = (self._rest + text).split("\n")
        if len(self._rest) > 10_000:  # no line end in sight
            lines.append(self._rest)
            self._rest = ""
        return [self._read(line) for line in lines]

    def _read(self, raw: str) -> tuple:
        line = clean(raw)
        level = level_of(line)
        level = self._traceback(line, level)
        said = line.strip()
        if said:
            # That it failed is the box's title already; quote the cause.
            if level == ERROR and not _EXIT_RX.search(said):
                self.errors.append(said)
            elif level == WARNING:
                self.warnings.append(said)
            if not said.startswith("[client]"):
                self.last_lines.append(said)
        return line, level

    def _traceback(self, line: str, level: str) -> str:
        """The last line of a Python traceback names the cause, without any
        level of its own: "OSError: [Errno 28] No space left on device"."""
        if "Traceback (most recent call last)" in line and level == ERROR:
            self._in_traceback = True
        elif self._in_traceback and line.strip():
            text = line
            stamp = _STAMP_RX.match(text)
            if not stamp and text[:1] not in (" ", "\t"):
                self._in_traceback = False
                return ERROR
            if stamp:
                self._in_traceback = False
        return level

    def causes(self) -> list:
        """What to quote when the install failed: the errors; without any,
        the warnings and how the output ended."""
        if self.errors:
            return list(self.errors)[-6:]
        warnings = list(self.warnings)[-4:]
        return warnings + [x for x in self.last_lines if x not in warnings]


# ─────────────────────────────────────────── what became of DPDK

DPDK_OK, DPDK_FAILED, DPDK_SKIPPED = "ok", "failed", "skipped"
# Not asked for, but there from before: the reason is then a whole sentence
# about it, "The DPDK that was already on this server was kept[, but: ...]".
DPDK_KEPT = "kept"
_KEPT_RX = re.compile(r"\bkept\b")

# Printed by the client's own start command when the package's installer has
# no --with-dpdk option yet.
UNSUPPORTED_REASON = "this server package can't install DPDK"

_NOT_SAID = "the installer did not say why"

# The client's start command puts this in front of a run that is about DPDK
# alone. Who follows that run after a restart of the client can't tell from
# the installer's result lines, which look the same.
ONLY_DPDK_MARK = "Only DPDK is installed now. netgen stays as it is."


@dataclass(frozen=True)
class DpdkResult:
    state: str          # DPDK_OK, DPDK_FAILED, DPDK_SKIPPED or DPDK_KEPT
    # Completes "not ready, because ...". With DPDK_OK: which card of the
    # server DPDK can't use, as a whole sentence.
    reason: str = ""


def _as_reason(text: str) -> str:
    """"No internet on the server." -> "no internet on the server"."""
    text = " ".join((text or "").split()).strip("\"'").rstrip(".")
    if len(text) > 1 and text[0].isupper() and text[1].islower():
        text = text[0].lower() + text[1:]
    return text


@dataclass(frozen=True)
class Results:
    server_failed: bool = False
    dpdk: Optional[DpdkResult] = None   # None = the log says nothing about it
    only_dpdk: bool = False             # the run was about DPDK alone
    server_ok: bool = False             # the installer said so
    server_reason: str = ""             # why it failed, whole sentences


def parse_results(text: str) -> Results:
    """Read the NETGEN-RESULT lines; for the older wheel installer, which
    has none, the lines it writes about DPDK. The last word counts."""
    server, why, dpdk = "", "", None
    for raw in (text or "").splitlines():
        line = clean(raw).strip()
        m = _RESULT_RX.search(line)
        if m:
            part, value, reason = m.group(1), m.group(2), _as_reason(m.group(3))
            if part == "server":
                server, why = value, " ".join((m.group(3) or "").split())
            elif part == "dpdk":
                if value == "ok":
                    dpdk = DpdkResult(DPDK_OK, reason)
                elif value == "no-internet":
                    dpdk = DpdkResult(
                        DPDK_FAILED, reason or "the server has no internet connection")
                elif value == "skipped":
                    dpdk = DpdkResult(
                        DPDK_KEPT if _KEPT_RX.search(reason) else DPDK_SKIPPED, reason)
                else:
                    dpdk = DpdkResult(DPDK_FAILED, reason or _NOT_SAID)
            continue
        card = _WHEEL_CARD_RX.search(line)
        if card and dpdk is not None and dpdk.state == DPDK_OK:
            dpdk = DpdkResult(DPDK_OK, _as_reason(card.group(1)))
            continue
        dpdk = _wheel_line(line) or dpdk
    return Results(server not in ("", "ok"), dpdk, ONLY_DPDK_MARK in (text or ""),
                   server == "ok", "" if server == "ok" else why)


def upgrade_reason(text: str) -> str:
    """The last word of netgen-upgrade: why it failed, or what did not work
    besides. "" when it says nothing, as the older ones do."""
    said = ""
    for raw in (text or "").splitlines():
        m = _RESULT_RX.search(clean(raw).strip())
        if m and m.group(1) == "upgrade":
            said = " ".join((m.group(3) or "").split())
    return said


# How each of the older installer's own lines about DPDK reads. In the
# order of the installer, so a later line may correct an earlier one.
_WHEEL_LINES = (
    (re.compile(r"DPDK install exited rc=(-?\d+)"), DPDK_FAILED,
     "its installer stopped with error {0}. Details: "
     "/var/log/netgen-install-dpdk.log on the server"),
    (re.compile(r"DPDK install reported success but tx_worker binary\s+missing"),
     DPDK_FAILED, "its traffic program was not built. Details: "
     "/var/log/netgen-install-dpdk.log on the server"),
    (re.compile(r"DPDK install skipped: "), DPDK_FAILED,
     "its install script is missing on the server"),
    (re.compile(r"DPDK install skipped \(--no-dpdk\)"), DPDK_SKIPPED, ""),
    (re.compile(r"✓ DPDK prereqs install completed"), DPDK_FAILED,
     "only its Linux packages were installed, as ticked"),
    (re.compile(r"✓ tx_worker binary present"), DPDK_OK, ""),
)


# Newer wheel installers sum it up in their last lines, as information if
# DPDK was left out on purpose and as a warning if it went wrong.
_WHEEL_SUMMARY_RX = re.compile(r"DPDK is (?:(installed)$|not installed: (.*)$)", re.IGNORECASE)
# The line after "DPDK is installed", if there is a card that it can't use.
_WHEEL_CARD_RX = re.compile(r"-\s*WARNING\s*-\s*(DPDK can't use the .*)$")


def _wheel_line(line: str) -> Optional[DpdkResult]:
    m = _WHEEL_SUMMARY_RX.search(line)
    if m:
        if m.group(1):
            return DpdkResult(DPDK_OK)
        return DpdkResult(DPDK_SKIPPED if level_of(line) == NORMAL else DPDK_FAILED,
                          _as_reason(m.group(2)) or _NOT_SAID)
    for rx, state, reason in _WHEEL_LINES:
        m = rx.search(line)
        if m:
            return DpdkResult(state, reason.format(*m.groups()))
    return None


# grep patterns for exactly the lines parse_results() reads.
RESULT_PATTERNS = ("NETGEN-RESULT", "DPDK install", "DPDK prereqs install",
                   "tx_worker binary present", "DPDK is ", "DPDK can't use the ",
                   ONLY_DPDK_MARK)


def dpdk_later(what: str = "get") -> str:
    return f"To {what} it later: Tools > DPDK > Setup DPDK."


def _kept_with_trouble(result: Optional[DpdkResult]) -> bool:
    return result is not None and result.state == DPDK_KEPT and ", but" in result.reason


def dpdk_sentence(result: Optional[DpdkResult], wanted: Optional[bool],
                  not_asked: str = "", already: bool = False,
                  partly: bool = False) -> List[str]:
    """What the box at the end says about DPDK, as lines. ``wanted``: True /
    False, or None when this client did not start the install and can't
    know. ``not_asked``: why the client did not even ask for it.
    ``already`` / ``partly``: DPDK was there before the install, complete or
    with something missing."""
    state, reason = (result.state, result.reason) if result is not None else ("", "")
    if state == DPDK_OK:
        return ["DPDK: installed."] + ([f"But {reason}."] if reason else [])
    if state == DPDK_KEPT:
        lines = [f"DPDK: {reason}."]
        if not_asked:
            lines.append(f"Nothing was added to it, because {not_asked}.")
        if wanted or not_asked or _kept_with_trouble(result):
            lines.append(dpdk_later("complete"))
        return lines
    why = not_asked or reason
    missed = bool(wanted or not_asked or state == DPDK_FAILED)
    if missed and not why:
        why = ("the installer skipped it" if result is not None
               else "the install log does not mention it")
    if already:
        if missed:
            return [f"DPDK: was already installed. It was not updated, because {why}.",
                    dpdk_later("update")]
        return ["DPDK: was already installed, unchanged" + (f" ({why})." if why else ".")]
    if wanted is None and result is None and not missed:
        return []
    # A failure can come after DPDK itself was installed: no memory for it, or
    # a program that does not start.
    lacking = ("still incomplete" if partly else
               "not ready" if state == DPDK_FAILED else "not installed")
    return [f"DPDK: {lacking}, " + (f"because {why}." if why else "as chosen."),
            dpdk_later("complete" if partly else "get")]


def dpdk_shortfall(result: Optional[DpdkResult], wanted: Optional[bool],
                   already: bool = False) -> str:
    """For the title of that box: what is not as asked for, else ""."""
    state = result.state if result is not None else ""
    if state == DPDK_OK:
        return "DPDK can't use every card" if result.reason else ""
    if not (wanted or state == DPDK_FAILED or _kept_with_trouble(result)):
        return ""
    return "DPDK not updated" if already or state == DPDK_KEPT else "without DPDK"
