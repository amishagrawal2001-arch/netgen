"""The names of the VLAN interfaces that Device Apply makes.

VLAN 30 is ``vlan30``. When that name is taken, because another card has a
VLAN 30 too, it is ``vlan30-ens3f0``. No name is stored: after a reboot the
cards can get their VLANs in another order. So Linux is asked each time.
"""


def vlan_alt_name(vlan_id, parent_iface):
    """The second name that Apply gives VLAN `vlan_id` on this card.

    Linux takes 15 characters at most, so the name of the card is cut:
    `vlan20-ens2f0np` for `ens2f0np0`. Making, reusing and deleting the VLAN
    must all cut it the same way: `vlan20-ens2f0np@ens2f0np0` stayed on a
    server because the deletion looked for the full name.
    """
    name = f"vlan{vlan_id}-{parent_iface}"
    if len(name) <= 15:
        return name
    max_vlan_len = len(f"vlan{vlan_id}-")
    max_parent_len = 15 - max_vlan_len
    if max_parent_len <= 0:
        # No room for the card: the first name it is.
        return f"vlan{vlan_id}"
    return f"vlan{vlan_id}-{parent_iface[:max_parent_len]}"


def _card(value):
    """The card in what a row or a request has: ``TG 0 - Port: ens2f0``."""
    card = str(value or "").strip().strip('"').rstrip(",")
    return (card.rsplit(":", 1)[-1].split() or [""])[-1]


def second_vlan_name(vlan, card):
    """``vlan30-ens3f0`` when VLAN 30 of this card has that name, or gets it
    because ``vlan30`` is on another card. "" when it is ``vlan30``, and when
    there is no VLAN or Linux does not tell."""
    from utils.dhcp import _iface_parent
    from utils.dpdk_bind_safety import SafetyCheckError, main_name
    vlan, card = str(vlan or "0").strip(), _card(card)
    if vlan == "0" or not card or "@" in card:
        return ""
    first, second = f"vlan{vlan}", vlan_alt_name(vlan, card)
    below = _iface_parent(first)
    if below == card or second == first:
        return ""
    if _iface_parent(second) == card:
        return second
    if not below:
        return ""
    try:
        own = main_name(card)       # the card can have more names
    except SafetyCheckError:
        return ""
    return second if own and own != below else ""


def vlan_interface(vlan, card):
    """The interface of VLAN `vlan` on this card, there or not."""
    return second_vlan_name(vlan, card) or f"vlan{vlan}"


def interface_of_device(device):
    """The interface Apply made for this row, which holds the card and the
    VLAN apart. Never the one in its dhcp_config: anybody can write there."""
    card, vlan = _card(device.get("interface")), str(device.get("vlan") or "0")
    if not card or vlan == "0" or "@" in card:
        return card
    return vlan_interface(vlan, card)


def own_name(name, device):
    """`name`, from the settings of the device, or the second name of its
    VLAN: the client writes ``vlan30`` there whatever card it is on.

    Without a name in the settings it is the card. A device with a VLAN is
    not there: its DHCP server was started again on the card itself."""
    vlan, card = str(device.get("vlan") or "0").strip(), _card(device.get("interface"))
    second = second_vlan_name(vlan, card)
    if second or vlan == "0" or not card:
        return second or name
    return f"vlan{vlan}" if _card(name) in ("", card) else name
