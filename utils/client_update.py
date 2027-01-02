"""A newer client from GitHub: how this one was installed, which version is
published, and how that takes the place of this one. No Qt import, so it can
be tested without a display.

Nothing of the client is changed while it runs. prepare() downloads and checks
beside it; install() is called when its windows are closed. When install()
fails, the former version is still there and starts again.
"""
from __future__ import annotations

import logging
import os
import plistlib
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional

from utils import server_release
from utils.server_probe import is_older

logger = logging.getLogger(__name__)

SOURCE = f"https://github.com/{server_release.REPO}.git"
RELEASES = f"https://github.com/{server_release.REPO}/releases"
PACKAGE = "ostg-trafficgen"
# Beside the client while it is updated. What it holds is removed at a later
# start: Windows keeps the file of a program that still runs.
BESIDE = ".netgen-update-"
FORMER = "former"

try:
    _STARTED_IN = os.getcwd()
except OSError:                 # it was removed
    _STARTED_IN = str(Path.home())

# The update that run_tgen_client installs when the client has closed.
wanted: Optional["Update"] = None

_running: Optional[str] = None  # the version when this client started
_commit = ""                    # and the commit of its git folder


class UpdateError(Exception):
    """str(error) is for the user."""


@dataclass
class Newest:
    """The newest published version."""
    version: str
    newer: bool                             # than this client
    text: str = ""                          # what that means, for the user
    published: str = ""                     # "28 Dec 2026"
    page: str = ""
    package: object = None                  # for prepare(); None: nothing to update


@dataclass
class Update:
    how: "Installed"
    newest: Newest
    package: object

    def install(self) -> None:
        self.how.install(self.package)


def give_up() -> None:
    """The client stays open: a later quit must not update it."""
    global wanted
    if wanted:
        wanted.how.forget(wanted.package)
        wanted = None


def running_version() -> str:
    """Not what is on the disk by now: git and pip may have changed that."""
    global _running
    if _running is None:
        from utils.license_online import _app_version
        _running = _app_version() or ""
    return _running


