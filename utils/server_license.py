"""The license, checked by the netgen server.

DPDK, RDMA, RFC 2544 and Netgen AI need one. The client says so already, but
everybody who reaches the server can use its API without the client.

What counts is the license of the one who asks: the client sends it along,
signed by the license server, in the header HEADER. Without one it is that of
this server: a license key that was activated here, for scripts, or a free
trial, which begins with the first use.

Only what starts something is checked. To stop, to read, to set up and to
uninstall needs no license.
"""
import datetime as dt
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List

from utils import license as licenses
from utils.license import AI, DPDK, NAMES, RDMA, RFC2544

logger = logging.getLogger(__name__)

HEADER = "X-Netgen-License"

# Off until the license server sends the signed license ("license_proof", see
# license_online): without it nobody who signs in could show one. The setting
# can turn the check on before that, for a test, and never off.
CHECKED = False
SETTING = "NETGEN_LICENSE_CHECK"

_STARTS = {"/api/rdma/perftest/start": RDMA, "/api/admin/dpdk/rx/start": DPDK,
           "/api/rfc2544/start": RFC2544}

_trial_lock = threading.Lock()

# Instead of a license, for a call of this server to itself: an RFC 2544 test
# starts its streams so, and was checked when it began. Not a text, which
# somebody could send.
OWN_CALL = object()


def checked() -> bool:
    return CHECKED or os.environ.get(SETTING, "").strip().lower() in ("1", "true", "yes", "on")


def needed_by_call(rule: str, method: str, body: Any) -> List[str]:
    """What this call uses. Streams say it themselves: licenses.needed_by()"""
    if method not in ("POST", "PUT"):
        return []
    if rule.startswith("/api/ai/"):     # without what sets the AI up
        return [] if rule == "/api/ai/settings" or rule.startswith("/api/ai/ollama") else [AI]
    found = [_STARTS[rule]] if rule in _STARTS else []
    if rule == "/api/rfc2544/start" and (not isinstance(body, dict) or body.get("dpdk_enable", True)):
        found.append(DPDK)
    return found


def _day(date) -> str:
    return f"{date.day} {date:%b %Y}"


def _command() -> str:
    """netgen-cli as it can be called here: an installed server has it beside
    its Python and not in the PATH."""
    beside = Path(sys.executable).with_name("netgen-cli")
    return str(beside) if beside.is_file() else "netgen-cli"


def _of_this_server() -> licenses.License:
    with _trial_lock:
        mine = licenses.load()
        if mine.reason == "no license" and licenses.can_start_trial():
            mine = licenses.start_trial()
            logger.warning(f"[LICENSE] the free trial of this server begins: {mine.reason}, until {mine.end_date}")
        return mine


def why_not(features: Iterable[str], shown: Any = "") -> str:
    """Why these can't be used, as text for the user, or "". shown: the
    license that came with the request, or OWN_CALL"""
    features = list(features)
    if not features or not checked() or shown is OWN_CALL:
        return ""
    theirs = licenses.shown(shown)
    lic = theirs if theirs.is_valid else _of_this_server()
    missing = [NAMES[one] for one in features if not lic.is_feature_licensed(one)]
    if not missing:
        return ""
    what = " and ".join(missing)
    if lic.is_valid:
        return f"{'Your license' if lic is theirs else 'The license of this server'} does not include {what}."
    if shown:
        why = f"yours is not accepted: {theirs.reason}"
        if "expired" in theirs.reason:
            why += f" (the date on this server is {_day(dt.date.today())})"
    elif lic.is_trial() and lic.end_date:
        why = f"the free trial of this server ended on {_day(lic.end_date)}"
    else:
        why = "this server has none" + ("" if lic.reason == "no license" else f": {lic.reason}")
    return (f"{what} {'needs' if len(missing) == 1 else 'need'} a license, and {why}. Sign in with your license in "
            "the client, under Help > License Status…, or activate a license key on the server: "
            f"{_command()} license activate --token KEY")


def state() -> Dict[str, Any]:
    """The license of this server itself, for its console and for scripts"""
    lic = licenses.load()
    trial, until = lic.is_trial() and not lic.jwt_token, lic.end_date
    if lic.is_valid:
        text = f"{'Free trial' if trial else 'License key'}{f', until {_day(until)}' if until else ''}"
    elif lic.reason == "no license":
        text = (f"None yet. The free trial of {licenses.TRIAL_DAYS} days begins when somebody without a license "
                "uses DPDK, RDMA, RFC 2544 or Netgen AI.")
    else:
        text = f"The free trial ended on {_day(until)}" if trial and until else f"Not valid: {lic.reason}"
    return {"checked": checked(), "valid": lic.is_valid, "trial": trial, "text": text,
            "until": until.isoformat() if until else None,
            "includes": [name for one, name in NAMES.items() if lic.is_feature_licensed(one)],
            "fingerprint": licenses.machine_fingerprint()}
