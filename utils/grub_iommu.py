"""The IOMMU options in /etc/default/grub.

Only whole words of the lines with the boot options are changed. The rest of
the file, its quotes and its comments stay as they are.
"""
import re
import shlex

GRUB_FILE = "/etc/default/grub"
START_MENU = "/boot/grub/grub.cfg"      # what update-grub makes of it

_LINE = re.compile(
    r"""(?P<name>\s*(?:export\s+)?(?P<var>GRUB_CMDLINE_LINUX(?:_DEFAULT)?)=)
        (?:"(?P<double>(?:[^"\\]|\\.)*)" | '(?P<single>[^']*)'
           | (?P<plain>[\w.,:=/-]*))
        (?P<rest>\s*(?:\#.*)?)$""", re.X)
# A quoted part inside, dyndbg="file a.c +p", belongs to one word.
_WORD = re.compile(r'(?:[^\s"]|"[^"]*"?)+')
_NAMES = ("intel_iommu", "amd_iommu", "iommu")


def asks_for(word, option):
    """Is this boot option "intel_iommu=on", also as "intel_iommu=on,sm_on"?"""
    name, value = option.split("=")
    return word.startswith(f"{name}=") and value in \
        word.split("=", 1)[1].split(",")


def _words_read_back(text):
    """The boot options as a shell reads them. ValueError when it can't."""
    value = {}
    for line in text.splitlines():
        if re.match(r"\s*(export\s+)?GRUB_CMDLINE_LINUX(_DEFAULT)?=", line):
            words = [w for w in shlex.split(line, comments=True)
                     if w != "export"]
            if len(words) != 1:
                raise ValueError(line)
            name, value[name] = words[0].split("=", 1)
    return " ".join(value.get(n, "") for n in (
        "GRUB_CMDLINE_LINUX", "GRUB_CMDLINE_LINUX_DEFAULT")).split()


def changed(text, wanted):
    """`text` of the file with the options `wanted` in it, or without any
    that switches the IOMMU on when `wanted` is empty. None when the lines are
    not in a form that can be changed safely."""
    lines = text.split("\n")
    found = [(i, m) for i, m in enumerate(map(_LINE.match, lines)) if m]
    missing = list(wanted)

    def keep(word):
        if word.split("=")[0] not in _NAMES or "=" not in word:
            return True
        if not wanted:
            return not any(asks_for(word, o) for o in (
                "intel_iommu=on", "amd_iommu=on", "iommu=pt"))
        # Of each option one stays; an older "off" could win over it.
        asked = next((o for o in missing if asks_for(word, o)), None)
        if asked:
            missing.remove(asked)
        return asked is not None

    values = {}
    for i, m in found:
        body = m["double"] or m["single"] or m["plain"] or ""
        gone = [w.span() for w in _WORD.finditer(body) if not keep(w[0])]
        for start, end in reversed(gone):
            body = (body[:start] + body[end:].lstrip()) if body[end:].strip() \
                else body[:start].rstrip()
        values[i] = body
    if missing:
        # The last line of a kind is the one that counts.
        last = {m["var"]: i for i, m in found}
        i = last.get("GRUB_CMDLINE_LINUX",
                     last.get("GRUB_CMDLINE_LINUX_DEFAULT"))
        if i is None:
            return None
        values[i] = " ".join([values[i].rstrip(), *missing]).strip()
    for i, m in found:
        quote = '"' if m["double"] is not None else "'" if \
            m["single"] is not None else '"' if " " in values[i] else ""
        lines[i] = f"{m['name']}{quote}{values[i]}{quote}{m['rest']}"

    new = "\n".join(lines)
    try:
        words = _words_read_back(new)
    except ValueError:
        return None
    if wanted:
        right = all(any(asks_for(w, o) for w in words) for o in wanted)
    else:
        right = all(keep(w) for w in words)
    return new if right else None


def left_out_of_start_menu(wanted):
    """Is one of the options in no entry of the start menu? A file in
    /etc/default/grub.d can replace the line. False when it can't be read."""
    try:
        with open(START_MENU, encoding="utf-8", errors="replace") as f:
            entries = re.findall(r"^\s*linux\w*\s+(.*)$", f.read(), re.M)
    except OSError:
        return False
    return bool(entries) and not any(
        all(any(asks_for(w, o) for w in entry.split()) for o in wanted)
        for entry in entries)
