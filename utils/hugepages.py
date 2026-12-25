"""Memory that the server sets aside for DPDK ("hugepages").

Paths are module constants, so tests can point them at a pretend server.
"""
import glob
import os
import re

MEMINFO = "/proc/meminfo"
SYS_DIR = "/sys/kernel/mm/hugepages"
SYSCTL_FILE = "/etc/sysctl.d/99-netgen-hugepages.conf"
TMPFILES_FILE = "/etc/tmpfiles.d/netgen-hugepages.conf"
SYSCTL_PLACES = ("/etc/sysctl.conf", "/etc/sysctl.d/*.conf",
                 "/run/sysctl.d/*.conf", "/usr/lib/sysctl.d/*.conf")

SIZES_KB = {"2MB": 2048, "1GB": 1024 * 1024}

_SIZE_MARK = "# Page size: "


def read_meminfo():
    """/proc/meminfo as numbers (kB, or pages). {} when unreadable."""
    values = {}
    try:
        with open(MEMINFO) as f:
            for line in f:
                name, _, rest = line.partition(":")
                number = rest.split()[:1]
                if number and number[0].isdigit():
                    values[name.strip()] = int(number[0])
    except OSError:
        pass
    return values


def standard_kb():
    """The page size that `vm.nr_hugepages` counts in; None when unknown."""
    return read_meminfo().get("Hugepagesize")


def pages_file(size_kb):
    return f"{SYS_DIR}/hugepages-{size_kb}kB/nr_hugepages"


def pages_now(size_kb):
    """How many pages of this size are set aside; None when unreadable."""
    try:
        with open(pages_file(size_kb)) as f:
            return int(f.read())
    except (OSError, ValueError):
        return None


def for_dpdk():
    """(pages, page size) that DPDK finds on this server. It takes 1 GB pages
    as well, so a server that has only those is ready too."""
    found = [(pages_now(kb), name) for name, kb in SIZES_KB.items()]
    known = [row for row in found if row[0] is not None]
    return next((row for row in known if row[0]), (known or [(0, "N/A")])[0])


def free_for_dpdk():
    """How many of the pages of for_dpdk() no program has; None when
    unreadable."""
    size = for_dpdk()[1]
    try:
        with open(f"{SYS_DIR}/hugepages-{SIZES_KB[size]}kB/free_hugepages") as f:
            return int(f.read())
    except (KeyError, OSError, ValueError):
        return None


