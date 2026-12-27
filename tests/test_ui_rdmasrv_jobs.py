"""perftest on the server: which port it gets, what it says when it fails,
how long it may wait, and which values a request may have."""
from __future__ import annotations

import os
import socket
import tempfile

import pytest

pytest.importorskip("flask")
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
import run_tgen_server as server                                    # noqa: E402
from tests.fake_perftest import ended, free_port, perftest, wait    # noqa: E402,F401
from utils import rdma_handshake, rdma_perf                         # noqa: E402
from utils.rdma_results import settings_used, why_failed, worker_row    # noqa: E402

GO = {"device": "mlx5_0", "duration": 1, "report_gbits": True}


@pytest.fixture
def api():
    with server.app.test_client() as client:
        yield client


def pair(opts=None, client=None):
    """(server half, client half), both started."""
    opts = {**GO, **(opts or {})}
    half = rdma_perf.start_perftest("server", "send_bw", opts)
    assert half["status"] == "started", half
    other = rdma_perf.start_perftest("client", "send_bw", {
        **opts, "peer_addr": "127.0.0.1", "listen_port": half["listen_port"], **(client or {})})
    assert other["status"] == "started", other
    return half, other


# ─────────────────────────────────── the reason of a failure


def test_the_reason_is_there_with_many_queue_pairs(perftest):
    perftest.breaks("mlx5_0", " Completion with error at client",
                    " Failed status 12: wr_id 0 syndrom 0x81", "scnt=128, ccnt=0")
    said = rdma_perf.start_perftest("server", "send_bw", {**GO, "qp_count": 16})
    assert said["status"] == "error"
    first, second = said["error"].splitlines()[:2]
    assert first.endswith("Completion with error at client")
    assert "syndrom 0x81" in second
    assert "QPN" not in said["error"] and "----" not in said["error"]


@pytest.mark.parametrize("lines", [
    ["Failed to modify QP 17 to RTR", " Unable to Connect the HCA's through the link"],
    ["IB device mlx5_9 not found", " Unable to find the Infiniband/RoCE device"],
    ["", " Found Incompatibility issue with GID types.", " Please Try to use a different IP version."],
    [" Message Size should be between 1 and 2147483647"],
])
def test_the_errors_come_before_the_banner(lines):
    log = [" WARNING: BW peak won't be measured in this run.", *lines,
           "Requested mtu is higher than active mtu ", "Changing to active mtu - 3", "-" * 87]
    log += [f" local address: LID 0000 QPN 0x{n:04x} PSN 0x1" for n in range(40)]
    text = rdma_perf._format_rc_error(1, log)
    assert text.startswith("perftest exited rc=1: " + next(x.strip() for x in lines if x))
    assert "mtu" not in text and "QPN" not in text


def test_the_help_text_is_no_reason(perftest):
    text = rdma_perf._format_rc_error(1, [
        "ib_send_bw: unrecognized option '--rx_depth'", " Invalid Command or flag.", "",
        "Usage:", "  --odp  error, not found, invalid"])
    assert "--rx_depth" in text and "--odp" not in text


def test_a_long_log_keeps_its_start(monkeypatch):
    monkeypatch.setattr(rdma_perf, "_STDOUT_BUFFER_MAX_LINES", 300)
    job = rdma_perf.PerftestJob(
        "j", "client", "send_bw", "ib_send_bw", "mlx5_0", 1, 19000, "192.0.2.1", [], 1, 0, None, None, None)

    class Proc:
        stdout = iter(["Couldn't connect to 192.0.2.1:19000\n"] + ["x\n"] * 2000)

        def wait(self, timeout=None):
            return 1
    rdma_perf._reader_thread(job, Proc())
    assert len(job.stdout_tail) <= 300
    assert "Couldn't connect" in job.error


# ─────────────────────────────────── ports


@pytest.fixture
def held():
    """A program of somebody else that waits on a port."""
    sock = socket.socket()
    sock.bind(("", 0))
    sock.listen(1)
    yield sock.getsockname()[1]
    sock.close()


def test_a_port_that_is_in_use_is_skipped(perftest, held, monkeypatch):
    monkeypatch.setattr(rdma_perf, "_next_port", held)
    monkeypatch.setattr(rdma_perf, "_DEFAULT_BASE_PORT", held)
    assert rdma_perf._allocate_port() != held


