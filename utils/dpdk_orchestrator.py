"""DPDK remediation orchestrator — pure-logic core that the
'Setup DPDK' / 'Quick Start Wizard' / 'Blast a Flow' GUI flows
all share (v0.3.11).

Why this module exists: pre-v0.3.11 the user had to chain ~9 menu
clicks in the right order to go from a fresh server to a stream
running on DPDK: install → IOMMU → VFIO modules → hugepages →
interface bind → device → stream → start. Each step exposed its
own dialog and failure mode. This module collapses the recipe into
a single declarative pipeline.

The orchestrator is **pure-logic** — it owns the decision tree
("given this status, what's the next action?") but knows nothing
about Qt. The GUI shells wrap it with QProgressDialog / QWizard
and translate ``Action`` instances into HTTP calls to the existing
``/api/dpdk/*`` and ``/api/admin/install_dpdk`` endpoints.

Design rules:

  * Pure data — dataclasses, no requests. The HTTP layer is the
    caller's. This file unit-tests cleanly without network or Qt.
  * Idempotent — every action is safe to skip if already satisfied.
    The orchestrator filters out already-satisfied actions before
    handing the plan to the GUI.
  * Reboot-aware — IOMMU enabling needs a kernel cmdline change +
    reboot. ``Action.needs_reboot=True`` signals the GUI to pause
    and prompt the operator.
  * Single chokepoint for defaults — hugepage count, IOMMU mode,
    NIC selection heuristics live here, not scattered across the
    GUI files. One place to tune.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


# ─────────────────────────────────── defaults

# Default hugepage allocation: 1024 × 2 MB = 2 GB. Enough for a
# single tx_worker driving a 10 G NIC at line-rate (Mellanox guides
# recommend ~512 MB hugepage memory per port; 2 GB covers four
# ports with room for the DPDK rings + mbuf pool). Smaller hosts
# (<8 GB RAM) get a downgrade — see `recommended_hugepages()`.
DEFAULT_HUGEPAGES_2MB = 1024

# IOMMU defaults — passthrough mode (`iommu=pt`) is what vfio-pci
# wants for NICs we control directly. Without `pt` the IOMMU
# walks every DMA which costs throughput.
DEFAULT_IOMMU_MODE = "pt"


# ─────────────────────────────────── action model

class ActionKind(str, Enum):
    """The set of remediations the orchestrator can prescribe.

    String-valued so it serializes cleanly into logs / progress
    dialogs without a custom encoder.
    """
    INSTALL_DPDK = "install_dpdk"
    ENABLE_IOMMU = "enable_iommu"
    LOAD_VFIO = "load_vfio"
    ALLOCATE_HUGEPAGES = "allocate_hugepages"
    BIND_INTERFACE = "bind_interface"


@dataclass
class Action:
    """One remediation step.

    The GUI uses ``label`` for the progress text, ``kind`` to dispatch
    to the right HTTP endpoint, ``body`` as the POST payload, and
    ``needs_reboot`` to decide whether to pause after running.
    """
    kind: ActionKind
    label: str
    endpoint: str            # relative URL e.g. "/api/dpdk/hugepages"
    method: str = "POST"
    body: Dict[str, Any] = field(default_factory=dict)
    needs_reboot: bool = False
    # The status flag(s) this action satisfies. After running, the
    # GUI re-fetches /api/dpdk/status and re-runs `plan()`; this lets
    # us verify the action actually achieved its goal instead of
    # trusting the HTTP 200.
    satisfies_keys: List[str] = field(default_factory=list)
    # v0.5.18: human-readable duration estimate shown in the wizard so
    # operators know what they're getting into. Example values:
    # "5-10 min" (DPDK build), "<1 sec" (modprobe), "few sec + REBOOT"
    # (IOMMU). Empty string = no estimate displayed.
    eta: str = ""


# ─────────────────────────────────── decision tree

def recommended_hugepages(total_ram_bytes: Optional[int] = None) -> int:
    """Pick a sensible hugepage count.

    Default is 1024 × 2 MB (=2 GB) — enough for line-rate on a few
    10 G NICs. Downgrade to 512 (=1 GB) on hosts with <8 GB RAM
    visible to avoid OOMing the rest of the system. The caller can
    pass `total_ram_bytes` from /proc/meminfo via the server-side
    `/api/dpdk/recommend` endpoint; when None, returns the default.
    """
    if total_ram_bytes is not None and total_ram_bytes < (8 * 1024**3):
        return 512
    return DEFAULT_HUGEPAGES_2MB


def with_true_iommu(answer: Any) -> Any:
    """An answer of /api/dpdk/status in which iommu_enabled is what the
    kernel does. A server says there also "enabled" when it was only asked
    for at boot, for released clients, and the truth in iommu_active."""
    if isinstance(answer, dict) and "iommu_active" in answer:
        answer["iommu_enabled"] = answer["iommu_active"]
    return answer


# What DPDK itself needs on a server, whatever card is used: the key of
# /api/dpdk/status and the words for people.
_SOFTWARE_PARTS = (
    ("dpdk_installed", "the DPDK libraries"),
    ("tx_worker_exists", "the DPDK sender (tx_worker)"),
    ("hugepages_configured", "reserved memory (hugepages)"),
)
# What only a card needs that must leave its Linux driver. NVIDIA/Mellanox
# cards keep theirs and need none of it.
_VFIO_PARTS = (
    ("iommu_enabled", "IOMMU"),
    ("vfio_loaded", "vfio"),
    ("vfio_pci_loaded", "vfio-pci"),
)
VFIO_PART_KEYS = tuple(key for key, _ in _VFIO_PARTS)
ONLY_VFIO_CARDS = "only cards from Intel, Broadcom or AMD need it"


def missing_software(status: Optional[Dict[str, Any]]) -> List[str]:
    """What DPDK itself still needs on this server, in plain words. Empty:
    the software is complete. Cards do not count: binding one is a later
    choice of the user, not a missing install."""
    status = status or {}
    return [words for key, words in _SOFTWARE_PARTS if not status.get(key)]


def hugepages_in_use(status: Optional[Dict[str, Any]]) -> str:
    """"8192 set, 0 free" when other programs have them all and DPDK can't
    start, else "". Older servers don't say how many are free."""
    status = status or {}
    count = status.get("hugepages_available")
    return f"{count} set, 0 free" \
        if count and status.get("hugepages_free") == 0 else ""


