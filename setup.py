"""Everything about the package is in pyproject.toml. This only writes down
which commit it is built from, so that a server can say what it runs."""
import json
import os
import subprocess

from setuptools import setup
from setuptools.command.build_py import build_py

HERE = os.path.dirname(os.path.abspath(__file__))


def _git(*args):
    return subprocess.run(["git", "-C", HERE, *args], check=True, timeout=20,
                          capture_output=True, text=True).stdout.strip()


class BuildPy(build_py):
    def run(self):
        super().run()
        if getattr(self, "editable_mode", False):
            return      # runs from the checkout, which knows its commit
        try:
            commit, _, date = _git("log", "-1", "--format=%h %cI").partition(" ")
            if _git("status", "--porcelain", "--untracked-files=no"):
                commit += "+"       # built with changes that are in no commit
            path = os.path.join(self.build_lib, "utils", "build_stamp.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"commit": commit, "date": date}, f)
        except Exception as exc:    # never a reason to fail a build
            print(f"no build stamp: {exc}")


setup(cmdclass={"build_py": BuildPy})
