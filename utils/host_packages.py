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
    """{package: version} for those of `names` that are installed."""
    if not names:
        return {}
    found = {}
    for line in _dpkg_query(
            "-W", "-f", "${Package}\t${Version}\t${db:Status-Abbrev}\n",
            *sorted(names)).splitlines():
        package, version, status = (line.split("\t") + ["", ""])[:3]
        if status.startswith("ii"):
            found[package] = version
    return found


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
    """{name: {"package", "version", "note"}} for tools that are there.

    `deps` are the tools: {"name", "binary"} or {"name", "check_grep"}.
    """
    declared = _installed([dep["name"] for dep in deps])
    owners = {}
    for dep in deps:
        name = dep["name"]
        if name in declared:
            continue
        path = (shutil.which(dep["binary"]) if dep.get("binary")
                else _library_file(dep.get("check_grep") or ""))
        owners[name] = path and _owner(path)
    versions = _installed({owner for owner in owners.values() if owner})
    out = {}
    for dep in deps:
        name = dep["name"]
        package = name if name in declared else owners[name]
        out[name] = {
            "package": package or "",
            "version": declared.get(name) or versions.get(package) or "",
            "note": (f"Found, from another package ({package})."
                     if package and package != name else ""),
        }
    return out
