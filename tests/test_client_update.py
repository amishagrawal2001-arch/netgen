"""Install -> About Netgen Client: what GitHub has, and how each kind of client
is replaced. Nothing here asks GitHub: a folder or a made-up answer stands in."""
import hashlib
import os
import plistlib
import shutil
import subprocess
import sys
import venv
import zipfile
from pathlib import Path

import pytest

from utils import client_update as cu
from utils import server_release as sr

posix = pytest.mark.skipif(os.name != "posix", reason="needs a shell")


@pytest.fixture(autouse=True)
def own_git(monkeypatch, tmp_path):
    for name, value in dict(
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t").items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sr, "ask_github", lambda *_a: {
        "tag_name": "v0.5.1", "published_at": "2026-12-28T16:28:00Z"})


# ─────────────────────────────────────────────────────────── a git folder

CLIENT = 'import sys\nprint("netgen-client")\nsys.exit({code})\n'


def git(folder, *args):
    return subprocess.run(["git", *args], cwd=folder, check=True, text=True,
                          capture_output=True).stdout.strip()


def write(folder, **files):
    for name, text in files.items():
        (folder / name.replace("__", ".")).write_text(text)


def push(folder, message, **files):
    write(folder, **files)
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", message)
    git(folder, "push", "-q", "origin", "HEAD")


@pytest.fixture
def folders(tmp_path):
    """(the folder of the user, that of someone who pushes to GitHub)"""
    git(tmp_path, "init", "-q", "--bare", "-b", "main", "github.git")
    git(tmp_path, "clone", "-q", "github.git", "dev")
    dev = tmp_path / "dev"
    git(dev, "checkout", "-qb", "main")
    push(dev, "one", pyproject__toml='version = "0.5.1"\n', requirements__txt="",
         run_tgen_client__py=CLIENT.format(code=0), other__txt="1")
    git(tmp_path, "clone", "-q", "github.git", "mine")
    return tmp_path / "mine", dev


def test_a_git_folder_takes_what_is_new(folders):
    mine, dev = folders
    how = cu.SourceFolder(mine)
    assert how.look().newer is False and "branch main" in how.commit()
    push(dev, "Merge pull request #7 from someone/x", pyproject__toml='version = "0.5.2"\n')
    push(dev, "Merge pull request #8 from someone/y\n\nA better title\n\nand more", new__txt="1")
    push(dev, "Better\n\nThis is why", other__txt="2")
    newest = how.look()
    assert newest.newer and newest.version == "0.5.2"
    assert newest.text == "There is a newer version, with 3 new commits."
    assert newest.changes == ["Better", "A better title", "Pull request #7"]
    (mine / "notes.txt").write_text("mine")         # is no reason to refuse
    package = how.prepare(newest)
    assert (mine / "other.txt").read_text() == "1", "nothing is changed before the client is closed"
    how.install(package)
    assert (mine / "other.txt").read_text() == "2" and (mine / "notes.txt").exists()
    assert how.look().text == "You have the newest version."


def test_it_shows_what_github_has(folders, monkeypatch):
    """"You have the newest version" alone looked as if nobody had asked GitHub."""
    mine, dev = folders
    how = cu.SourceFolder(mine)
    push(dev, "two", pyproject__toml='version = "0.5.2"\n')
    version, commit, release = how.look().there.splitlines()
    named = f"commit {git(dev, 'rev-parse', '--short', 'HEAD')} of "
    assert version == "0.5.2" and commit.startswith(named) and named not in how.commit()
    assert commit.endswith(f", branch main of {mine.parent.name}/github")
    assert release == "Newest release: 0.5.1, published 28 Dec 2026"
    git(mine, "pull", "-q")
    assert how.look().there.splitlines()[1].startswith(how.commit()), "the same words, to compare"

    monkeypatch.setattr(sr, "ask_github", lambda *_a: {"tag_name": "v0.5.3"})
    assert how.look().there.endswith("\nNewest release: 0.5.3, not in this branch")

    def refuses(*_a):
        raise sr.GitHubRateLimited("HTTP 403")
    monkeypatch.setattr(sr, "ask_github", refuses)
    newest = how.look()         # the branch was asked, and that is what counts
    assert newest.there.endswith("\nNewest release: not known at the moment")
    assert newest.text == "You have the newest version."


