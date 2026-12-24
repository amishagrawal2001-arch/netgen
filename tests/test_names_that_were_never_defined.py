"""v0.5.428: three functions used a name that does not exist. Each stopped
with a NameError, and what called it went on without it: no test suite ran,
the test generator never asked the model, and a DHCP client without a
loopback address got no interface settings in FRR."""
from __future__ import annotations

import builtins
import symtable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[1]


def test_the_prompt_for_a_test_script_reaches_the_model():
    from utils.ai.test_plan_generator import TestPlanGenerator
    asked = []
    it = TestPlanGenerator.__new__(TestPlanGenerator)
    it.__dict__.update(use_ai_api=False, ai_client=None, use_local_llm=True)
    it.local_llm = MagicMock()
    for name in ("generate", "chat", "complete", "query"):
        getattr(it.local_llm, name).side_effect = lambda *a, **k: asked.append((a, k)) or ""
    plan = {"title": "BGP", "test_cases": [{"title": "Peer is up", "steps": ["look"]}]}
    try:
        it._llm_generate_pytest(plan)
    except NameError as exc:
        pytest.fail(str(exc))
    except Exception:           # the pretend model gives no useful answer
        pass
    assert asked and "Peer is up" in str(asked[0]) and "{device_name}_device" in str(asked[0])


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


def test_the_report_of_a_test_suite_reaches_the_client(monkeypatch):
    """It was made, and the answer was still "Error running tests: 500"."""
    from dataclasses import asdict

    import flask
    import utils.device_database
    from utils.ai.network_test_framework import NetworkTestFramework
    monkeypatch.setattr(utils.device_database, "DeviceDatabase", lambda *a, **k: SimpleNamespace(
        get_device=lambda _id: {"device_name": "d1", "device_type": "frr_container", "interface": "eth9"}))
    it = NetworkTestFramework()
    ids = list(it.test_cases)[:2]
    assert ids
    report = it.run_test_suite(ids, "id-1", "d1", "mine")
    app = flask.Flask("x")
    with app.test_request_context():
        sent = flask.jsonify(asdict(report)).get_json()
    assert sent["total_tests"] == len(ids)
    states = {r["status"] for r in sent["test_results"]}
    assert states and states <= {"passed", "failed", "skipped", "error"}


@pytest.mark.parametrize("path", ["utils/ai/network_test_framework.py", "utils/ai/test_plan_generator.py",
                                  "utils/frr_docker.py", "utils/dhcp.py", "utils/device_database.py",
                                  "widgets/install_server_dialog.py", "scripts/tarball/netgen-install"])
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
