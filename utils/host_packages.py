"""Which system package a tool on this server really comes from."""
import os
import re
import shutil
import subprocess


def _dpkg_query(*args):
    """Output of dpkg-query; "" on a server without it. It also answers with
    an error code when only some of the names are known."""
    try:
        return subprocess.run(
            ["dpkg-query", *args], capture_output=True, text=True, timeout=5,
            env={**os.environ, "LC_ALL": "C"}).stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _installed(names):
    """({package: version} for those of `names` that are installed, and the
    set of those whose install stopped half way)."""
    if not names:
        return {}, set()
    found, unfinished = {}, set()
    for line in _dpkg_query(
            "-W", "-f", "${Package}\t${Version}\t${db:Status-Abbrev}\n",
            *sorted(names)).splitlines():
        package, version, status = (line.split("\t") + ["", ""])[:3]
        # The second letter: i installed, W and t only wait for another
        # package, U unpacked, F half set up, H half installed.
        if status[1:2] in ("i", "W", "t"):
            found[package] = version
        elif status[1:2] in ("U", "F", "H"):
            unfinished.add(package)
    return found, unfinished


def unfinished(names):
    """Those of `names` whose install stopped half way."""
    return _installed(names)[1]


def _library_file(needle):
    try:
        listed = subprocess.run(["ldconfig", "-p"], capture_output=True,
                                text=True, timeout=5).stdout or ""
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(rf"^\s*{re.escape(needle)}\S* .*=> (\S+)", listed,
                      re.MULTILINE)
    return match and match.group(1)


def _owner(path):
    """The package that `path` belongs to, or None."""
    paths = {path, os.path.realpath(path)}
    # /bin is a link to /usr/bin; a package can name its files either way.
    paths |= {p[4:] if p.startswith("/usr/") else "/usr" + p for p in paths}
    for line in _dpkg_query("-S", *sorted(paths)).splitlines():
        packages, _, file = line.partition(": ")
        if file in paths and not packages.startswith("diversion "):
            return packages.split(",")[0].split(":")[0]
    return None


def where_from(deps):
    """{name: {"package", "version", "note", "unfinished"}} for tools that
    are there. unfinished: the program is there, but the install of its
    package stopped half way.

    `deps` are the tools: {"name", "binary"} or {"name", "check_grep"}, and
    "package" when that has another name.
    """
    declared, _ = _installed([dep["name"] for dep in deps])
    owners = {}
    for dep in deps:
        name = dep["name"]
        if name in declared:
            continue
        path = (shutil.which(dep["binary"]) if dep.get("binary")
                else _library_file(dep.get("check_grep") or ""))
        owners[name] = path and _owner(path)
    versions, unfinished = _installed(
        {owner for owner in owners.values() if owner})
    out = {}
    for dep in deps:
        name = dep["name"]
        package = name if name in declared else owners[name]
        out[name] = {
            "package": package or "",
            "version": declared.get(name) or versions.get(package) or "",
            "note": ("Its install stopped half way. Install it again to "
                     "finish it." if package in unfinished else
                     f"Found, from another package ({package})."
                     if package and package not in (name, dep.get("package"))
                     else ""),
            "unfinished": package in unfinished,
        }
    return out
