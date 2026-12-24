"""Which cards count as the management card (first added in v0.2.76).

Binding, switching off or resetting that card locks operators out of
their own server. These tests feed `ip` output to the helper functions;
tests/test_admin_console_guards.py covers the endpoints.
"""

from types import SimpleNamespace

import pytest

from utils import dpdk_bind_safety as safety
from utils.dpdk_bind_safety import (
    DEFAULT_ROUTE, SSH_SESSION, THIS_CONNECTION, SafetyCheckError,
    collect_default_route_ifaces, collect_management_ifaces,
    collect_ssh_client_iface, protected_iface,
)


@pytest.fixture(autouse=True)
def no_ipv6(monkeypatch):
    monkeypatch.setattr(safety, "IF_INET6", "/does/not/exist")


def ip(**answers):
    """`run` that answers `ip` by the word after the options."""
    def run(cmd):
        words = " ".join(cmd)
        for part, out in answers.items():
            if part.replace("_", " ") in words:
                return SimpleNamespace(stdout=out, returncode=0)
        return SimpleNamespace(stdout="", returncode=0)
    return run


DEFAULT = "default via 10.0.0.1 dev eno1 proto static metric 100\n"
BACK = "10.0.0.5 via 10.0.0.1 dev eno1 src 10.0.0.42 uid 0\n"


# ──────────────────────────────────────────────────── is it protected?
def test_a_test_card_is_not_protected():
    cards = collect_management_ifaces(run=ip(show_default=DEFAULT))
    assert protected_iface(["ens1f0"], cards) is None


def test_the_card_of_the_default_route_is():
    cards = collect_management_ifaces(run=ip(show_default=DEFAULT))
    assert protected_iface(["eno1"], cards) == "eno1"
    assert cards["eno1"] == DEFAULT_ROUTE


def test_the_card_of_the_ssh_session_is():
    cards = collect_management_ifaces(
        ssh_client_env="10.0.0.5 54321 22", run=ip(route_get=BACK))
    assert cards == {"eno1": SSH_SESSION}


def test_the_callers_own_connection_is_the_reason_given_first():
    cards = collect_management_ifaces(
        remote_addr="10.0.0.5", ssh_client_env="10.0.0.5 54321 22",
        run=ip(route_get=BACK, show_default=DEFAULT))
    assert cards["eno1"] == THIS_CONNECTION


def test_names_from_a_form_may_be_empty_or_padded():
    cards = {"eno1": DEFAULT_ROUTE}
    assert protected_iface(["", "   ", None], cards) is None
    assert protected_iface(["  eno1  "], cards) == "eno1"
    # `ip link` writes a VLAN as name@card.
    assert protected_iface(["eno1@if3"], cards) == "eno1"


# ───────────────────────────────────────────── default routes
def test_default_route_card_is_read_from_ip_route():
    assert collect_default_route_ifaces(
        run=ip(show_default=DEFAULT)) == {"eno1": DEFAULT_ROUTE}


def test_the_default_route_of_a_dhcp_client_is_not_the_servers():
    """dhclient-script counts up from the metric for more than one router."""
    client = ("default via 10.30.0.1 dev vlan30 metric 4242000\n"
              "default via 10.30.0.2 dev vlan30 metric 4242001\n")
    for own in ("", DEFAULT, "default via 10.1.0.1 dev eno1 metric 100\n",
                "default via 10.1.0.1 dev eno1 metric 42420000\n"):
        assert collect_default_route_ifaces(run=ip(show_default=client + own)) \
            == ({"eno1": DEFAULT_ROUTE} if own else {})


def test_a_server_without_a_default_route_has_none():
    assert collect_default_route_ifaces(run=ip()) == {}


def test_a_command_that_fails_is_not_the_same_as_no_route():
    def raise_oops(_cmd):
        raise OSError("ip not found")
    with pytest.raises(SafetyCheckError):
        collect_default_route_ifaces(run=raise_oops)
    with pytest.raises(SafetyCheckError):
        collect_default_route_ifaces(run=lambda _cmd: SimpleNamespace(
            stdout="", stderr="nope", returncode=1))


# ──────────────────────────────────────────── SSH session
def test_ssh_card_is_read_from_ip_route_get():
    assert collect_ssh_client_iface(
        "10.0.0.5 54321 22", run=ip(route_get=BACK)) == "eno1"


@pytest.mark.parametrize("env", [None, "", "   "])
def test_no_ssh_session_protects_nothing(env):
    assert collect_ssh_client_iface(env, run=ip()) is None