def test_the_server_stays_away_from_the_port_of_perftest_itself(perftest):
    assert not rdma_perf._DEFAULT_BASE_PORT <= 18515 < (
        rdma_perf._DEFAULT_BASE_PORT + rdma_perf._PORT_COUNT)


def test_a_given_port_that_is_in_use_is_refused(perftest, api, held):
    said = api.post("/api/rdma/perftest/start", json={
        "role": "server", "test": "send_bw", "listen_port": held, **GO})
    assert said.status_code == 409 and str(held) in said.get_json()["error"]
    assert perftest.starts() == []


def test_started_means_that_the_server_half_waits(perftest):
    half = rdma_perf.start_perftest("server", "send_bw", GO)
    assert half["status"] == "started"
    assert (perftest.home / f"listens-{half['listen_port']}").exists()


def test_a_client_that_ends_at_once_is_not_started(perftest):
    # On a busy computer the pretended perftest needs a while to start.
    said = rdma_perf.start_perftest("client", "send_bw", {
        **GO, "peer_addr": "127.0.0.1", "listen_port": free_port()}, client_secs=20)
    assert said["status"] == "error" and "Couldn't connect to 127.0.0.1" in said["error"]
    assert rdma_perf.get_perftest_job(said["job_id"])["returncode"] == 1


def test_a_client_needs_the_port_of_its_server(perftest):
    said = rdma_perf.start_perftest("client", "send_bw", {**GO, "peer_addr": "127.0.0.1"})
    assert said["status"] == "error" and "listen_port" in said["error"]
    assert perftest.starts() == []


def test_the_kernel_tells_who_listens(tmp_path, monkeypatch):
    tcp = tmp_path / "tcp"
    tcp.write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue\n"
        "   0: 00000000:4A39 00000000:0000 0A 00000000:00000000\n"
        "   1: 0100007F:4A3A 0100007F:1234 01 00000000:00000000\n")
    monkeypatch.setattr(rdma_perf, "_PROC_TCP", (str(tcp), str(tmp_path / "none")))
    assert rdma_perf._is_listening(0x4A39) is True
    assert rdma_perf._is_listening(0x4A3A) is False, "it has its client"
    monkeypatch.setattr(rdma_perf, "_PROC_TCP", (str(tmp_path / "none"),))
    assert rdma_perf._is_listening(0x4A39) is None


# ─────────────────────────────────── MTU, units, other options


@pytest.mark.parametrize("asked, given", [(5, "4096"), (4096, "4096"), (1, "256"), ("3", "1024")])
def test_the_mtu_goes_to_perftest_in_bytes(perftest, asked, given):
    half = rdma_perf.start_perftest("server", "send_bw", {**GO, "mtu": asked})
    assert half["cmd"][half["cmd"].index("-m") + 1] == given


def test_the_report_has_the_mtu_that_was_used(perftest):
    perftest.quick()
    _half, other = pair({"mtu": 5})
    job = ended(other["job_id"])
    assert job["final_mtu_bytes"] == 1024
    used = settings_used({"mtu": "4096 B  (default)"}, job["cmd"], job["final_mtu_bytes"])
    assert used["mtu"] == "1024 B (asked for 4096 B, the port has less)"
    assert settings_used({"mtu": "1024 B"}, job["cmd"], 1024)["mtu"] == "1024 B"


@pytest.mark.parametrize("gbits, rate", [(True, 95.4), (False, 1000 * 2**20 * 8 / 1e9)])
def test_the_rate_is_in_gbps_whatever_perftest_prints(perftest, gbits, rate):
    perftest.quick()
    _half, other = pair({"report_gbits": gbits})
    assert ended(other["job_id"])["final_bw_avg_gbps"] == pytest.approx(rate)


def test_rx_depth_and_ipv6(perftest):
    cmd = rdma_perf._build_perftest_cmd("t", "client", "send_bw", 1, {
        "rx_depth": 256, "peer_addr": "2001:db8::1"})
    assert cmd[cmd.index("--rx-depth") + 1] == "256"
    assert "--ipv6-addr" in cmd and cmd[-1] == "2001:db8::1"
    half = rdma_perf.start_perftest("server", "send_bw", {**GO, "ipv6": True, "rx_depth": 256})
    assert half["status"] == "started" and "--ipv6-addr" in half["cmd"]
    assert "--ipv6-addr" not in rdma_perf._build_perftest_cmd(
        "t", "client", "send_bw", 1, {"peer_addr": "192.0.2.1"})


