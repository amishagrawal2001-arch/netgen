"""v0.5.110: rx_worker spawn outcome must be surfaced in the
start response so the operator sees fallback reasons in the UI
instead of having to tail server logs.

`_maybe_start_dpdk_rx_for_stream` returns a structured dict —
{requested, actual, reason, pid} — and `/api/traffic/start`
folds it into each started_streams entry as rx_engine_requested,
rx_engine_actual, rx_engine_fallback_reason. The client renders
a "DPDK RX fallback" dialog when actual != requested.

Tests:
  • Scapy stream → requested=False, actual=scapy, reason=None
  • DPDK stream + pci_bdf lookup fails → actual=scapy + reason
  • DPDK stream + binary missing → actual=scapy + reason
  • DPDK stream + spawn succeeds → actual=dpdk + pid

We mock the manager registry start() so the tests don't need
the rx_worker binary or a real PCI BDF on the host.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def test_scapy_stream_returns_no_op_outcome():
    """rx_engine != 'dpdk' → no spawn attempted, deterministic
    no-op outcome dict."""
    from run_tgen_server import _maybe_start_dpdk_rx_for_stream

    result = _maybe_start_dpdk_rx_for_stream(
        stream_id="s1",
        rx_interface="eth0",
        stream_data={"rx_engine": "scapy"},
    )
    assert result == {
        "requested": False,
        "actual": "scapy",
        "reason": None,
        "pid": None,
    }


def test_dpdk_stream_with_unresolvable_pci_bdf_falls_back():
    """The srv06 case: rx_engine='dpdk' but iface_to_pci_bdf
    returns None (kernel-bound iface that doesn't expose its
    device symlink, OR iface that's already vfio-bound and whose
    name nobody noted). Outcome must explain WHY, and what to do
    in the client."""
    from run_tgen_server import _maybe_start_dpdk_rx_for_stream

    with patch("utils.nic_counters.iface_to_pci_bdf", return_value=None):
        result = _maybe_start_dpdk_rx_for_stream(
            stream_id="s1",
            rx_interface="ens2f1np1",
            stream_data={"rx_engine": "dpdk"},
        )
    assert result["requested"] is True
    assert result["actual"] == "scapy"
    assert "doesn't know which card ens2f1np1 is" in result["reason"]
    assert "Setup DPDK" in result["reason"]


def test_dpdk_stream_with_missing_binary_falls_back():
    """rx_worker binary not on $PATH → FileNotFoundError →
    fallback with the hint to install DPDK again."""
    from run_tgen_server import _maybe_start_dpdk_rx_for_stream

    fake_registry = MagicMock()
    fake_registry.start.side_effect = FileNotFoundError(
        "/usr/local/bin/rx_worker"
    )
    fake_registry_factory = MagicMock(return_value=fake_registry)

    with patch(
        "utils.nic_counters.iface_to_pci_bdf",
        return_value="0000:2b:00.0",
    ), patch(
        "utils.dpdk_rx_manager.registry",
        fake_registry_factory,
    ):
        result = _maybe_start_dpdk_rx_for_stream(
            stream_id="s1",
            rx_interface="eth0",
            stream_data={"rx_engine": "dpdk"},
        )
    assert result["requested"] is True
    assert result["actual"] == "scapy"
    assert "rx_worker" in result["reason"]
    assert "install DPDK again" in result["reason"]
    assert result["pid"] is None


def test_dpdk_stream_spawn_succeeds_returns_pid():
    """Happy path: rx_worker spawned, pid returned, actual=dpdk."""
    from run_tgen_server import _maybe_start_dpdk_rx_for_stream

    fake_registry = MagicMock()
    fake_registry.start.return_value = {"pid": 12345}
    fake_registry._handles = {}
    fake_registry_factory = MagicMock(return_value=fake_registry)

    with patch(
        "utils.nic_counters.iface_to_pci_bdf",
        return_value="0000:2b:00.0",
    ), patch(
        "utils.dpdk_rx_manager.registry",
        fake_registry_factory,
    ):
        result = _maybe_start_dpdk_rx_for_stream(
            stream_id="s1",
            rx_interface="eth0",
            stream_data={"rx_engine": "dpdk"},
        )
    assert result["requested"] is True
    assert result["actual"] == "dpdk"
    assert result["pid"] == 12345
    assert result["reason"] is None


def test_dpdk_stream_uses_operator_supplied_pci_bdf_override():
    """When the iface is already vfio-bound, iface_to_pci_bdf
    returns None. The operator can pass rx_pci_bdf in stream
    config; the helper should honor it without re-running the
    sysfs lookup (the lookup would just fail again)."""
    from run_tgen_server import _maybe_start_dpdk_rx_for_stream

    fake_registry = MagicMock()
    fake_registry.start.return_value = {"pid": 99}
    fake_registry._handles = {}
    fake_registry_factory = MagicMock(return_value=fake_registry)

    with patch(
        "utils.nic_counters.iface_to_pci_bdf",
        return_value=None,
    ) as iface_lookup, patch(
        "utils.dpdk_rx_manager.registry",
        fake_registry_factory,
    ):
        result = _maybe_start_dpdk_rx_for_stream(
            stream_id="s1",
            rx_interface="eth0",
            stream_data={
                "rx_engine": "dpdk",
                "rx_pci_bdf": "0000:af:00.1",
            },
        )
    assert result["actual"] == "dpdk"
    assert result["pid"] == 99
    iface_lookup.assert_not_called()  # operator override wins


def test_dpdk_stream_already_running_treated_as_success():
    """Operator clicks Start twice on the same stream → registry
    raises ValueError("already running"). That's idempotent, not
    a fallback; outcome should still be actual=dpdk."""
    from run_tgen_server import _maybe_start_dpdk_rx_for_stream

    fake_registry = MagicMock()
    fake_registry.start.side_effect = ValueError(
        "rx_worker already running for stream s1"
    )
    fake_registry_factory = MagicMock(return_value=fake_registry)

    with patch(
        "utils.nic_counters.iface_to_pci_bdf",
        return_value="0000:2b:00.0",
    ), patch(
        "utils.dpdk_rx_manager.registry",
        fake_registry_factory,
    ):
        result = _maybe_start_dpdk_rx_for_stream(
            stream_id="s1",
            rx_interface="eth0",
            stream_data={"rx_engine": "dpdk"},
        )
    assert result["requested"] is True
    assert result["actual"] == "dpdk"
    assert "already running" in result["reason"]


def test_helper_never_raises_into_caller():
    """The start_traffic loop calls this best-effort — it MUST
    NOT raise, even on completely malformed stream_data.
    Pre-fix v0.5.108 the helper raised AttributeError on
    stream_data["L3"] being a string instead of a dict and
    /api/traffic/start returned 500. Defensive contract:
    return a fallback outcome dict, never raise."""
    from run_tgen_server import _maybe_start_dpdk_rx_for_stream

    # Junk values across every spot the helper reads.
    weird_payloads = [
        {"rx_engine": "dpdk", "protocol_data": "not-a-dict"},
        {"rx_engine": "dpdk", "protocol_data": {"ipv4": "str"}},
        {"rx_engine": "dpdk", "VLAN": ["tagged"]},  # list, not str
    ]
    with patch(
        "utils.nic_counters.iface_to_pci_bdf",
        return_value="0000:2b:00.0",
    ), patch("utils.dpdk_rx_manager.registry") as reg:
        reg.return_value.start.return_value = {"pid": 1}
        for p in weird_payloads:
            result = _maybe_start_dpdk_rx_for_stream(
                stream_id="s1", rx_interface="eth0", stream_data=p,
            )
            assert isinstance(result, dict)
            assert "actual" in result


def _start_on(monkeypatch, management, knows, stream=None):
    """What rx_worker is started with on this card, and the outcome."""
    import run_tgen_server as srv
    fake_registry = MagicMock()
    fake_registry.start.return_value = {"pid": 12345}
    fake_registry._handles = {}
    monkeypatch.setattr("utils.nic_counters.iface_to_pci_bdf", lambda _name: "0000:2b:00.0")
    monkeypatch.setattr("utils.dpdk_rx_manager.registry", lambda: fake_registry)
    monkeypatch.setattr("utils.dpdk_rx_worker.shares_the_card", lambda *_: knows)
    monkeypatch.setattr("utils.dpdk_bind_safety.main_name", lambda name: name)
    monkeypatch.setattr("utils.dpdk_bind_safety.ifaces_for_pci", lambda _pci: {"eth0"})
    monkeypatch.setattr(srv, "_management_ifaces", management)
    outcome = srv._maybe_start_dpdk_rx_for_stream(
        stream_id="s1", rx_interface="eth0", stream_data={"rx_engine": "dpdk", **(stream or {})})
    return outcome, (fake_registry.start.call_args or [None, None])[1]


def _not_readable():
    from utils.dpdk_bind_safety import SafetyCheckError
    raise SafetyCheckError("no ip here")


def test_the_card_that_the_server_is_reached_over_keeps_its_packets(monkeypatch):
    """DPDK took all of them: nobody could reach the server while the stream
    ran, also not to stop it."""
    ours = {"eth0": "the server's default route goes over it"}
    outcome, asked = _start_on(monkeypatch, lambda: ours, knows=True)
    assert outcome["actual"] == "dpdk" and asked["only_ours"] is True
    outcome, asked = _start_on(monkeypatch, lambda: ours, knows=False)
    assert outcome["actual"] == "scapy" and asked is None
    assert "this server is reached over eth0" in outcome["reason"]
    assert "Rebuild DPDK" in outcome["reason"]


def test_another_card_may_be_taken_as_a_whole(monkeypatch):
    others = {"eno1": "the server's default route goes over it"}
    for knows in (True, False):
        outcome, asked = _start_on(monkeypatch, lambda: others, knows)
        assert outcome["actual"] == "dpdk" and asked["only_ours"] is False


def test_a_card_that_can_not_be_checked_is_not_taken_as_a_whole(monkeypatch):
    outcome, asked = _start_on(monkeypatch, _not_readable, knows=True)
    assert outcome["actual"] == "dpdk" and asked["only_ours"] is True


def test_the_receiver_knows_the_protocol(monkeypatch):
    """Else a stream takes the BGP session between the same addresses too."""
    for l4, engine in (("UDP", "dpdk"), ("TCP", "scapy"), ("ICMP", "scapy")):
        _outcome, asked = _start_on(monkeypatch, dict, True, {
            "engine": engine, "protocol_selection": {"L3": "IPv4", "L4": l4}})
        assert asked["l4"] == l4.lower()


def test_what_the_program_is_started_with(monkeypatch):
    """An older one would end at an option that it does not know."""
    from utils import dpdk_rx_worker as rx
    monkeypatch.setattr(rx, "_resolve_rx_worker_bin", lambda: "/bin/rx_worker")
    for knows in (True, False):
        monkeypatch.setattr(rx, "_file_has", lambda _path, option, knows=knows: knows and option == "only-ours")
        said = {}
        monkeypatch.setattr(rx.subprocess, "Popen", lambda cmd, **_kw: said.update(cmd=cmd) or MagicMock(
            stdout=iter(()), stderr=iter(()), pid=1))
        rx.start_rx_worker(stream_id="s", pci_bdf="0000:2b:00.0", l4="udp", only_ours=True)
        assert (said["cmd"][-3:] == ["--l4", "udp", "--only-ours"]) is knows
        assert ("--l4" in said["cmd"]) is knows


def test_a_card_that_takes_no_rule_is_named():
    from utils import dpdk_rx_worker as rx
    handle = rx.RxHandle(proc=MagicMock(), stream_id="s", cmd=[], started_at=0.0)
    handle.link_is_up = True
    assert handle.trouble() is None
    rx._notice(handle, "the card takes no rule for the stream: not supported")
    assert "takes all packets of the RX port" in handle.trouble()


def test_the_receiver_of_an_admin_spares_that_card(monkeypatch):
    import run_tgen_server as srv
    fake = MagicMock()
    fake.start.return_value = {"pid": 5}
    monkeypatch.setattr("utils.dpdk_rx_manager.registry", lambda: fake)
    monkeypatch.setattr("utils.dpdk_bind_safety.ifaces_for_pci", lambda _pci: {"eth0"})
    monkeypatch.setattr("utils.dpdk_bind_safety.main_name", lambda name: name)
    monkeypatch.setattr(srv, "_management_ifaces", lambda: {"eth0": "your connection comes in over it"})
    body = {"stream_id": "look", "pci_bdf": "0000:2b:00.0"}
    with srv.app.test_client() as client:
        for knows, more, code in ((True, {}, 409), (False, {"dst_port": 5}, 409), (True, {"dst_port": 5}, 200)):
            monkeypatch.setattr("utils.dpdk_rx_worker.shares_the_card", lambda *_, knows=knows: knows)
            said = client.post("/api/admin/dpdk/rx/start", json={**body, **more})
            assert said.status_code == code, said.get_json()
    assert fake.start.call_count == 1 and fake.start.call_args[1]["only_ours"] is True
