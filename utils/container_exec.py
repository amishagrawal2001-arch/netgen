"""A command in a container always comes to an end for its caller.

docker-py waits for the end of a command without any limit. When containerd
restarts while the command runs, Docker never reports the end and calls it
running for good, though its process is gone. The caller waited forever, and
with it all who needed the lock of the device: Stop, Start and Remove hung
until the server was restarted.
"""
import logging
import os
import threading
import time

import docker.errors
from docker.models.containers import Container, ExecResult

LONGEST = 300       # seconds; many routes take their time
LOOK_EVERY = 5      # seconds between two looks at a command that takes long
LOOKS = 3           # so many times in a row it must seem to be over

_plain_exec_run = Container.exec_run    # that of docker-py


class NoAnswer(docker.errors.DockerException):
    """The command did not end, or Docker lost its end"""


def _seems_over(container, exec_id):
    """Whether the command has ended although docker-py still waits for it"""
    try:
        seen = container.client.api.exec_inspect(exec_id)
    except docker.errors.NotFound:          # with the container
        return True
    except Exception:                       # Docker is away: wait on
        return False
    if not seen.get("Running"):
        return True
    # Its process tells more, if we see those of the container at all.
    pid, first = seen.get("Pid"), (container.attrs.get("State") or {}).get("Pid")
    return bool(pid and first and os.path.exists(f"/proc/{first}")
                and not os.path.exists(f"/proc/{pid}"))


def _refuse_a_second_script(cmd):
    """The text for vtysh or a file is in a here-document of a shell. A value
    with a line break and EOF would end it, and the rest would run."""
    text = cmd[2] if isinstance(cmd, (list, tuple)) and len(cmd) == 3 and isinstance(cmd[2], str) else ""
    if "<<" in text.partition("\n")[0] and "EOF" in text.rstrip("\n").split("\n")[1:-1]:
        raise ValueError("One of the values has a line break and the word EOF. Nothing was sent to the container")


def exec_run(container, cmd, stdout=True, stderr=True, stdin=False, tty=False,
             privileged=False, user="", detach=False, stream=False, socket=False,
             environment=None, workdir=None, demux=False, timeout=None):
    """As Container.exec_run(), but NoAnswer after ``timeout`` seconds, or
    sooner when the command is over and nothing comes any more."""
    _refuse_a_second_script(cmd)
    if detach or stream or socket:          # does not wait for the end
        return _plain_exec_run(
            container, cmd, stdout=stdout, stderr=stderr, stdin=stdin, tty=tty,
            privileged=privileged, user=user, detach=detach, stream=stream, socket=socket,
            environment=environment, workdir=workdir, demux=demux)
    api = container.client.api
    exec_id = api.exec_create(
        container.id, cmd, stdout=stdout, stderr=stderr, stdin=stdin, tty=tty,
        privileged=privileged, user=user, environment=environment, workdir=workdir)["Id"]
    answer, done = {}, threading.Event()

    def run():
        try:
            answer["output"] = api.exec_start(exec_id, tty=tty, demux=demux)
        except Exception as error:
            answer["error"] = error
        done.set()

    threading.Thread(target=run, daemon=True, name="container-exec").start()
    longest = timeout or LONGEST
    give_up_at, over = time.monotonic() + longest, 0
    while not done.wait(max(0, min(LOOK_EVERY, give_up_at - time.monotonic()))):
        if time.monotonic() >= give_up_at:
            why = f"did not end in {longest:g} seconds"
        else:
            over = over + 1 if _seems_over(container, exec_id) else 0
            if over < LOOKS:
                continue
            why = "is over, but Docker did not report its end"
        logging.error(f"[DOCKER] A command in {container.name} {why}: {str(cmd)[:200]}")
        raise NoAnswer(f"A command in the container {container.name} {why}. "
                       f"Docker or containerd may have restarted. Try again.")
    if "error" in answer:
        raise answer["error"]
    return ExecResult(api.exec_inspect(exec_id)["ExitCode"], answer["output"])


def install():
    """For all code of the server: about 60 places call container.exec_run()."""
    Container.exec_run = exec_run
