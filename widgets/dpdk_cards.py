"""What the DPDK windows have in common: the list to choose a card from, the
question before a card is taken from Linux, and colours for their texts."""
from __future__ import annotations

import html
from typing import List, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QPalette
from PyQt5.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox, QLabel, QMessageBox,
    QVBoxLayout,
)

from utils.dpdk_orchestrator import (
    classify_iface_driver, has_dpdk_driver, is_management_card, link_text,
    pick_default_bind_target, why_not_usable,
)

# For a light window and for a dark one.
_COLORS = {
    "ok": ("#166534", "#4ade80"),
    "bad": ("#b91c1c", "#f87171"),
    "warn": ("#92400e", "#fbbf24"),
    "busy": ("#1d4ed8", "#93c5fd"),
    "note": ("#475569", "#a8b3c2"),
}


def color(kind: str, widget=None) -> str:
    """The colour for a text of this kind that can be read in the window."""
    palette = widget.palette() if widget else QApplication.palette()
    return _COLORS[kind][palette.color(QPalette.Window).lightness() < 128]


def colored(kind: str, text: str, widget=None) -> str:
    """``text`` is HTML."""
    return f"<span style='color:{color(kind, widget)};'>{text}</span>"


def checks_html(answer: dict, widget=None) -> str:
    """What the server needs before an install: the verdict, then one line
    for each thing."""
    marks = {"ok": ("✓", "ok"), "note": ("i", "note"), "warn": ("!", "warn"),
             "stop": ("✗", "bad")}
    lines = []
    for row in answer.get("checks") or []:
        mark, kind = marks.get(row.get("state"), marks["note"])
        text = (f"{colored(kind, f'<b>{mark}</b>', widget)} "
                f"<b>{html.escape(str(row.get('name') or ''))}:</b> "
                f"{html.escape(str(row.get('text') or ''))}")
        if row.get("fix"):
            text += colored("note", f"<br>&nbsp;&nbsp;&nbsp;"
                                    f"{html.escape(str(row['fix']))}", widget)
        lines.append(text)
    summary = html.escape(str(answer.get("summary") or ""))
    return "<br>".join([colored(
        "ok" if answer.get("can_start") else "bad", f"<b>{summary}</b>",
        widget), *lines])


def host_of(server_url: str) -> str:
    """"192.0.2.1:5050" of "http://192.0.2.1:5050/"."""
    return str(server_url or "").split("://", 1)[-1].rstrip("/")


def card_name(card: dict) -> str:
    """The Linux name, also for a card that DPDK owns ("eno1 (DPDK)")."""
    return (card.get("_pre_bind_name") or card.get("name")
            or card.get("interface") or "").strip().lstrip("• ").strip()


def card_facts(card: dict) -> List[str]:
    """Speed and addresses, as far as the server says them."""
    return [fact for fact in (_speed(card), *_addresses(card)) if fact]


def _addresses(card: dict) -> List[str]:
    found = []
    for key in ("ipv4", "ipv6"):
        value = card.get(key) or []
        found += [value] if isinstance(value, str) else list(value)
    return [str(a) for a in found if a]


def _speed(card: dict) -> str:
    speed = card.get("speed_mbps")
    if not isinstance(speed, int) or speed <= 0:
        return ""
    return f"{speed / 1000:g} Gb/s" if speed >= 1000 else f"{speed} Mb/s"


def card_text(card: dict, management_iface: Optional[str] = None) -> str:
    """One row of the list of cards."""
    kind = classify_iface_driver(card)
    was = card.get("previous_driver") if kind == "bound" else ""
    parts = [
        card.get("name") or card.get("interface") or "",
        f"was {was}" if was else str(card.get("driver") or "—"),
        link_text(card), _speed(card), *_addresses(card)[:1],
        {"bound": "BOUND", "bifurcated": "needs no bind"}.get(kind),
        "MGMT" if is_management_card(card, management_iface) else "",
        "" if has_dpdk_driver(card) else "no DPDK driver",
    ]
    return " · ".join(p for p in parts if p)


