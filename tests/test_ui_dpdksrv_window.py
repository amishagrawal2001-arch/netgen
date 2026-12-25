"""What the client windows say about giving a card to DPDK and back, and that
the guides name only what is in its menus."""
import re
from pathlib import Path

import pytest

pytest.importorskip("PyQt5")
from tests.test_dpdk_only_what_the_card_needs import (  # noqa: E402,F401
    INSTALLED, INTEL, FakeServer, open_on, pick,
)
from tests.test_ui_dpdkwin_blast import client  # noqa: E402
from tests.test_ui_dpdkwin_menu import PICK  # noqa: E402
from tests.test_ui_dpdkwin_setup import asked  # noqa: E402,F401

IOMMU_ON = {**INSTALLED, "iommu_enabled": True}
IN_USE = ("2 devices run on ens1f0. Stop or move them first. ens1f0 is in "
          "use: VLAN vlan104 (10.4.0.1/24).")
REFUSAL = {"_status_code": 409, "code": "BIND_UNSAFE", "can_force": True,
           "error": IN_USE}
NEIGHBOUR = "In the same IOMMU group and still with Linux: ens1f1 (i40e)."


class Busy(FakeServer):
    """A server whose card is in use until the request says "force"."""

    def answer(self, method, path, body):
        real = super().answer(method, path, body)
        if path != "/api/dpdk/bind":
            return real
        if not body.get("force"):
            return dict(REFUSAL)
        return {"success": True, "warning": NEIGHBOUR}


def test_setup_asks_when_the_card_is_in_use(open_on, pick, asked):  # noqa: F811
    asked.agree = True
    server = Busy(IOMMU_ON, [INTEL])
    d = open_on(server)
    pick.append("ens1f0")
    d.run()
    assert len(asked) == 2 and IN_USE in asked[1][1]
    assert [body.get("force") for _path, body in server.posts] == [None, True]
    assert d.said_ready() and NEIGHBOUR in d.text().replace("&nbsp;", " ")


def test_setup_leaves_the_card_after_a_no(open_on, pick, asked, monkeypatch):  # noqa: F811
    monkeypatch.setattr("widgets.dpdk_cards.ask_to_bind", lambda *a: True)
    for module in ("dpdk_make_ready_dialog", "dpdk_quick_start_wizard"):
        monkeypatch.setattr(f"widgets.{module}.ask_to_bind", lambda *a: True)
    server = Busy(IOMMU_ON, [INTEL])
    d = open_on(server)
    pick.append("ens1f0")
    d.run()
    assert len(asked) == 1 and len(server.posts) == 1
    assert "ens1f0 was not bound" in d.text() and "2 devices" in d.text()
    if d.kind == "dialog":
        # The next card is not forced because this one was asked about.
        asked.agree = True
        pick.append("ens1f0")
        d.run()
        assert [b.get("force") for _p, b in server.posts] == [None, None, True]


def test_the_menu_names_the_neighbour_after_a_bind():
    out = client(PICK + """
choose("ens1f0"); w.bind_interface_to_dpdk(); wait(lambda: BOXES)
say(text=BOXES[0][2])
""", f"""
A["/api/dpdk/interfaces"] = {{"interfaces": [{INTEL!r}]}}
A["/api/dpdk/bind"] = {{"success": True, "warning": {NEIGHBOUR!r}}}
""")
    assert "bound to DPDK successfully" in out["text"]
    assert NEIGHBOUR in out["text"]


# ─────────────────────────────── unbind

FREE = {**INTEL, "name": "0000:18:00.0 (no interface)", "driver": "unknown",
        "former_name": "ens1f0", "status": "unbound", "kernel_driver": ""}
UNBIND = PICK + """
choose("ens1f0"); w.unbind_interface_from_dpdk()
wait(lambda: BOXES); pump(.2)
say(boxes=BOXES, sent=sent("/api/dpdk/unbind"))
"""


def unbind(answer, card=FREE):
    return client(UNBIND, f"""
A["/api/dpdk/interfaces"] = {{"interfaces": [{card!r}]}}
A["/api/dpdk/unbind"] = {answer!r}
""")


def test_a_card_without_a_driver_can_be_given_back():
    """The server finds the driver. The client used to refuse it."""
    out = unbind({"success": True, "driver": "i40e",
                  "had": ["address 10.5.0.5/24", "VLAN vlan104"]})
    assert [b["pci"] for b in out["sent"]] == ["0000:18:00.0"]
    (_kind, title, text), = out["boxes"]
    assert title == "Success" and "is back with Linux (driver i40e)" in text
    assert "not set up again: address 10.5.0.5/24, VLAN vlan104." in text


@pytest.mark.parametrize("answer, says", [
    # This server
    ({"success": False, "driver": "", "reboot_needed": False,
      "message": "DPDK no longer uses ens1f0, but Linux could not take it "
                 "back: the card is free and has no driver."},
     "Linux could not take it back"),
    # Older ones
    ({"success": True, "output": "Bind attempt completed. Current driver: "
                                 "unbound, Expected: i40e"},
     "Unbind it again"),
    ({"success": True, "reboot_needed": True, "output": ""},
     "The server needs a reboot")])
def test_a_card_that_linux_does_not_have_is_no_success(answer, says):
    out = unbind(answer)
    (kind, title, text), = out["boxes"]
    assert (kind, title) == ("warning", "Not Back with Linux")
    assert says in text and "Broadcom" not in text and "rmmod" not in text


# ─────────────────────────────── the guides

def test_the_guides_name_only_what_is_in_the_menu():
    """They sent people to "Configure Hugepages", which is not there."""
    out = client("""
def entries(menu):
    for action in menu.actions():
        yield action.text().strip("★ .")
        if action.menu():
            yield from entries(action.menu())
tools = next(a.menu() for a in w.menuBar().actions() if a.text().replace("&", "") == "Tools")
dpdk = next(a.menu() for a in tools.actions() if a.text() == "DPDK")
say(entries=list(entries(dpdk)))
""")
    assert "Setup DPDK" in out["entries"]
    root = Path(__file__).resolve().parent.parent
    named = {}
    for path in [root / "README.md", *(root / "README_ALL").glob("*.md")]:
        text = " ".join(path.read_text(encoding="utf-8").split())
        for name in re.findall(r"Tools > DPDK > ((?:[A-Z]\w+ ?)+)", text):
            named.setdefault(name.strip(), path.name)
        for gone in ("DPDK Menu → Configure Hugepages",
                     "DPDK Menu → Configure IOMMU"):
            assert gone not in text, path.name
    assert named and set(named) <= set(out["entries"]), named
