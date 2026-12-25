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
# The values that switch the option off, or say the opposite of what netgen
# asks for. All others, such as intel_iommu=igfx_off, go with it.
_AGAINST = {"intel_iommu": ("off",), "amd_iommu": ("off",),
            "iommu": ("off", "soft", "nopt")}


def asks_for(word, option):
    """Is this boot option "intel_iommu=on", also as "intel_iommu=on,sm_on"?"""
    name, value = option.split("=")
    return word.startswith(f"{name}=") and value in \
        word.split("=", 1)[1].split(",")


def in_effect(words, option):
    """Is this what the kernel does with all these boot options? The last word
    counts, but nothing takes back amd_iommu=off and iommu=off."""
    name, value = option.split("=")
    said = [v for word in words if word.startswith(f"{name}=")
            for v in word.split("=", 1)[1].split(",")
            if v == value or v in _AGAINST[name]]
    return said[-1:] == [value] and (
        name == "intel_iommu" or "off" not in said)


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

    def cleaned(word):
        name, _, value = word.partition("=")
        if name not in _AGAINST or not value:
            return word
        if not wanted:
            return "" if any(asks_for(word, o) for o in (
                "intel_iommu=on", "amd_iommu=on", "iommu=pt")) else word
        left = [v for v in value.split(",") if v not in _AGAINST[name]]
        word = f"{name}={','.join(left)}" if left else ""
        missing[:] = [o for o in missing if not (word and asks_for(word, o))]
        return word

    values = {}
    for i, m in found:
        body = m["double"] or m["single"] or m["plain"] or ""
        for word in reversed(list(_WORD.finditer(body))):
            start, end = word.span()
            stays = cleaned(word[0])
            if stays:
                body = body[:start] + stays + body[end:]
            else:
                body = (body[:start] + body[end:].lstrip()) \
                    if body[end:].strip() else body[:start].rstrip()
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
        right = all(in_effect(words, o) for o in wanted)
    else:
        right = all(cleaned(w) == w for w in words)
    return new if right else None


def start_menu_differs(wanted):
    """Does the start menu do something else than `wanted`? A file in
    /etc/default/grub.d can replace the line, or have the last word. False
    when it can't be read. The first entry is the one that starts; those for
    a rescue do not get all the options."""
    try:
        with open(START_MENU, encoding="utf-8", errors="replace") as f:
            entries = re.findall(r"^\s*linux\w*\s+(.*)$", f.read(), re.M)
    except OSError:
        return False
    if not entries:
        return False
    words = entries[0].split()
    if wanted:
        return not all(in_effect(words, o) for o in wanted)
    return any(in_effect(words, o) for o in (
        "intel_iommu=on", "amd_iommu=on"))