@pytest.mark.parametrize("address", [
    "git@github.com-work:someone/netgen.git", "https://user:secret@github.com/someone/netgen",
    "ssh://git@github.com/someone/netgen.git/"])
def test_the_place_on_github_without_what_else_is_in_the_address(folders, address):
    mine, _dev = folders
    how = cu.SourceFolder(mine)
    git(mine, "remote", "set-url", "origin", address)
    line = how._there("0.5.1", "HEAD", "origin", "refs/heads/a/b").splitlines()[1]
    assert line.endswith(", branch a/b of someone/netgen") and "secret" not in line


def test_a_git_folder_with_changes_of_its_own(folders):
    mine, dev = folders
    how = cu.SourceFolder(mine)
    push(dev, "two", other__txt="2", new__txt="2")
    write(mine, other__txt="mine", new__txt="mine")
    with pytest.raises(cu.UpdateError, match="changed here and on GitHub: new.txt, other.txt"):
        how.prepare(how.look())
    (mine / "new.txt").unlink()
    git(mine, "commit", "-qam", "own")
    with pytest.raises(cu.UpdateError, match="1 commit more, but this folder has 1 of its own"):
        how.look()


def test_a_version_that_does_not_start_is_taken_back(folders):
    mine, dev = folders
    how = cu.SourceFolder(mine)
    push(dev, "broken", run_tgen_client__py="import not_there_at_all\n", other__txt="2")
    before = git(mine, "rev-parse", "HEAD")
    (mine / "pyproject.toml").write_text("mine")
    with pytest.raises(cu.UpdateError, match="does not start here.*not_there_at_all"):
        how.install(how.prepare(how.look()))
    assert git(mine, "rev-parse", "HEAD") == before and (mine / "other.txt").read_text() == "1"
    assert (mine / "pyproject.toml").read_text() == "mine", "what the user changed stays"


def test_new_requirements_are_installed(folders, monkeypatch):
    mine, dev = folders
    how, asked = cu.SourceFolder(mine), []
    monkeypatch.setattr(cu, "_pip", lambda *a, **k: asked.append(a))
    push(dev, "needs more", requirements__txt="something\n")
    how.install(how.look().package)
    assert asked == [("install", "-r", str(mine / "requirements.txt"))]

    def fails(*_a, **_k):
        raise cu.UpdateError("no network")
    monkeypatch.setattr(cu, "_pip", fails)
    push(dev, "needs even more", requirements__txt="something\nelse\n")
    with pytest.raises(cu.UpdateError, match="no network"):
        how.install(how.look().package)
    assert (mine / "requirements.txt").read_text() == "something\n"


def test_a_folder_that_was_pulled_while_the_client_runs(folders, monkeypatch):
    """It said "You have the newest version", and the former one ran."""
    mine, dev = folders
    how, asked = cu.SourceFolder(mine), []
    monkeypatch.setattr(cu, "_commit", how.head())
    monkeypatch.setattr(cu, "_pip", lambda *a, **k: asked.append(a))
    assert how.look().newer is False
    push(dev, "two", pyproject__toml='version = "0.5.2"\n', requirements__txt="x\n")
    git(mine, "pull", "-q")
    newest = how.look()
    assert newest.newer and newest.version == "0.5.2" and "in the folder already" in newest.text
    how.install(how.prepare(newest))
    assert len(asked) == 1, "what the new one needs is installed"
    push(dev, "three", other__txt="3")
    assert how.look().text == "There is a newer version, with 1 new commit."


def test_what_runs_is_told_not_what_is_on_the_disk(monkeypatch):
    from utils import license_online
    monkeypatch.setattr(cu, "_running", None)
    monkeypatch.setattr(license_online, "_app_version", lambda: "0.5.1")
    assert cu.running_version() == "0.5.1"
    monkeypatch.setattr(license_online, "_app_version", lambda: "0.5.2")
    assert cu.running_version() == "0.5.1"