def _needed_by_system(total_kb):
    """What should stay free: 5 % of the memory, from 512 MB to 4 GB."""
    return min(max(512 * 1024, total_kb // 20), 4 * 1024 * 1024)


def _memory(kb):
    if kb >= 10 * 1024 * 1024:
        return f"{kb / 1024 / 1024:,.0f} GB"
    if kb >= 1024 * 1024:
        return f"{kb / 1024 / 1024:.1f} GB"
    return f"{max(0, kb) // 1024} MB"


def why_too_many(wanted, size_kb):
    """(text, can one go on all the same) for more pages than the free
    memory allows, else None."""
    memory = read_meminfo()
    free, total = memory.get("MemAvailable"), memory.get("MemTotal")
    if free is None or total is None:
        return None
    have = pages_now(size_kb) or 0      # these no longer count as free
    more_kb = (wanted - have) * size_kb
    usable = free - _needed_by_system(total)
    if more_kb <= 0 or more_kb <= usable:
        return None
    most = have + max(0, usable) // size_kb
    advice = f"Set at most {most:,}." if most else "Free some memory first."
    need = (f"{wanted:,} pages of {_memory(size_kb).replace('.0', '')} need "
            f"{_memory(more_kb)}{' more' if have else ''} memory")
    if more_kb > free:
        return (f"{need}, but the server has only {_memory(free)} free. "
                f"{advice}"), False
    return (f"{need}. That leaves only {_memory(free - more_kb)} free for "
            f"everything else on this server. {advice}"), True


def _in_use(size_kb):
    """Pages of this size that a program has or was promised."""
    counts = []
    for name in ("free_hugepages", "resv_hugepages"):
        try:
            with open(f"{os.path.dirname(pages_file(size_kb))}/{name}") as f:
                counts.append(int(f.read()))
        except (OSError, ValueError):
            return 0
    return max(0, (pages_now(size_kb) or 0) - counts[0] + counts[1])


def _set_by_others():
    """Files, not of netgen, that set pages aside at every start."""
    return [path for place in SYSCTL_PLACES for path in sorted(glob.glob(place))
            if os.path.realpath(path) != os.path.realpath(SYSCTL_FILE)
            and re.search(r"^\s*-?\s*vm[./]nr_hugepages\w*\s*=\s*0*[1-9]",
                          _read(path), re.M)]


def why_not_fewer(wanted, size_kb):
    """Text when fewer pages than now can take them from other programs, else
    "". Pages that only netgen set aside and nobody uses go without it."""
    have = pages_now(size_kb) or 0
    if wanted >= have:
        return ""
    saved = _saved_standard() if size_kb == standard_kb() else None
    own = saved[0] if saved else _saved_others().get(size_kb)
    used, others = _in_use(size_kb), _set_by_others()
    if own == have and not used and not others:
        return ""
    return (f"{have:,} pages of {_memory(size_kb).replace('.0', '')} are set "
            f"aside now"
            + (f", and {used:,} of them are in use" if used else "")
            + (f". {', '.join(others)} asks for pages too" if others else "")
            + f". With {wanted:,}, other programs on this server that need "
              f"them can fail{', also after a reboot' if wanted else ''}.")


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _saved_standard():
    """(pages, page size that the file was written for or None), or None."""
    text = _read(SYSCTL_FILE)
    pages = re.search(r"^\s*vm\.nr_hugepages\s*=\s*(\d+)\s*$", text, re.M)
    if not pages:
        return None
    size = re.search(rf"^{_SIZE_MARK}(\d+) kB$", text, re.M)
    return int(pages.group(1)), int(size.group(1)) if size else None


def _saved_others():
    """{page size in kB: pages} from the file for other page sizes."""
    return {int(size): int(pages) for size, pages in re.findall(
        r"^w\s+\S*/hugepages-(\d+)kB/nr_hugepages\s.*\s(\d+)\s*$",
        _read(TMPFILES_FILE), re.M)}


def saved_for_next_start():
    """Does the server set pages aside by itself when it starts?"""
    standard = _saved_standard()
    return bool(standard and standard[0] or any(_saved_others().values()))


def _save_others(saved):
    if saved:
        _write(TMPFILES_FILE, "# Written by netgen: hugepages that are not "
               "of this server's standard size.\n" + "".join(
                   f"w {pages_file(size)} - - - - {pages}\n"
                   for size, pages in sorted(saved.items())))
    elif os.path.exists(TMPFILES_FILE):
        os.remove(TMPFILES_FILE)


def keep_at_start(pages, size_kb):
    """Set the same pages aside at every start. Returns the file used. 0 takes
    out what netgen saved, so that only the server's own files count.

    `vm.nr_hugepages` counts in pages of the standard size. Where that is
    1 GB, 1024 pages of 2 MB saved there would take 1,024 GB at the next
    start, so other sizes go to a file that names the size.
    """
    others = _saved_others()
    if not pages:
        if size_kb == standard_kb() and os.path.exists(SYSCTL_FILE):
            os.remove(SYSCTL_FILE)
        if others.pop(size_kb, None) is not None:
            _save_others(others)
        return ""
    if size_kb == standard_kb():
        _write(SYSCTL_FILE,
               "# Written by netgen: hugepages for DPDK, set aside at every "
               f"start.\n{_SIZE_MARK}{size_kb} kB\n"
               f"vm.nr_hugepages = {pages}\n")
        if others.pop(size_kb, None) is not None:
            _save_others(others)
        return SYSCTL_FILE
    others[size_kb] = pages
    _save_others(others)
    saved, standard = _saved_standard(), standard_kb()
    if saved and saved[1] is not None:
        # Written before the standard size of this server was changed.
        other = standard is not None and saved[1] != standard
    else:
        # Meant as 2 MB pages by an older netgen or the installer.
        other = (saved and standard != SIZES_KB["2MB"]
                 and saved[0] != pages_now(standard))
    if other:
        os.remove(SYSCTL_FILE)
    return TMPFILES_FILE


def why_next_start_fails(memory=None):
    """Text when the saved numbers leave the server without memory at its
    next start, else ""."""
    memory = memory or read_meminfo()
    total, standard = memory.get("MemTotal"), memory.get("Hugepagesize")
    saved = _saved_standard()
    if not (total and standard and saved):
        return ""
    taken = saved[0] * standard
    if taken <= total - _needed_by_system(total):
        return ""
    return (f"At its next start the server would set aside {_memory(taken)} "
            f"for hugepages, but it has {_memory(total)}. Set the hugepages "
            f"again, or delete {SYSCTL_FILE}.")
