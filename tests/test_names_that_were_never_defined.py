"""v0.5.428: some functions used a name that does not exist. Each stopped
with a NameError, and what called it went on without it: a DHCP client without
a loopback address got no interface settings in FRR."""
from __future__ import annotations

import builtins
import symtable
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]


def test_interface_settings_of_a_device_without_any_address(monkeypatch):
    from utils import frr_docker
    it = frr_docker.FRRDockerManager.__new__(frr_docker.FRRDockerManager)
    ran = []
    container = SimpleNamespace(exec_run=lambda cmd, **_k: ran.append(cmd) or SimpleNamespace(
        exit_code=0, output=b""), status="running")
    it.client = SimpleNamespace(containers=SimpleNamespace(get=lambda _n: container))
    errors = []
    monkeypatch.setattr(frr_docker.logger, "error", lambda m, *a, **k: errors.append(m))
    it._configure_interfaces("c", "id-1", {"interface": "eth9", "vlan": "0", "dhcp_mode": "client",
                                           "device_name": "d1", "loopback_ipv4": ""})
    assert not [e for e in errors if "not defined" in str(e)], errors


@pytest.mark.parametrize("path", [
    "utils/frr_docker.py", "utils/dhcp.py", "utils/device_database.py", "widgets/install_server_dialog.py",
    "scripts/tarball/netgen-install", "server/ai_calls.py", "utils/ai_client.py", "utils/ai_server.py",
    *sorted(str(p.relative_to(REPO)) for d in ("utils/ai", "widgets") for p in (REPO / d).glob("*.py")
            if d == "utils/ai" or p.name.startswith("ai_"))])
def test_every_name_exists(path):
    top = symtable.symtable((REPO / path).read_text("utf-8"), path, "exec")
    have = {s.get_name() for s in top.get_symbols()
            if s.is_assigned() or s.is_imported() or s.is_namespace()}
    have |= set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__conditional_annotations__"}
    unknown = set()

    def look(table):
        for s in table.get_symbols():
            if s.is_referenced() and s.is_global() and s.get_name() not in have:
                unknown.add(f"{s.get_name()} in {table.get_name()}")
        for child in table.get_children():
            look(child)
    for child in top.get_children():
        look(child)
    assert not unknown