def test_a_git_folder_that_follows_nothing(folders, tmp_path):
    mine, _dev = folders
    how = cu.SourceFolder(mine)
    git(mine, "checkout", "-qb", "own-work")
    with pytest.raises(cu.UpdateError, match="own-work follows none"):
        how.look()
    # The branch was never told what it follows, but it is there.
    there = tmp_path / f"{sr.REPO}.git"
    there.parent.mkdir(parents=True)
    shutil.copytree(tmp_path / "github.git", there)
    git(mine, "remote", "add", "fork", str(there))
    git(mine, "push", "-q", "fork", "HEAD")
    assert how.look().newer is False
    git(mine, "checkout", "-q", "--detach")
    with pytest.raises(cu.UpdateError, match="not on a branch"):
        how.look()


def test_github_that_does_not_answer(folders, tmp_path):
    mine, _dev = folders
    shutil.rmtree(tmp_path / "github.git")
    with pytest.raises(cu.UpdateError, match="git could not ask GitHub: "):
        cu.SourceFolder(mine).look()


# ─────────────────────────────────────────────────────────── the releases


class GitHub:
    """Stands in for the newest release."""
    def __init__(self, monkeypatch, tmp_path):
        self.files, self.version = {}, "0.5.9"
        monkeypatch.setattr(sr, "ask_github", self.answer)
        monkeypatch.setattr(sr, "download", self.download)
        monkeypatch.setattr(cu, "running_version", lambda: "0.5.1")

    def answer(self, *_a):
        return {"tag_name": "v" + self.version, "published_at": "2026-12-28T16:28:00Z", "assets": [
            {"name": name, "size": len(data), "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
             "browser_download_url": f"{sr.DOWNLOAD_ROOT}/v{self.version}/{name}"}
            for name, data in self.files.items()]}

    def download(self, release, target, progress, should_stop):
        if should_stop and should_stop():
            raise sr.DownloadStopped()
        Path(target).write_bytes(self.files[release.name])
        if progress:
            progress(release.size, release.size)


@pytest.fixture
def github(monkeypatch, tmp_path):
    return GitHub(monkeypatch, tmp_path)


def program(code=0):
    return f"#!/bin/sh\necho new\nexit {code}\n".encode()


@posix
def test_a_program_replaces_itself(github, tmp_path):
    mine = tmp_path / "apps" / "my client.AppImage"
    mine.parent.mkdir()
    mine.write_text("former")
    how = cu.OneFile(mine, "-linux-x86_64.AppImage")
    with pytest.raises(cu.UpdateError, match="0.5.9 has no file for this computer yet"):
        how.look()
    github.files["Netgen-Client-0.5.9-linux-x86_64.AppImage"] = program()
    newest = how.look()
    assert newest.newer and newest.there == "0.5.9, published 28 Dec 2026 (1 MB)"
    assert newest.text == "There is a newer version."
    assert newest.page.endswith("/releases/tag/v0.5.9")
    seen = []
    new = how.prepare(newest, lambda *a: seen.append(a))
    assert seen and mine.read_text() == "former"
    other = how.prepare(newest)     # of another client, which is at it
    how.install(new)
    assert mine.read_bytes() == program() and os.access(mine, os.X_OK)
    how.tidy()              # when the new one has started
    assert not new.parent.exists() and other.exists()
    os.utime(other.parent, (0, 0))
    how.tidy()
    assert os.listdir(mine.parent) == [mine.name]


@posix
def test_a_program_that_can_not_be_replaced(github, tmp_path, monkeypatch):
    mine = tmp_path / "client"
    mine.write_text("former")
    how = cu.OneFile(mine, "-windows.exe")
    github.files["Netgen-Client-0.5.9-windows.exe"] = program(3)
    with pytest.raises(cu.UpdateError, match="does not start here: new"):
        how.prepare(how.look())
    with pytest.raises(cu.UpdateError, match="stopped"):
        how.prepare(how.look(), None, lambda: True)
    assert os.listdir(tmp_path) == ["client"]
    github.files["Netgen-Client-0.5.9-windows.exe"] = program()
    new = how.prepare(how.look())
    new.unlink()            # it went away before the client was closed
    with pytest.raises(cu.UpdateError, match="client could not be replaced"):
        how.install(new)
    assert mine.read_text() == "former" and os.listdir(tmp_path) == ["client"]
    monkeypatch.setattr(cu.tempfile, "mkdtemp", lambda **_k: (_ for _ in ()).throw(PermissionError(13, "Permission denied")))
    with pytest.raises(cu.UpdateError, match="You may not change"):
        how.prepare(how.look())


