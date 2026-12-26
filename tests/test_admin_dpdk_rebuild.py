"""POST /api/admin/install_dpdk: when install_dpdk.sh builds DPDK again.

By itself the script keeps a DPDK that is already on the server. The admin
page sends "rebuild" for its "Rebuild DPDK" button.
"""
import os
import re
import tempfile
from pathlib import Path

import pytest

# Before run_tgen_server opens its database at import.
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(
    tempfile.mkdtemp(prefix="ng_dpdk_rebuild_"), "t.db"))

_SCRIPT = (Path(__file__).resolve().parents[1]
           / "resources" / "dpdk" / "install_dpdk.sh")


@pytest.mark.parametrize("systemd_run", [None, "/usr/bin/systemd-run"])
@pytest.mark.parametrize("body, options", [
    (None, ["--auto", "--with-rdma"]),
    ({"rebuild": False}, ["--auto", "--with-rdma"]),
    ({"rebuild": "false"}, ["--auto", "--with-rdma"]),
    ({"rebuild": True}, ["--auto", "--with-rdma", "--rebuild"]),
])
def test_rebuild_is_passed_to_the_script(
        monkeypatch, tmp_path, systemd_run, body, options):
    import run_tgen_server as server
    started = []

    class Started:
        pid = 1

        def __init__(self, cmd, **_kw):
            started.append(cmd)

        def poll(self):
            return 0

    for key in list(server._ADMIN_INSTALL_STATE):
        monkeypatch.setitem(server._ADMIN_INSTALL_STATE, key, None)
    monkeypatch.setitem(server._ADMIN_INSTALL_RDMA_STATE, "process", None)
    monkeypatch.setattr(server, "_ensure_dpdk_tree_deployed",
                        lambda: str(_SCRIPT))
    monkeypatch.setattr(server, "_systemd_run_available", lambda: systemd_run)
    monkeypatch.setattr(server.subprocess, "Popen", Started)

    answer = server.app.test_client().post(
        "/api/admin/install_dpdk", json=body)
    Path(answer.get_json()["log_path"]).unlink()

    assert answer.get_json()["started"] is True
    cmd = started[0]
    assert cmd[cmd.index(str(_SCRIPT)) + 1:] == options
    assert (cmd[0] == systemd_run) == bool(systemd_run)


def test_the_script_knows_the_options():
    known = re.findall(r"^\s+(--[a-z-]+)(?:\||\))", _SCRIPT.read_text(), re.M)
    assert {"--auto", "--rebuild"} <= set(known)