def test_an_atomic_test_has_no_message_size():
    assert "-s" not in rdma_perf._build_perftest_cmd("t", "server", "atomic_bw", 1, {"msg_size": 65536})


def test_a_latency_test_runs_the_number_of_messages_of_the_request(perftest):
    cmd = rdma_perf._build_perftest_cmd("t", "server", "send_lat", 1, {"duration": 60, "iterations": 50000})
    assert cmd[cmd.index("-n") + 1] == "50000" and "-D" not in cmd
    cmd = rdma_perf._build_perftest_cmd("t", "server", "send_lat", 1, {"duration": 60})
    assert cmd[cmd.index("-n") + 1] == "10000"


# ─────────────────────────────────── wrong values


@pytest.mark.parametrize("name, value", [
    ("ib_port", "0x1"), ("ib_port", "one"), ("ib_port", -1), ("listen_port", "abc"),
    ("listen_port", 70000), ("listen_port", -5), ("qp_count", "x"), ("qp_count", True),
    ("msg_size", 1.5), ("duration", -1), ("iterations", 3), ("mtu", 1500), ("mtu", 9),
    ("cpu_pin", "0;id"), ("tx_depth", [1]), ("gid_index", "three"),
])
def test_a_wrong_number_is_named_and_starts_nothing(perftest, api, name, value):
    said = api.post("/api/rdma/perftest/start", json={"role": "server", "test": "send_bw", **GO, name: value})
    assert said.status_code == 400 and name in said.get_json()["error"]
    assert perftest.starts() == []


@pytest.mark.parametrize("body", [[1], "text", 5])
def test_a_body_that_is_no_object(perftest, api, body):
    said = api.post("/api/rdma/perftest/start", json=body)
    assert said.status_code == 400 and "JSON object" in said.get_json()["error"]


@pytest.mark.parametrize("more, word", [
    ({"perf_extra": ["--out_json_file=/etc/x"]}, "--out_json_file"),
    ({"perf_extra": "--out_json --out_json_file /etc/x"}, "--out_json"),
    ({"perf_extra": ["--run_infinitely"]}, "--run_infinitely"),
    ({"perf_extra": ["-F", "/etc/x"]}, "/etc/x"),
    ({"peer_addr": "--version"}, "peer_addr"),
    ({"peer_addr": "-h"}, "peer_addr"),
    ({"peer_addr": "a b"}, "peer_addr"),
    ({"device": "../../etc"}, "device"),
    ({"device": "mlx5_9"}, "mlx5_9"),
])
def test_what_a_request_may_not_do(perftest, more, word):
    said = rdma_perf.start_perftest("client", "send_bw", {
        **GO, "peer_addr": "127.0.0.1", "listen_port": 19000, **more})
    assert said["status"] == "error" and word in said["error"]
    assert perftest.starts() == []


def test_an_option_that_is_allowed_still_works(perftest):
    half = rdma_perf.start_perftest("server", "send_bw", {**GO, "perf_extra": ["--rate_limit=10", "-F"]})
    assert half["status"] == "started" and "--rate_limit=10" in half["cmd"]