@pytest.mark.skipif(sys.platform != "darwin", reason="needs a Mac")
def test_a_mac_app_replaces_itself(github, tmp_path):
    def app(where, text):
        (where / "Contents" / "MacOS").mkdir(parents=True)
        (where / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "Netgen Client"}))
        run = where / "Contents" / "MacOS" / "Netgen Client"
        run.write_text(f"#!/bin/sh\necho {text}\n")
        run.chmod(0o755)
        return run
    app(tmp_path / "image" / "Netgen Client.app", "new")
    os.symlink("/Applications", tmp_path / "image" / "Applications")
    subprocess.run(["hdiutil", "create", "-quiet", "-srcfolder", str(tmp_path / "image"),
                    "-fs", "HFS+", str(tmp_path / "x.dmg")], check=True)
    github.files["Netgen-TrafficGenerator-0.5.9.dmg"] = (tmp_path / "x.dmg").read_bytes()
    place = tmp_path / "Applications"
    run = app(place / "Netgen Client.app", "former")
    how = cu.MacApp(place / "Netgen Client.app")
    new = how.prepare(how.look())
    assert "former" in run.read_text()
    how.install(new)
    assert "echo new" in run.read_text()
    how.tidy()
    assert os.listdir(place) == ["Netgen Client.app"]
    github.files["Netgen-TrafficGenerator-0.5.9.dmg"] = b"no image"
    with pytest.raises(cu.UpdateError, match="disk image can't be opened"):
        how.prepare(how.look())
    assert os.listdir(place) == ["Netgen Client.app"]
    with pytest.raises(cu.UpdateError, match="Applications folder"):
        cu.MacApp("/Volumes/Netgen/Netgen Client.app").prepare(how.look())


def wheel(folder, version, needs="", client=CLIENT.format(code=0)):
    path = folder / f"ostg_trafficgen-{version}-py3-none-any.whl"
    info = f"ostg_trafficgen-{version}.dist-info"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("run_tgen_client.py", client)
        z.writestr(f"{info}/METADATA", f"Metadata-Version: 2.1\nName: ostg-trafficgen\nVersion: {version}\n{needs}")
        z.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nGenerator: t\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        z.writestr(f"{info}/RECORD", "")
    return path


@posix
def test_the_python_package_replaces_itself(github, tmp_path, monkeypatch):
    env = tmp_path / "venv"
    venv.create(env, with_pip=True, symlinks=True)
    python = str(env / "bin" / "python")
    subprocess.run([python, "-m", "pip", "install", "-q", "--no-index", str(wheel(tmp_path, "0.5.1"))], check=True)
    where = Path(subprocess.run([python, "-c", "import sysconfig as s; print(s.get_path('purelib'))"],
                                text=True, capture_output=True, check=True).stdout.strip())
    monkeypatch.setattr(cu.sys, "executable", python)
    monkeypatch.setattr(cu.sys, "prefix", str(env))
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    how = cu.PythonPackage(where)
    installed = lambda: sorted(f.name for f in where.glob("ostg_trafficgen*"))

    name = "ostg_trafficgen-0.5.9-py3-none-any.whl"
    github.files[name] = wheel(tmp_path, "0.5.9", "Requires-Dist: not-there-at-all\n").read_bytes()
    with pytest.raises(cu.UpdateError, match="pip can't install it: .*not-there-at-all"):
        how.prepare(how.look())
    assert installed() == ["ostg_trafficgen-0.5.1.dist-info"]
    github.files[name] = wheel(tmp_path, "0.5.9").read_bytes()
    new = how.prepare(how.look())
    assert installed() == ["ostg_trafficgen-0.5.1.dist-info"]
    how.install(new)
    assert installed() == ["ostg_trafficgen-0.5.9.dist-info"] and not new.parent.exists()