def missing_for_vfio_cards(status: Optional[Dict[str, Any]]) -> List[str]:
    """What a card that DPDK takes over (Intel, Broadcom, AMD) still needs
    from this server."""
    status = status or {}
    return [words for key, words in _VFIO_PARTS if not status.get(key)]


def card_needs_vfio(iface: Dict[str, Any]) -> bool:
    """Must this card leave its Linux driver before DPDK can use it?"""
    return classify_iface_driver(iface) in ("bindable", "bound")


def is_management_card(iface: Dict[str, Any],
                       management_iface: Optional[str] = None) -> bool:
    """The card that keeps the server reachable: the server says so, or the
    user named it."""
    name = _bare(iface.get("name") or iface.get("interface") or "")
    return bool(iface.get("management")
                or (management_iface and name == _bare(management_iface)))


def usable_cards(
    interfaces: Optional[List[Dict[str, Any]]],
    management_iface: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """The cards that DPDK can use at all: no software interfaces, not the
    management card, none without a DPDK driver."""
    return [
        i for i in interfaces or []
        if isinstance(i, dict)
        and classify_iface_driver(i) != "virtual"
        and has_dpdk_driver(i)
        and not is_management_card(i, management_iface)
    ]


def _known_cards(status, interfaces, management_iface):
    """The usable cards, or None when nobody knows them. An empty list in
    the status answer means "not known": servers without the DPDK tools
    could not list their cards there."""
    if interfaces is None:
        interfaces = (status or {}).get("interfaces") or None
    if interfaces is None:
        return None
    return usable_cards(interfaces, management_iface)


def vfio_needed(
    status: Optional[Dict[str, Any]],
    interfaces: Optional[List[Dict[str, Any]]] = None,
    *,
    card: Optional[Dict[str, Any]] = None,
    management_iface: Optional[str] = None,
) -> Optional[bool]:
    """Must this server have IOMMU and vfio? None: its cards are not known.

    With `card`, that card decides. Without one: only if no card can send
    without them. With both kinds of cards it is asked for once the user
    picks a card that needs it, so nobody reboots a server for nothing.
    """
    if card is not None:
        return card_needs_vfio(card)
    cards = _known_cards(status, interfaces, management_iface)
    if cards is None:
        return None
    return bool(cards) and all(card_needs_vfio(c) for c in cards)


def missing_parts(
    status: Optional[Dict[str, Any]],
    interfaces: Optional[List[Dict[str, Any]]] = None,
    *,
    card: Optional[Dict[str, Any]] = None,
    management_iface: Optional[str] = None,
) -> List[str]:
    """Everything this server still needs, in plain words. The one answer
    that the chip, the dialogs and the wizard go by."""
    missing = missing_software(status)
    in_use = hugepages_in_use(status)
    if in_use:
        missing.append(f"free hugepages ({in_use})")
    if vfio_needed(status, interfaces, card=card,
                   management_iface=management_iface):
        missing += missing_for_vfio_cards(status)
    driver = missing_linux_driver(card) if card else ""
    if driver:
        missing.append(f"the Linux driver of the card ({driver})")
    return missing


def part_state(
    status: Dict[str, Any],
    key: str,
    interfaces: Optional[List[Dict[str, Any]]] = None,
    *,
    card: Optional[Dict[str, Any]] = None,
    management_iface: Optional[str] = None,
) -> Optional[bool]:
    """For a line with a tick or a cross: True there, False missing, None
    off but no card here is known to need it."""
    if status.get(key):
        return True
    if key in VFIO_PART_KEYS and not vfio_needed(
            status, interfaces, card=card, management_iface=management_iface):
        return None
    return False


def missing_linux_driver(card: Dict[str, Any]) -> str:
    """The Linux driver that this card needs for DPDK and does not have, or
    "". Only NVIDIA/Mellanox cards need one: DPDK sends through it, so
    without it, or bound to vfio-pci, they cannot send."""
    driver = str(card.get("driver") or "").strip().lower()
    if not is_nvidia_card(card) or not driver \
            or driver in _BIFURCATED_DRIVERS:
        return ""
    kernel = str(card.get("kernel_driver") or card.get("previous_driver")
                 or "").strip().lower()
    return kernel if kernel in _BIFURCATED_DRIVERS else "mlx5_core"


def why_not_usable(card: Dict[str, Any],
                   management_iface: Optional[str] = None) -> str:
    """Why DPDK can never use this card, whatever is set up, or "". Asked
    before the steps for a card, so nobody reboots a server for nothing."""
    if not has_dpdk_driver(card):
        return "DPDK has no driver for it"
    if card_needs_vfio(card) and classify_iface_driver(card) != "bound" \
            and is_management_card(card, management_iface):
        return ("it is the management card: binding it to DPDK would cut "
                "you off from the server")
    return ""


def can_send(status: Optional[Dict[str, Any]], card: Dict[str, Any]) -> bool:
    """Can DPDK send on this card right now?"""
    if missing_software(status) or missing_linux_driver(card):
        return False
    if not card_needs_vfio(card):
        return classify_iface_driver(card) == "bifurcated"
    return (classify_iface_driver(card) == "bound"
            and not missing_for_vfio_cards(status))


def is_dpdk_ready(
    status: Optional[Dict[str, Any]],
    interfaces: Optional[List[Dict[str, Any]]] = None,
    *,
    card: Optional[Dict[str, Any]] = None,
    management_iface: Optional[str] = None,
) -> bool:
    """True when DPDK is complete on this server and a card can send.

    ``card`` asks about that card only. ``interfaces`` is the answer of
    ``/api/dpdk/interfaces``; without it the list in ``status`` counts. An
    NVIDIA/Mellanox card can send with its Linux driver. Any other card must
    be bound to vfio-pci, with IOMMU on. When nobody knows the cards, the
    software alone decides.
    """
    if missing_software(status) or hugepages_in_use(status):
        return False
    if card is not None:
        return can_send(status, card)
    cards = _known_cards(status, interfaces, management_iface)
    return cards is None or any(can_send(status, c) for c in cards)


def card_hint(
    status: Optional[Dict[str, Any]],
    interfaces: Optional[List[Dict[str, Any]]] = None,
    *,
    management_iface: Optional[str] = None,
) -> str:
    """One sentence about what a card may still need although DPDK itself is
    complete, or "" when no card here needs more."""
    missing = ", ".join(missing_for_vfio_cards(status))
    if not missing:
        return ""
    cards = _known_cards(status, interfaces, management_iface)
    if cards is not None and not any(card_needs_vfio(c) for c in cards):
        return ""
    if cards and all(card_needs_vfio(c) for c in cards):
        return f"The cards of this server also need: {missing}."
    return (f"Cards from Intel, Broadcom or AMD also need: {missing}. "
            f"NVIDIA/Mellanox cards work as they are.")


def reboot_note(status: Optional[Dict[str, Any]]) -> str:
    """Says that the server waits for a reboot, and why, or ""."""
    status = status or {}
    if not status.get("reboot_needed"):
        return ""
    reasons = [str(r).strip() for r in status.get("reboot_reasons") or []]
    reasons = "; ".join(r for r in reasons if r)
    return ("The server waits for a reboot"
            + (f": {reasons}." if reasons else "."))


def answer_error(data: Optional[Dict[str, Any]], err: Any = "") -> str:
    """Why a request did not work, in the server's own words, or "".

    The HTTP worker reports only lost connections as ``err``. A server that
    says no (409 for the management card, 401, 500 ...) answers normally:
    its status code is in ``_status_code`` and its reason in ``error`` or
    ``message``.
    """
    if err:
        return str(err)
    if not isinstance(data, dict):
        return "The server did not answer."
    code = data.get("_status_code")
    refused = isinstance(code, int) and not 200 <= code < 300
    if not refused and data.get("success") is not False \
            and data.get("ok") is not False:
        return ""
    reason = str(data.get("error") or data.get("message") or "").strip()
    # The scripts of the server write what went wrong to their output.
    said = [line.strip() for line in _COLOURS.sub(
        "", str(data.get("output") or "")).splitlines() if line.strip()]
    wrong = [line.split("]", 1)[1].strip() for line in said
             if line.startswith(("[✗]", "[!]"))]
    said = [line for line in wrong or said[-3:] if line and line not in reason]
    if said:
        reason = "\n".join(filter(None, [reason, *said]))
    if reason:
        return reason
    return (f"The server answered with error {code}." if refused
            else "The server could not do it and gave no reason.")


def status_error(data: Optional[Dict[str, Any]], err: Any = "") -> str:
    """Why an answer of /api/dpdk/status can't be used, or "".

    Servers up to 0.5.427 answer 500 with this name in the text as long as
    tx_worker is missing. That is a server without DPDK, not an error.
    """
    error = answer_error(data, err)
    return "" if "tx_worker_path_found" in error else error


def install_error(data: Optional[Dict[str, Any]], err: Any = "") -> str:
    """Why the install could not be asked about, or "". "success" is left
    out: there it says how the install ended, not how the request went."""
    if isinstance(data, dict):
        data = {k: v for k, v in data.items() if k not in ("success", "ok")}
    return answer_error(data, err)


def install_checks(data: Optional[Dict[str, Any]],
                   err: Any = "") -> Optional[Dict[str, Any]]:
    """The answer of /api/admin/install_checks, or None when there is none:
    a server up to 0.5.428 has no such check, its installer finds out."""
    if err or not isinstance(data, dict) \
            or not isinstance(data.get("checks"), list):
        return None
    return data


def install_reason(log: Any, kind: str = "DPDK") -> str:
    """Why the install ended as it did, from the last line of its log
    ("DPDK-RESULT failed reason=..."), or ""."""
    found = re.findall(rf"^{kind}-RESULT \S+ reason=(.*)$",
                       _COLOURS.sub("", str(log or "")), re.MULTILINE)
    return found[-1].strip() if found else ""


def install_runs_already(data: Optional[Dict[str, Any]]) -> bool:
    """Was a new install refused because this same install is running? The
    answer names its log then; for another install it names no "log_path"."""
    return (isinstance(data, dict) and data.get("_status_code") == 409
            and bool(data.get("log_path")))


# install_dpdk.sh ends with this when it worked and the server must reboot.
INSTALL_NEEDS_REBOOT = 75
_COLOURS = re.compile(r"\x1b\[[0-9;]*m")


def set_hugepages(actions: List[Action], count: int,
                  size_kb: int = 2048) -> bool:
    """Use this number of hugepages in the step for them. The user can still
    change it after the plan was made, or when the server refused a number.
    False when these steps have none."""
    size = "1GB" if size_kb == 1048576 else "2MB"
    steps = [a for a in actions if a.kind == ActionKind.ALLOCATE_HUGEPAGES]
    for step in steps:
        step.label = f"Allocate {count} × {size} hugepages"
        step.body = {"num_pages": count, "page_size": size}
    return bool(steps)


def too_few_hugepages(answer: Optional[Dict[str, Any]]) -> str:
    """The server's sentence when it could set aside only a part of the
    pages, or "". It answers "success" then too."""
    answer = answer if isinstance(answer, dict) else {}
    got, asked = answer.get("actual_allocated"), answer.get("requested")
    if not isinstance(got, int) or not isinstance(asked, int) or got >= asked:
        return ""
    return str(answer.get("message") or
               f"Only {got} of {asked} hugepages could be set aside.")


def hugepages_set(status: Dict[str, Any]) -> str:
    """What stands in place of the number when there is no step for it."""
    count = status.get("hugepages_available")
    there = f"{count} × {status.get('hugepage_size') or '2MB'}, " \
        if count else ""
    there += "0 free, " if hugepages_in_use(status) else ""
    return f"{there}set already (change it on the admin page of the server)"


def plan(
    status: Dict[str, Any],
    *,
    hugepages: Optional[int] = None,
    hugepage_size_kb: Optional[int] = None,
    iommu_mode: str = DEFAULT_IOMMU_MODE,
    cpu_vendor: Optional[str] = None,
    interfaces: Optional[List[Dict[str, Any]]] = None,
    card: Optional[Dict[str, Any]] = None,
    management_iface: Optional[str] = None,
) -> List[Action]:
    """Return the ordered list of actions needed to make DPDK ready.

    Order matters: install must complete before binding can work;
    IOMMU before VFIO module load (else `vfio-pci` falls back to
    `noiommu` mode which is dangerous); hugepages before the first
    `tx_worker` invocation; bind LAST so the operator can pick a
    NIC after everything else is in place.

    The function filters out already-satisfied steps based on
    ``status`` — for a server that already has DPDK installed and
    IOMMU on, only the missing steps make it into the returned
    plan. Bind is intentionally always included as a placeholder
    even when the user has bound NICs, because the GUI flow lets
    the operator add another bind; the bind dialog itself decides
    whether to no-op.

    :param status: parsed JSON from ``GET /api/dpdk/status``.
    :param hugepages: override the default 2 MB hugepage count.
    :param iommu_mode: "pt" (passthrough, default) or "" (full).
    :param cpu_vendor: "intel" / "amd" — server discovers this via
        ``/api/dpdk/cpu-vendor``. When None, the IOMMU action's
        endpoint payload omits the vendor and lets the server pick.
    :param interfaces: the answer of ``GET /api/dpdk/interfaces``. IOMMU
        and vfio are planned only if no card here can send without them.
        When the cards are not known, both are planned.
    :param card: the card the user picked; it alone decides about IOMMU
        and vfio then.
    :param management_iface: the card that must stay with Linux.
    """
    if status is None:
        status = {}
    out: List[Action] = []
    with_vfio = vfio_needed(
        status, interfaces, card=card, management_iface=management_iface,
    ) is not False

    # 1. Install DPDK runtime + tx_worker. The install_dpdk.sh
    # script handles both — and runs apt-get if libdpdk-dev is
    # missing. ~5-10 min on a fresh Ubuntu host.
    if not (status.get("dpdk_installed") and status.get("tx_worker_exists")):
        out.append(Action(
            kind=ActionKind.INSTALL_DPDK,
            label="Install DPDK runtime + build tx_worker",
            endpoint="/api/admin/install_dpdk",
            method="POST",
            body={
                # install_dpdk.sh --auto skips the interactive prompts.
                "auto": True,
            },
            needs_reboot=False,
            satisfies_keys=["dpdk_installed", "tx_worker_exists"],
            eta="5-10 min (apt + DPDK clone + meson + ninja)",
        ))

    # 2. IOMMU. Required for vfio-pci to attach NICs. Touches the
    # kernel cmdline (update-grub) — REQUIRES REBOOT to take effect.
    # The orchestrator pauses here and the GUI prompts the operator.
    if with_vfio and not status.get("iommu_enabled"):
        iommu_body: Dict[str, Any] = {
            "enable": True,
            "mode": iommu_mode,
        }
        if cpu_vendor:
            iommu_body["cpu_vendor"] = cpu_vendor
        out.append(Action(
            kind=ActionKind.ENABLE_IOMMU,
            label=(
                f"Enable IOMMU in kernel cmdline "
                f"(mode={iommu_mode or 'full'}) — reboot required"
            ),
            endpoint="/api/dpdk/iommu",
            method="POST",
            body=iommu_body,
            needs_reboot=True,
            satisfies_keys=["iommu_enabled"],
            eta="<5 sec + REBOOT (~1-2 min for host to come back)",
        ))

    # 3. Load vfio + vfio-pci modules. modprobe-based; takes effect
    # immediately. No-op if the modules are builtin (some custom
    # kernels), but the server-side handler is idempotent.
    if with_vfio and not (
            status.get("vfio_loaded") and status.get("vfio_pci_loaded")):
        out.append(Action(
            kind=ActionKind.LOAD_VFIO,
            label="Load vfio + vfio-pci kernel modules",
            endpoint="/api/dpdk/load_modules",
            method="POST",
            body={},
            needs_reboot=False,
            satisfies_keys=["vfio_loaded", "vfio_pci_loaded"],
            eta="<1 sec (modprobe)",
        ))

    # 4. Allocate hugepages. /sys/kernel/mm/hugepages tunable —
    # takes effect immediately, persists until reboot (the install
    # script also wires it into /etc/sysctl.d for persistence).
    #
    # v0.3.11: payload shape MUST match the server's existing
    # /api/dpdk/hugepages handler: `num_pages` (int) +
    # `page_size` (string: "2MB" or "1GB"). The Configure
    # Hugepages dialog has used this contract since v0.2.x; the
    # orchestrator now matches it. Sending `count`/`size_kb`
    # made the server return {"error": "num_pages required"}
    # and the step always failed.
    #
    # NOTE: as of v0.3.11 the server only supports "2MB" — the
    # 1GB path returns 400 ("Unsupported page size"). The dialog
    # disables the 1GB radio with a tooltip until server-side
    # support lands. We still accept hugepage_size_kb=1048576
    # here so when the server is upgraded, no client change is
    # needed.
    if not status.get("hugepages_configured"):
        memory = Action(
            kind=ActionKind.ALLOCATE_HUGEPAGES,
            label="",
            endpoint="/api/dpdk/hugepages",
            method="POST",
            needs_reboot=False,
            satisfies_keys=["hugepages_configured"],
            eta="<2 sec (write /sys + persist to /etc/sysctl.d)",
        )
        set_hugepages([memory], hugepages or recommended_hugepages(),
                      hugepage_size_kb or 2048)
        out.append(memory)

    # 5. Bind interface. ALWAYS included — even if there are bound
    # NICs already, the GUI may want to bind another one. The bind
    # step is special: the orchestrator emits it as a placeholder
    # (no body fields filled in) and the GUI pops a NIC picker
    # dialog to populate `body["interface"]` before running. We
    # don't mark it `satisfies_keys=["interfaces"]` because there's
    # no single status flag for "at least one NIC bound" — the
    # GUI's post-run re-poll computes that from the interfaces list.
    out.append(Action(
        kind=ActionKind.BIND_INTERFACE,
        label="Choose a card and bind it if it needs that",
        endpoint="/api/dpdk/bind",
        method="POST",
        body={},  # GUI fills in "interface" before running
        needs_reboot=False,
        satisfies_keys=[],
        eta="<5 sec (per NIC) + GUI picker time",
    ))

    return out


# ─────────────────────────────────── driver classification

# Software/virtual interfaces that DPDK can't bind. Two signals:
# (1) driver name in the kernel module set below; (2) interface
# name prefix (some virtual ifaces don't report a driver string in
# /sys, or report an empty one). Either match → exclude from bind
# candidates.
#
# The list is conservative — only include names/drivers we're
# certain are unbindable. Real NIC drivers like `igb`, `bnxt`,
# `i40e` are NOT here; they go through the standard vfio-pci
# pathway.
_VIRTUAL_DRIVERS = frozenset({
    "bridge", "bonding", "tun", "veth", "dummy", "gre", "vxlan",
    "wireguard", "openvswitch", "macvlan", "macvtap", "ipvlan",
    "team", "vrf",
})
_VIRTUAL_NAME_PREFIXES = (
    "lo",         # loopback
    "br",         # linux bridge (br0, br-mgmt, …)
    "bond",       # link-aggregation
    "vnet",       # libvirt VM nics on the host
    "tun",        # tun
    "tap",        # tap
    "veth",       # container peer
    "dummy",      # dummy iface
    "gre",        # gre tunnel
    "wg",         # wireguard
    "vxlan",      # vxlan iface
    "ovs-",       # openvswitch
    "tmfifo",     # bluefield management interconnect
    "docker",     # docker0
    "virbr",      # libvirt bridge
)

# Mellanox / NVIDIA bifurcated drivers — DPDK's mlx4/mlx5 PMD runs
# alongside the kernel driver via RDMA verbs. NO vfio-pci bind
# needed. The dpdk_bind.sh script already skips the rebind for
# these; this constant is the GUI's mirror of that policy.
_BIFURCATED_DRIVERS = frozenset({
    "mlx4_core", "mlx5_core",
})
# Linux drivers whose cards DPDK cannot use. The server refuses to bind them
# with the same list (_NO_PMD_DRIVERS in run_tgen_server.py).
_NO_DPDK_DRIVERS = frozenset({
    "tg3", "e1000", "e100", "r8169", "atlantic",
})
# PCI vendor ID for Mellanox/NVIDIA — fallback signal when the
# server's interfaces payload reports the vendor but not the
# driver name (older /api/dpdk/interfaces parsers did this).
_BIFURCATED_VENDOR_IDS = frozenset({"15b3"})


def _bare(name: str) -> str:
    return (name or "").strip().lstrip("• ").strip()


def has_dpdk_driver(iface: Dict[str, Any]) -> bool:
    """False for cards that no DPDK program can use, bound or not."""
    drivers = {str(iface.get(k) or "").strip().lower()
               for k in ("driver", "kernel_driver", "previous_driver")}
    return (iface.get("pmd_supported") is not False
            and not drivers & _NO_DPDK_DRIVERS)


def link_text(iface: Dict[str, Any]) -> str:
    """"up", "down" or "?". Newer servers send the link as a dict."""
    link = iface.get("link")
    if isinstance(link, dict):
        carrier = link.get("carrier")
        link = iface.get("link_state") or (
            "?" if carrier is None else "up" if carrier else "down")
    return str(link or iface.get("link_state") or "?").strip().lower()


def is_nvidia_card(iface: Dict[str, Any]) -> bool:
    """NVIDIA/Mellanox, by driver or vendor."""
    if str(iface.get("driver") or "").strip().lower() in _BIFURCATED_DRIVERS:
        return True
    vendor = str(iface.get("vendor_id") or iface.get("vendor") or "") \
        .strip().lower().lstrip("0x")
    return vendor in _BIFURCATED_VENDOR_IDS or "mellanox" in vendor


def classify_iface_driver(iface: Dict[str, Any]) -> str:
    """Return one of: 'virtual' / 'bifurcated' / 'bindable' / 'bound'.

    The GUI uses this to render the NIC picker:
      * 'virtual'    — hide from the picker (can't bind).
      * 'bifurcated' — show with "no bind needed" badge; bind step
                       is a no-op for these.
      * 'bound'      — show with "ALREADY BOUND" badge; ditto.
      * 'bindable'   — normal candidate, will be POSTed to bind.

    Defensive on missing/malformed input — returns 'bindable' when
    we can't tell, so the operator at least sees the NIC. The bind
    call itself will surface any error from the server.
    """
    if not isinstance(iface, dict):
        return "bindable"
    driver = str(iface.get("driver") or "").strip().lower()
    name = _bare(iface.get("name") or iface.get("interface") or "")
    vendor = str(
        iface.get("vendor_id") or iface.get("vendor") or "",
    ).strip().lower().lstrip("0x")

    # Already bound to vfio-pci — terminal state, don't classify
    # as bindable.
    if "vfio" in driver:
        return "bound"

    # Bifurcated Mellanox/NVIDIA — by driver OR vendor ID.
    if driver in _BIFURCATED_DRIVERS:
        return "bifurcated"
    if vendor and (vendor in _BIFURCATED_VENDOR_IDS or "mellanox" in vendor):
        return "bifurcated"

    # Virtual / software ifaces — by driver OR name prefix. The name
    # check is a safety net for `lo` / `bridge` style ifaces whose
    # driver field is empty in some parser outputs.
    if driver in _VIRTUAL_DRIVERS:
        return "virtual"
    if name in ("lo", ):
        return "virtual"
    for prefix in _VIRTUAL_NAME_PREFIXES:
        if name.startswith(prefix) and not name.startswith(
            ("brcm", "broad", "bond_master_doesnt_exist"),
        ):
            # Stop short-prefix collisions with real drivers.
            # 'br' would match 'broadcom-style' names if any
            # ever existed; we whitelist known prefixes above to
            # avoid that bite.
            return "virtual"

    return "bindable"


def is_unbindable_virtual(iface: Dict[str, Any]) -> bool:
    return classify_iface_driver(iface) == "virtual"


def is_bifurcated_nic(iface: Dict[str, Any]) -> bool:
    return classify_iface_driver(iface) == "bifurcated"


# ─────────────────────────────────── bind-history merge

def augment_with_bind_history(
    interfaces: List[Dict[str, Any]],
    history: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Decorate vfio-pci-bound interfaces, and those without a driver,
    with their pre-bind kernel name. Returns a new list — input is not
    mutated.

    Why: ``/api/dpdk/interfaces`` reports vfio-bound NICs with no
    iface name (the kernel forgets the name once the driver detaches),
    so the picker shows ``0000:22:00.0 · (no interface) · vfio-pci``
    which is correct but useless — the operator can't tell which NIC
    that BDF used to be. ``/api/admin/bind_history`` records the
    pre-bind name on every bind; this function joins the two so
    bound rows render as ``eno8303 (DPDK) · was tg3 · …``.

    The server's admin portal at ``/admin`` does this same join client-
    side in JS; this helper mirrors that logic for the Qt picker.

    :param interfaces: list of iface dicts from ``/api/dpdk/interfaces``.
    :param history: ``{pci_bdf: {"name": "eno8303", "kernel_driver":
        "tg3", "bound_at": "…"}}`` from ``/api/admin/bind_history``.
    :returns: new list with `name` rewritten for bound NICs whose former
        name is known. Also sets ``previous_driver`` so the picker
        can show "was tg3" alongside the current "vfio-pci".
    """
    history = history or {}
    out: List[Dict[str, Any]] = []
    for i in interfaces or []:
        if not isinstance(i, dict):
            out.append(i)
            continue
        driver_l = str(i.get("driver", "")).lower()
        is_bound = "vfio" in driver_l
        # PCI BDF lives under several possible keys depending on the
        # parser version. dpdk-devbind.py output uses "0000:bb:dd.f";
        # check both `pci` (newer) and `bdf` (older).
        pci = (i.get("pci") or i.get("bdf") or "").strip()
        entry = history.get(pci) or {}
        # Newer servers send the name along with the card.
        pre_name = (i.get("former_name") or entry.get("name") or "").strip()
        # A card without any driver has no name either.
        if not is_bound and "(no interface)" not in str(i.get("name")):
            pre_name = ""
        if not pre_name:
            out.append(i)
            continue
        copy = dict(i)
        # Annotate the name so the operator sees both the recognised
        # iface and the "(DPDK)" hint that it's no longer kernel-
        # owned. Keep the raw `name` field too — some callers (e.g.
        # the bind-step short-circuit for re-binding) need the
        # canonical no-DPDK form.
        copy["name"] = f"{pre_name} (DPDK)" if is_bound else pre_name
        copy["_pre_bind_name"] = pre_name
        # Surface the previous kernel driver so the picker can show
        # "was tg3" — useful for telling identical-looking NICs apart.
        prev_drv = entry.get("kernel_driver") or ""
        if prev_drv and not copy.get("previous_driver"):
            copy["previous_driver"] = prev_drv
        out.append(copy)
    return out


# ─────────────────────────────────── NIC picker heuristic

def pick_default_bind_target(
    interfaces: List[Dict[str, Any]],
    *,
    management_iface: Optional[str] = None,
) -> Optional[str]:
    """From the server's interface list, suggest a NIC to bind.

    Rules (most specific first):

      1. Already-vfio-bound NICs are SKIPPED — already done.
      2. Virtual / software ifaces are SKIPPED — `lo`, `br*`,
         `bond*`, `vnet*`, `tun*`, `tap*`, `veth*`, etc. Binding
         them is meaningless (no PMD).
      3. NICs that match `management_iface` are SKIPPED — binding
         it would disconnect the client.
      4. Bifurcated NICs (Mellanox mlx4/mlx5) get a special role:
         they're returned as the preferred default IF nothing else
         scores higher, but the GUI knows they don't need an actual
         bind call.
      5. Of what's left, pick the first NIC whose ``link`` is "up"
         and that has no IP assigned (typical DPDK target shape).
      6. Falls back to first non-virtual non-management entry.
      7. Returns None if no candidate exists.
    """
    if not interfaces:
        return None

    mgmt = _bare(management_iface or "")

    candidates = []
    for i in interfaces:
        if not isinstance(i, dict):
            continue
        name = _bare(i.get("name") or i.get("interface") or "")
        if not name:
            continue
        # Rule 1: skip already-bound.
        cls = classify_iface_driver(i)
        if cls == "bound":
            continue
        # Rule 2: skip virtual.
        if cls == "virtual":
            continue
        # Rule 3: skip management, and cards that DPDK cannot use.
        if is_management_card(i, mgmt) or not has_dpdk_driver(i):
            continue
        candidates.append(i)

    if not candidates:
        return None

    # Rule 5: prefer up + no-IP.
    for i in candidates:
        link_up = link_text(i) == "up"
        has_ip = bool(i.get("ipv4") or i.get("ipv6") or i.get("address"))
        if link_up and not has_ip:
            return _bare(i.get("name") or i.get("interface") or "")

    # Rule 6: fallback.
    first = candidates[0]
    return _bare(first.get("name") or first.get("interface") or "")