def test_no_program_is_left_when_the_start_breaks_off(perftest, monkeypatch):
    pids = []
    popen = rdma_perf.subprocess.Popen

    def keep(*a, **kw):
        proc = popen(*a, **kw)
        pids.append(proc)
        return proc
    monkeypatch.setattr(rdma_perf.subprocess, "Popen", keep)
    monkeypatch.setattr(rdma_perf, "PerftestJob", lambda *a, **kw: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        rdma_perf.start_perftest("server", "send_bw", GO)
    assert pids[0].wait(5) != 0


# ─────────────────────────────────── limits


def test_a_server_half_without_a_client_ends(perftest, monkeypatch):
    monkeypatch.setattr(rdma_perf, "_CLIENT_WAIT_SECS", .3)
    half = rdma_perf.start_perftest("server", "send_lat", {"device": "mlx5_0"})
    job = ended(half["job_id"], 5)
    assert "no client connected" in job["error"]
    assert not job["stopped"]
    assert "no client connected" in why_failed(job)


def test_a_server_half_with_a_client_is_left_alone(perftest, monkeypatch):
    monkeypatch.setattr(rdma_perf, "_CLIENT_WAIT_SECS", .5)
    half = rdma_perf.start_perftest("server", "write_lat", {"device": "mlx5_0"})
    client = socket.create_connection(("127.0.0.1", half["listen_port"]))
    assert not rdma_perf._jobs[half["job_id"]].ended.wait(1.2)
    client.sendall(b"x")
    assert ended(half["job_id"])["returncode"] == 0
    client.close()


def test_the_wait_is_longer_than_the_test():
    """The halves of a big topology start one after the other."""
    assert rdma_perf._CLIENT_WAIT_SECS >= 60


def test_a_test_that_hangs_ends(perftest, monkeypatch):
    monkeypatch.setattr(rdma_perf, "_CLIENT_WAIT_SECS", .2)
    monkeypatch.setattr(rdma_perf, "_LONGEST_SECS", .3)
    half = rdma_perf.start_perftest("server", "send_lat", {"device": "mlx5_0"})
    hung = socket.create_connection(("127.0.0.1", half["listen_port"]))
    assert "did not end" in ended(half["job_id"], 5)["error"]
    hung.close()


def test_more_tests_than_a_server_takes(perftest, api, monkeypatch):
    monkeypatch.setattr(rdma_perf, "_MAX_RUNNING_JOBS", 1)
    first = rdma_perf.start_perftest("server", "send_bw", GO)
    said = api.post("/api/rdma/perftest/start", json={"role": "server", "test": "send_bw", **GO})
    assert said.status_code == 429 and "already run" in said.get_json()["error"]
    rdma_perf.stop_perftest(first["job_id"])
    assert rdma_perf.start_perftest("server", "send_bw", GO)["status"] == "started"


# ─────────────────────────────────── CPU and memory


@pytest.fixture
def binders(perftest):
    def add(*names):
        for name in names:
            path = perftest.home / "bin" / name
            path.write_text('#!/bin/sh\nwhile [ "${1#*ib_}" = "$1" ]; do shift; done\nexec "$@"\n')
            path.chmod(0o755)
    return add


def test_numactl_binds_the_cpu_itself(perftest, binders):
    binders("numactl", "taskset")
    half = rdma_perf.start_perftest("server", "send_bw", {**GO, "cpu_pin": 7, "numa_pin": 1})
    assert half["cmd"][:4] == ["numactl", "--physcpubind=7", "--membind=1", "--"]
    assert "taskset" not in half["cmd"] and "warning" not in half


def test_without_numactl_the_worker_still_runs(perftest, binders):
    binders("taskset")
    half = rdma_perf.start_perftest("server", "send_bw", {**GO, "cpu_pin": 7, "numa_pin": 1})
    assert half["status"] == "started"
    assert half["cmd"][:3] == ["taskset", "-c", "7"]
    assert "numactl is not installed" in half["warning"]
    assert rdma_perf.get_perftest_job(half["job_id"])["warning"] == half["warning"]


# ─────────────────────────────────── stopped by a person


def test_a_stopped_test_is_not_a_failed_one(perftest):
    half = rdma_perf.start_perftest("server", "send_bw", GO)
    job = rdma_perf.stop_perftest(half["job_id"])["job"]
    assert job["stopped"] and not job["error"] and job["returncode"] != 0
    row = worker_row(job, None)
    assert row["state"] == "stopped" and "stopped" in row["error"]
    failed = {**job, "stopped": False, "error": "Couldn't connect to 192.0.2.1"}
    assert worker_row(failed, None)["state"].startswith("failed")


def test_the_job_list_of_the_window(perftest, monkeypatch):
    pytest.importorskip("PyQt5")
    from widgets.rdma_server_lists import _job_cells
    monkeypatch.setattr(rdma_perf, "_CLIENT_WAIT_SECS", .2)
    lonely = rdma_perf.start_perftest("server", "send_lat", {"device": "mlx5_0"})
    cells = _job_cells(ended(lonely["job_id"], 5))
    assert cells[0].startswith("failed") and "no client connected" in cells[-1]
    assert _job_cells({"stopped": True, "returncode": -15})[0] == "stopped"
    assert _job_cells({"returncode": -15, "error": "perftest exited rc=-15: x"})[0] == "stopped"


def test_a_pair_stays_while_its_test_runs(perftest, monkeypatch):
    rdma_handshake.reset_for_tests()
    half = rdma_perf.start_perftest("server", "send_bw", GO)
    for hid, job in (("runs", half["job_id"]), ("old", "gone")):
        rdma_handshake.register_half(hid, role="server", job_id=job, test="send_bw",
                                     device="mlx5_0", ib_port=1, listen_port=1)
    monkeypatch.setattr(rdma_handshake, "_HANDSHAKE_TTL_SECS", -1)
    assert [r["handshake_id"] for r in rdma_handshake.list_handshakes()] == ["runs"]
    rdma_perf.stop_perftest(half["job_id"])
    assert rdma_handshake.list_handshakes() == []


# ─────────────────────────────────── the list of the devices


def test_each_gid_comes_with_its_index_and_type(perftest, api):
    port = api.get("/api/rdma/devices").get_json()["devices"][0]["ports"][0]
    assert [(g["index"], g["type"], g["address"], g["ndev"]) for g in port["gid_table"]] == [
        (0, "IB/RoCE v1", "fe80::1", "ens1f0np0"), (1, "RoCE v2", "fe80::1", "ens1f0np0"),
        (3, "RoCE v2", "192.0.2.10", "ens1f0np0")]
    assert port["gids"] == [g["gid"] for g in port["gid_table"]], "an older client reads this"
    assert port["mtu"] == 1024


def test_the_mtu_comes_from_ibv_devinfo():
    said = """
	transport:			InfiniBand (0)
		port:	1
			state:			PORT_ACTIVE (4)
			max_mtu:		4096 (5)
			active_mtu:		1024 (3)
		port:	2
			active_mtu:		4096 (5)
"""
    assert rdma_perf._parse_port_mtus(said) == {1: 1024, 2: 4096}


def test_a_soft_card_knows_its_network_card(perftest):
    root = perftest.home / "sys/rxe0"
    (root / "ports/1/gids").mkdir(parents=True)
    (root / "ports/1/gid_attrs/ndevs").mkdir(parents=True)
    (root / "ports/1/gids/0").write_text("fe80:" + "0000:" * 6 + "0002")
    (root / "ports/1/gid_attrs/ndevs/0").write_text("enp3s0\n")
    (root / "parent").write_text("enp3s0\n")
    assert rdma_perf._list_net_ifaces("rxe0") == ["enp3s0"]
    assert rdma_perf._list_net_ifaces("mlx5_0") == ["ens1f0np0"]


def test_the_version_is_asked_once(perftest, monkeypatch):
    monkeypatch.setattr(rdma_perf, "_versions", {})
    asked = []
    monkeypatch.setattr(rdma_perf, "_probe_perftest_version", lambda tools: asked.append(1))
    rdma_perf.perftest_installed(), rdma_perf.perftest_installed()
    assert len(asked) == 1
    assert rdma_perf._extract_version_from_blob("Version: 24.01\n") == "24.01"


def test_the_numbers_of_the_queue_pair_on_roce(perftest):
    perftest.quick()
    _half, other = pair()
    job = ended(other["job_id"])
    assert (job["local_qpn"], job["remote_qpn"]) == ("0x0011", "0x0091")


def test_who_uses_a_card(perftest):
    half = rdma_perf.start_perftest("server", "send_bw", {**GO, "note": "Blast RDMA Flow"})
    (job,) = rdma_perf.running_jobs()
    assert job["net_ifaces"] == ["ens1f0np0"] and job["note"] == "Blast RDMA Flow"
    rdma_perf.stop_perftest(half["job_id"])
    assert rdma_perf.running_jobs() == []
    assert wait(lambda: not rdma_perf.is_running(half["job_id"]))


# ─────────────────────────────────── a server half that nobody reaches


def test_no_answer_ends_the_client_half_soon(perftest, monkeypatch, tmp_path):
    """Linux tries for two minutes, and the window said "Running" meanwhile."""
    perftest.breaks("mlx5_0", "Couldn't connect", only_client=True, after=30)
    table = tmp_path / "tcp"
    table.write_text("  sl  local_address rem_address   st\n"
                     f"   0: 0A0200C0:C350 140200C0:{19000:04X} 02 00000000:00000000\n")
    monkeypatch.setattr(rdma_perf, "_PROC_TCP", (str(table),))
    monkeypatch.setattr(rdma_perf, "_CONNECT_SECS", 0.3)
    said = rdma_perf.start_perftest("client", "send_bw", {
        **GO, "peer_addr": "192.0.2.20", "listen_port": 19000}, client_secs=0)
    job = ended(said["job_id"])
    assert job["error"].startswith("No answer from 192.0.2.20, port 19000, within 0 seconds.")


def test_a_client_half_that_is_connected_goes_on(perftest, monkeypatch):
    monkeypatch.setattr(rdma_perf, "_CONNECT_SECS", 0.1)
    _half, other = pair()
    assert not ended(other["job_id"])["error"]