def test_what_github_says_is_not_offered_when_it_is_not_newer(github, tmp_path, monkeypatch):
    how = cu.OneFile(tmp_path / "x", "-windows.exe")
    github.files["Netgen-Client-0.5.9-windows.exe"] = b"x"
    for mine, newer, text in (("0.5.9", False, "You have the newest version."),
                              ("0.5.10rc1", False, "Yours is newer."),
                              ("0.5.9rc2", True, "There is a newer version."), ("", True, "There is a newer version.")):
        monkeypatch.setattr(cu, "running_version", lambda mine=mine: mine)
        newest = how.look()
        assert newest.newer is newer and newest.text == text, mine
        assert newest.there == "0.5.9, published 28 Dec 2026 (1 MB)"
    other = cu.Installed(tmp_path).look()
    assert not other.newer and "can't update itself" in other.text and other.page
    assert other.there == "0.5.9, published 28 Dec 2026"

    def away(*_a):
        raise sr.GitHubUnreachable("dns")
    monkeypatch.setattr(sr, "ask_github", away)
    with pytest.raises(cu.UpdateError, match="Can't reach GitHub from this computer. Check"):
        how.look()


def test_which_kind_this_is(monkeypatch, tmp_path):
    assert isinstance(cu.installed(), (cu.SourceFolder, cu.Installed))
    monkeypatch.setattr(cu.sys, "frozen", True, raising=False)
    monkeypatch.setattr(cu.sys, "platform", "darwin")
    monkeypatch.setattr(cu.sys, "executable", "/Applications/Netgen Client.app/Contents/MacOS/Netgen Client")
    how = cu.installed()
    assert isinstance(how, cu.MacApp) and how.where == Path("/Applications/Netgen Client.app")
    monkeypatch.setattr(cu.sys, "platform", "win32")
    how = cu.installed()
    assert type(how) is cu.OneFile and how.after == "-windows.exe"
    monkeypatch.setattr(cu.sys, "platform", "linux")
    assert type(cu.installed()) is cu.Installed
    monkeypatch.setenv("APPIMAGE", "/home/me/netgen.AppImage")
    how = cu.installed()
    assert type(how) is cu.OneFile and how.where == Path("/home/me/netgen.AppImage")


def test_the_new_program_does_not_get_the_libraries_of_this_one(monkeypatch):
    monkeypatch.setattr(cu.sys, "frozen", True, raising=False)
    for name, value in dict(APPDIR="/tmp/.mount_x", APPIMAGE="/a", _MEIPASS2="/m", _PYI_ARCHIVE_FILE="/m",
                            LD_LIBRARY_PATH="/tmp/.mount_x/usr/bin", LD_LIBRARY_PATH_ORIG="/tmp/.mount_x/usr/lib:/opt/x",
                            PATH="/tmp/.mount_x/usr/bin:/usr/bin").items():
        monkeypatch.setenv(name, value)
    env = cu._environment()
    assert env["LD_LIBRARY_PATH"] == "/opt/x" and env["PATH"] == "/usr/bin"
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert not {"APPDIR", "APPIMAGE", "_MEIPASS2", "_PYI_ARCHIVE_FILE"} & set(env)


def test_every_package_knows_its_version():
    root = Path(__file__).resolve().parent.parent
    for name in ("ostg_client.spec", "ostg_client_windows.spec", "build_appimage.sh"):
        assert "('pyproject.toml', '.')" in (root / name).read_text(), name
    done = subprocess.run([sys.executable, str(root / "run_tgen_client.py"), "--version"],
                          capture_output=True, text=True, cwd="/", timeout=60)
    version = [line for line in (root / "pyproject.toml").read_text().splitlines()
               if line.startswith("version")][0].split('"')[1]
    assert done.returncode == 0 and done.stdout.split() == ["netgen-client", version]