def _day(iso: str) -> str:
    try:
        day = datetime.strptime(iso[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return ""
    return f"{day.day} {day:%b %Y}"


def _environment() -> dict:
    """For a program that is not part of this one: PyInstaller and AppImage
    point the libraries of this process at their own."""
    env = dict(os.environ)
    for name in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "LIBPATH"):
        if name + "_ORIG" in env:
            env[name] = env.pop(name + "_ORIG")
        elif getattr(sys, "frozen", False):
            env.pop(name, None)
    inside = env.get("APPDIR")
    for name in ("LD_LIBRARY_PATH", "PATH") if inside else ():
        env[name] = os.pathsep.join(
            path for path in env.get(name, "").split(os.pathsep)
            if path and not path.startswith(inside))
    for name in list(env):
        if name.startswith("_PYI_") or name in (
                "_MEIPASS2", "APPDIR", "APPIMAGE", "ARGV0", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            del env[name]
    if getattr(sys, "frozen", False):
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _run(command, timeout, cwd=None, **more):
    """(exit code, stdout, stderr). Never waits for someone to type."""
    command = [str(part) for part in command]
    name = os.path.basename(command[0])
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {
        "start_new_session": True}
    try:
        done = subprocess.run(
            command, cwd=cwd, env=dict(_environment(), **more), timeout=timeout,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8", errors="replace", **options)
    except subprocess.TimeoutExpired:
        raise UpdateError(f"{name} did not answer within {timeout} seconds.")
    except OSError as e:
        raise UpdateError(f"{name} can't be run: {e.strerror or e}.")
    logger.info("[UPDATE] %s -> %s", " ".join(command), done.returncode)
    return done.returncode, done.stdout.strip(), done.stderr.strip()


def _reason(text: str, *starts) -> str:
    """The line of a program's answer that says what went wrong."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for start in starts:
        for line in lines:
            if line.lower().startswith(start):
                return line[len(start):].strip(" :")[:300]
    return lines[-1][:300] if lines else "no reason was given"


def _starts(command, cwd=None) -> None:
    """Whether the new client can start here."""
    code, out, err = _run([*command, "--version"], 120, cwd)
    if code:
        raise UpdateError(f"The new version does not start here: {_reason(err or out)}")


class Installed:
    """How this client was installed. This one can't update itself."""
    before = after = ""             # the name of its file, around the version

    def __init__(self, where):
        self.where = Path(where)

    def _package(self, answer):
        """What prepare() needs of the release that GitHub told of."""
        return server_release.parse_release(
            answer, self.before, self.after, _NoFile) if self.before else None

    def look(self) -> Newest:
        """The newest published version. Blocks: call it off the UI thread."""
        now = running_version()
        try:
            answer = server_release.ask_github()
            tag = server_release.release_tag(answer)
            version = tag.lstrip("v")
            newer = is_older(now, version) or not now
            package = self._package(answer) if newer else None
        except server_release.ServerReleaseError as e:
            logger.warning("[UPDATE] %s %s", e, e.detail)
            raise UpdateError(_WORDS.get(type(e), str(e)))
        text = ("Your version is newer than the published one." if is_older(version, now)
                else "You have the newest version.")
        if newer:
            text = "There is a newer version." + (
                "" if package else " This copy can't update itself: get it "
                "from the page that What's New opens.")
        return Newest(version, newer, text, _day(answer.get("published_at")),
                      f"{RELEASES}/tag/{tag}", package)

    def prepare(self, newest: Newest, progress: Callable = None,
                should_stop: Callable = None):
        """Download and check. Changes nothing of this client."""
        raise UpdateError("This copy of the client can't update itself.")

    def install(self, package) -> None:
        raise UpdateError("This copy of the client can't update itself.")

    def forget(self, package) -> None:
        """prepare() was for nothing."""

    def command(self) -> List[str]:
        """What starts the client again."""
        args = list(getattr(sys, "orig_argv", [])[1:]) or list(sys.argv)
        return [sys.executable, *args]

    def start(self) -> None:
        """Start the client again. Keeps its terminal where that is possible."""
        command = self.command()
        if os.name == "posix":
            for stream in (sys.stdout, sys.stderr):
                if stream:
                    stream.flush()
            os.chdir(_STARTED_IN)
            os.execve(command[0], command, _environment())
        subprocess.Popen(command, cwd=_STARTED_IN, env=_environment())


class _NoFile(server_release.ServerReleaseError):
    def __init__(self, version):
        super().__init__(f"{version} has no file for this computer yet. Try again later.")


_WORDS = {
    server_release.GitHubUnreachable:
        "Can't reach GitHub from this computer. Check its internet connection.",
    server_release.GitHubRateLimited:
        "GitHub is refusing more requests from this network for now. Try again in an hour.",
    server_release.BadReleaseData:
        "GitHub's answer about the newest release can't be used.",
}


def _download(release, target, progress, should_stop) -> None:
    try:
        server_release.fetch(release, str(target), progress, should_stop)
    except server_release.ServerReleaseError as e:
        logger.warning("[UPDATE] %s %s", e, e.detail)
        raise UpdateError(_WORDS.get(type(e), str(e)))


# ─────────────────────────────────────────────────────── a git folder


class SourceFolder(Installed):
    """Goes on to the commit that was published."""

    def _git(self, *args, timeout=30, fails=None):
        code, out, err = _run(
            ["git", *args], timeout, self.where, LC_ALL="C", GIT_TERMINAL_PROMPT="0",
            SSH_ASKPASS_REQUIRE="never")
        if code and fails is not None:
            raise UpdateError(fails + _reason(err or out, "fatal", "error"))
        return out if not code else ""

    def head(self) -> str:
        return self._git("rev-parse", "HEAD", fails="git does not answer: ")

    def _package(self, answer):
        return server_release.release_tag(answer)

    def prepare(self, newest, progress=None, should_stop=None):
        self._git("fetch", "--quiet", SOURCE, f"refs/tags/{newest.package}", timeout=90,
                  fails="git could not get the new version: ")
        new = self._git("rev-parse", "FETCH_HEAD^{commit}", fails="git did not get the new version: ")
        counts = self._git("rev-list", "--left-right", "--count", f"HEAD...{new}",
                           fails="git can't compare the versions: ")
        own, more = (int(n) for n in counts.split())
        if not more:                # it was brought here while this client runs
            return self.head()
        if own:
            raise UpdateError(
                f"This folder has {own} commit{'s' * (own != 1)} that {newest.version} does not "
                "have. Bring them together with git first.")
        comes = set(self._git("diff", "--name-only", "HEAD", new).splitlines())
        changed = set(self._git("diff", "--name-only", "HEAD").splitlines())
        added = set(self._git("ls-files", "--others", "--exclude-standard").splitlines())
        both = sorted(comes & (changed | added))
        if both:
            raise UpdateError(
                "These files were changed here and in the new version: " + ", ".join(both[:4])
                + (f" and {len(both) - 4} more" if len(both) > 4 else "")
                + ". Commit or undo your changes first.")
        return new

    def install(self, new) -> None:
        former = self.head()
        self._git("merge", "--ff-only", "--quiet", new, timeout=120,
                  fails="git could not take the new version: ")
        try:
            if self._git("diff", "--name-only", _commit or former, new, "--", "requirements.txt"):
                _pip("install", "-r", str(self.where / "requirements.txt"))
            _starts([sys.executable, str(self.where / "run_tgen_client.py")])
        except UpdateError:
            self._git("reset", "--keep", "--quiet", former, timeout=120)
            raise


# ─────────────────────────────────────────────────── the Python package


def _pip(*args, fails="pip could not install it: ") -> None:
    code, out, err = _run([sys.executable, "-m", "pip", *args, "--no-input",
                           "--disable-pip-version-check"], 900)
    if code:
        raise UpdateError(fails + _reason(err or out, "error"))


class PythonPackage(Installed):
    before, after = "ostg_trafficgen-", "-py3-none-any.whl"

    def prepare(self, newest, progress=None, should_stop=None):
        if not os.access(self.where, os.W_OK):
            raise UpdateError(f"You may not change {self.where}. Update it as the user who installed it.")
        if (sys.prefix == sys.base_prefix
                and (Path(sysconfig.get_path("stdlib")) / "EXTERNALLY-MANAGED").exists()):
            raise UpdateError("This Python belongs to the system, and pip may not change it. "
                              "Install netgen in a virtual environment.")
        folder = Path(tempfile.mkdtemp(prefix="netgen-update-"))
        try:
            wheel = folder / newest.package.plain_name
            _download(newest.package, wheel, progress, should_stop)
            # What it needs is got here already, and said if it can't be.
            code, _out, err = _run([sys.executable, "-m", "pip", "install", "--dry-run", str(wheel),
                                    "--no-input", "--disable-pip-version-check"], 900)
            if code and "no such option" not in err:
                raise UpdateError("pip can't install it: " + _reason(err, "error"))
            return wheel
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise

    def install(self, wheel) -> None:
        try:
            _pip("install", "--upgrade", str(wheel))
        finally:
            self.forget(wheel)
        _starts([sys.executable, "-m", "run_tgen_client"], self.where)

    def forget(self, wheel) -> None:
        shutil.rmtree(wheel.parent, ignore_errors=True)


# ─────────────────────────────────────── an app, a program or an AppImage


class OneFile(Installed):
    """The Windows program and the AppImage: a file that replaces itself."""

    def __init__(self, where, after):
        super().__init__(where)
        self.before, self.after = "Netgen-Client-", after

    def _beside(self) -> Path:
        """A new folder on the same disk, so that a rename is enough."""
        try:
            return Path(tempfile.mkdtemp(prefix=BESIDE, dir=self.where.parent))
        except OSError as e:
            raise UpdateError(f"You may not change {self.where.parent} ({e.strerror}). Move the "
                              "client to a folder of your own, or take the new one from GitHub.")

    def prepare(self, newest, progress=None, should_stop=None):
        folder = self._beside()
        try:
            new = folder / self.where.name
            self._unpack(newest, folder, new, progress, should_stop)
            _starts(self._program(new))
            return new
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise

    def _unpack(self, newest, folder, new, progress, should_stop) -> None:
        _download(newest.package, new, progress, should_stop)
        new.chmod(0o755)

    def _program(self, where) -> List[str]:
        return [str(where)]

    def install(self, new) -> None:
        former = new.parent / FORMER
        try:
            self._rename(self.where, former)
            try:
                self._rename(new, self.where)
            except OSError:
                os.rename(former, self.where)
                raise
        except OSError as e:
            self.forget(new)
            raise UpdateError(f"{self.where.name} could not be replaced: {e.strerror or e}.")

    @staticmethod
    def _rename(what, to) -> None:
        for more in range(10, -1, -1):
            try:
                return os.rename(what, to)
            except PermissionError:
                # Windows: a scanner may look at a file that was just written.
                if os.name != "nt" or not more:
                    raise
                time.sleep(.5)

    def forget(self, new) -> None:
        shutil.rmtree(new.parent, ignore_errors=True)

    def tidy(self) -> None:
        """Remove what a former update has left here."""
        for folder in self.where.parent.glob(BESIDE + "*"):
            # Without the former one: another client may just be getting it.
            if (folder / FORMER).exists() or time.time() - folder.stat().st_mtime > 86400:
                shutil.rmtree(folder, ignore_errors=True)

    def start(self) -> None:
        subprocess.Popen([*self._program(self.where), *sys.argv[1:]], cwd=_STARTED_IN,
                         env=_environment(), stdin=subprocess.DEVNULL)


class MacApp(OneFile):
    def __init__(self, where):
        super().__init__(where, ".dmg")
        self.before = "Netgen-TrafficGenerator-"

    def prepare(self, newest, progress=None, should_stop=None):
        if str(self.where).startswith("/Volumes/") or "/AppTranslocation/" in str(self.where):
            raise UpdateError("Move the client to the Applications folder first, and open it there.")
        if not os.access(self.where, os.W_OK):
            raise UpdateError(f"{self.where} belongs to another user. Update it as that one.")
        return super().prepare(newest, progress, should_stop)

    def _unpack(self, newest, folder, new, progress, should_stop) -> None:
        image, disk = folder / "new.dmg", folder / "disk"
        _download(newest.package, image, progress, should_stop)
        disk.mkdir()
        code, out, err = _run(["/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen",
                               "-mountpoint", str(disk), str(image)], 120)
        if code:
            raise UpdateError("The disk image can't be opened: " + _reason(err or out, "hdiutil"))
        try:
            apps = [app for app in disk.glob("*.app") if not app.is_symlink()]
            if len(apps) != 1:
                raise UpdateError("The disk image does not hold the client.")
            code, out, err = _run(["/usr/bin/ditto", str(apps[0]), str(new)], 300)
            if code:
                raise UpdateError("The new version could not be copied: " + _reason(err or out, "ditto"))
        finally:
            _run(["/usr/bin/hdiutil", "detach", "-force", str(disk)], 60)
        image.unlink()

    def _program(self, where) -> List[str]:
        try:
            with open(where / "Contents" / "Info.plist", "rb") as f:
                name = plistlib.load(f)["CFBundleExecutable"]
        except (OSError, KeyError, ValueError, plistlib.InvalidFileException):
            raise UpdateError("The new version is damaged.")
        return [str(where / "Contents" / "MacOS" / name)]

    def start(self) -> None:
        subprocess.Popen(["/usr/bin/open", "-n", str(self.where), "--args", *sys.argv[1:]],
                         env=_environment(), stdin=subprocess.DEVNULL)


# ───────────────────────────────────────────────────────────── this one


def installed() -> Installed:
    if getattr(sys, "frozen", False):
        program = Path(sys.executable)
        if sys.platform == "darwin":
            app = next((folder for folder in program.parents if folder.suffix == ".app"), None)
            return MacApp(app) if app else Installed(program.parent)
        if sys.platform == "win32":
            return OneFile(program, "-windows.exe")
        image = os.environ.get("APPIMAGE")
        return OneFile(image, "-linux-x86_64.AppImage") if image else Installed(program.parent)
    folder = Path(__file__).resolve().parent.parent
    if (folder / ".git").exists():
        return SourceFolder(folder)
    try:
        from importlib.metadata import distribution
        if Path(distribution(PACKAGE).locate_file("")).resolve() == folder:
            return PythonPackage(folder)
    except Exception as e:  # noqa: BLE001 - it was not installed with pip
        logger.info("[UPDATE] no package: %s", e)
    return Installed(folder)


def client_started() -> None:
    """Remember what runs now, and remove what a former update has left."""
    running_version()

    def work():
        global _commit
        try:
            how = installed()
            if isinstance(how, SourceFolder):
                _commit = how.head()
            elif isinstance(how, OneFile):
                how.tidy()
        except Exception as e:  # noqa: BLE001 - the client works without it
            logger.info("[UPDATE] at the start: %s", e)
    threading.Thread(target=work, name="client-update", daemon=True).start()