def choose_card(parent, cards: List[dict], *,
                management_iface: Optional[str] = None,
                selected: Optional[str] = None) -> Optional[dict]:
    """Let the user choose a card of this server, or None. ``selected`` is
    the port that is selected in the server tree: it is proposed when DPDK
    can use it."""
    listed = [c for c in cards if isinstance(c, dict) and card_name(c)
              and classify_iface_driver(c) != "virtual"]
    names = [card_name(c) for c in listed]
    proposed = pick_default_bind_target(
        listed, management_iface=management_iface)
    if selected in names:
        card = listed[names.index(selected)]
        if not why_not_usable(card, management_iface) \
                and not is_management_card(card, management_iface):
            proposed = selected

    dialog = QDialog(parent)
    dialog.setWindowTitle("Choose a card")
    dialog.setMinimumWidth(440)
    dialog.setMaximumWidth(640)
    layout = QVBoxLayout(dialog)
    text = QLabel(
        "The card for DPDK traffic. <b>NVIDIA/Mellanox</b> cards need no "
        "bind: they stay with their Linux driver. Cards from Intel, Broadcom "
        "or AMD are bound to DPDK, and Linux cannot use them meanwhile. "
        "<b>MGMT</b> marks the card that keeps the server reachable.")
    text.setWordWrap(True)
    layout.addWidget(text)
    combo = QComboBox()
    combo.setMaximumWidth(620)
    # A long row must not make the window wider.
    combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(40)
    combo.view().setTextElideMode(Qt.ElideRight)
    for card, name in zip(listed, names):
        combo.addItem(card_text(card, management_iface), name)
        combo.setItemData(combo.count() - 1, combo.itemText(combo.count() - 1),
                          Qt.ToolTipRole)
    if proposed in names:
        combo.setCurrentIndex(names.index(proposed))
    layout.addWidget(combo)
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    buttons.button(QDialogButtonBox.Ok).setEnabled(bool(listed))
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    if dialog.exec_() != QDialog.Accepted or combo.currentIndex() < 0:
        return None
    return listed[combo.currentIndex()]


def ask(parent, title: str, text: str, more: str, yes: str,
        no: str = "Cancel") -> bool:
    """A question about something that ends the work of others or cannot be
    undone here. Return and Escape mean no."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle(title)
    box.setText(text)
    box.setInformativeText(more)
    go_on = box.addButton(yes, QMessageBox.AcceptRole)
    stay = box.addButton(no, QMessageBox.RejectRole)
    box.setDefaultButton(stay)
    box.setEscapeButton(stay)
    box.exec_()
    return box.clickedButton() is go_on


def ask_to_go_on(parent, name: str, answer) -> bool:
    """The server did not bind a card that is in use. True when the user wants
    that all the same: the request then goes out again with "force"."""
    answer = answer or {}
    if answer.get("_status_code") != 409 or not answer.get("can_force") \
            or answer.get("code") != "BIND_UNSAFE":
        return False
    return ask(parent, "The Card Is in Use",
               f"<b>{html.escape(name)} was not bound.</b>",
               f"{answer.get('error')}\n\nBind it anyway?", "Bind anyway")


def ask_to_bind(parent, card: dict, way_back: str) -> bool:
    """Before a card is taken from Linux. ``way_back`` says how to undo it."""
    name = card_name(card)
    gone = _addresses(card)
    lost = (f"Its {'address' if len(gone) == 1 else 'addresses'} "
            f"{', '.join(gone)} {'goes' if len(gone) == 1 else 'go'} away.\n\n"
            if gone else "")
    return ask(
        parent, "Bind the card to DPDK?",
        f"<b>Bind {html.escape(name)} to DPDK?</b>",
        f"Linux cannot use this card until you give it back. This stays so "
        f"after a reboot.\n\n{lost}To give it back: {way_back}.",
        "Bind to DPDK")
