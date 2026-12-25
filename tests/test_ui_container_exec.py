"""A command in a container whose end Docker loses must not hold up the server:
Stop, Start and Remove of the device waited for it until a restart."""
import os
import threading
import time
import types

import docker.errors
import pytest
from docker.models.containers import Container

from utils import container_exec


class Api:
    """Docker's side. ``hangs``: exec_start() never comes back."""

    def __init__(self, hangs=False, running=True, pid=None, output=b"done\n", code=0):
        self.hangs, self.running, self.pid = hangs, running, pid
        self.output, self.code = output, code
        self.asked, self.looks, self.free = [], 0, threading.Event()

    def exec_create(self, _id, cmd, **options):
        self.asked.append((cmd, options))
        return {"Id": "exec1"}

    def exec_start(self, _exec_id, **_options):
        if self.hangs:
            self.free.wait(20)
        if isinstance(self.output, Exception):
            raise self.output
        return self.output

    def exec_inspect(self, _exec_id):
        self.looks += 1
        if isinstance(self.running, Exception):
            raise self.running
        return {"Running": self.running, "ExitCode": self.code, "Pid": self.pid}


@pytest.fixture
def container(monkeypatch):
    monkeypatch.setattr(container_exec, "LOOK_EVERY", .02)
    monkeypatch.setattr(container_exec, "LONGEST", .6)
    made = []

    def make(**state):
        api = Api(**state)
        made.append(api)
        one = Container(attrs={"Id": "c1", "Name": "/ostg-frr-dev1", "State": {"Pid": os.getpid()}},
                        client=types.SimpleNamespace(api=api))
        return one, api
    yield make
    for api in made:
        api.free.set()


def ended(monkeypatch, pids):
    """/proc as on Linux: the processes in ``pids`` have ended"""
    real = os.path.exists
    monkeypatch.setattr(container_exec.os.path, "exists", lambda path: (
        path not in {f"/proc/{pid}" for pid in pids} if str(path).startswith("/proc/") else real(path)))


def test_a_command_gives_what_docker_py_gives(container):
    one, api = container(code=3)
    ran = container_exec.exec_run(one, ["ip", "link"], user="root", workdir="/tmp")
    assert (ran.exit_code, ran.output) == (3, b"done\n") and tuple(ran) == (3, b"done\n")
    [(cmd, options)] = api.asked
    assert cmd == ["ip", "link"] and options["user"] == "root" and options["workdir"] == "/tmp"


def test_an_error_of_docker_is_raised_as_before(container):
    one, _api = container(output=docker.errors.APIError("500 Server Error"))
    with pytest.raises(docker.errors.APIError):
        container_exec.exec_run(one, "true")


@pytest.mark.parametrize("lost", ["ended", "container removed", "still running for Docker"])
def test_a_command_whose_end_is_lost_ends_soon(container, monkeypatch, lost):
    monkeypatch.setattr(container_exec, "LONGEST", 20)
    ended(monkeypatch, {4711} if lost == "still running for Docker" else ())
    one, _api = container(hangs=True, pid=4711, running={
        "ended": False, "container removed": docker.errors.NotFound("no such exec"),
        "still running for Docker": True}[lost])
    began = time.monotonic()
    with pytest.raises(container_exec.NoAnswer, match="ostg-frr-dev1.*did not report its end"):
        container_exec.exec_run(one, "vtysh")
    assert time.monotonic() - began < 5


def test_a_command_that_works_on_is_not_given_up(container, monkeypatch):
    """Many routes take their time. It ends after many looks."""
    monkeypatch.setattr(container_exec, "LONGEST", 20)
    ended(monkeypatch, ())
    one, api = container(hangs=True, pid=4711)
    threading.Timer(.4, lambda: (setattr(api, "running", False), api.free.set())).start()
    assert container_exec.exec_run(one, "vtysh").output == b"done\n"
    assert api.looks > container_exec.LOOKS + 1


def test_an_answer_of_docker_that_fails_is_no_proof(container, monkeypatch):
    """Docker is away for a moment, the command works on."""
    monkeypatch.setattr(container_exec, "LONGEST", 20)
    one, api = container(hangs=True, running=ConnectionError("refused"))
    threading.Timer(.3, lambda: (setattr(api, "running", False), api.free.set())).start()
    assert container_exec.exec_run(one, "vtysh").exit_code == 0


def test_processes_that_cannot_be_seen_are_no_proof(container, monkeypatch):
    """The server may run in a container itself."""
    ended(monkeypatch, {4711, os.getpid()})
    one, _api = container(hangs=True, pid=4711)
    with pytest.raises(container_exec.NoAnswer, match="did not end in 0.6 seconds"):
        container_exec.exec_run(one, "vtysh")


def test_the_caller_can_set_a_shorter_limit(container, monkeypatch):
    monkeypatch.setattr(container_exec, "LONGEST", 20)
    ended(monkeypatch, ())
    one, _api = container(hangs=True, pid=4711)
    with pytest.raises(container_exec.NoAnswer, match="did not end in 0.1 seconds"):
        container_exec.exec_run(one, "vtysh", timeout=.1)


def test_the_lock_of_a_device_is_free_again(container, monkeypatch):
    """What happened: the route pools of OSPF were set, then nothing worked."""
    import run_tgen_server as srv
    from utils import ospf
    monkeypatch.setattr(ospf, "ospf_running_blocks", lambda _container: {"router ospf vrf v1"})
    one, _api = container(hangs=True, running=False)
    assert Container.exec_run is container_exec.exec_run and srv
    with pytest.raises(container_exec.NoAnswer):
        with ospf._ospf_device_lock("dev1"):
            one.exec_run(["bash", "-c", "vtysh"])
    taken = threading.Event()

    def stop():
        with ospf._ospf_device_lock("dev1"):
            taken.set()
    threading.Thread(target=stop, daemon=True).start()
    assert taken.wait(2)
