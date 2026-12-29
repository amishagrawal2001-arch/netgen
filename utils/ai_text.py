"""Does an answer of a language model read as it should?

Some models leave out spaces ("Icanhelpyouwith...") or put a heading and its
line into one ("**Title**=======### Next"). The server repairs such text, and
the repair is rough: it takes the space before every bold word and makes
"Vo IP" of VoIP. So a text that reads well is left as it is.
"""
import re

_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.S)
_LINK = re.compile(r"https?://\S+")
# "flappingBGP", "SummaryTo": two words in one
_JOINED = re.compile(r"[a-z]{3,}[A-Z][A-Za-z]+")
_LINE_IN_HEADING = re.compile(r"\*\*[ \t]*[-=]{3,}|[-=]{3,}[ \t]*#{2,}")


def reads_well(text: str) -> bool:
    text = _LINK.sub(" ", _CODE.sub(" ", text))
    if _LINE_IN_HEADING.search(text):
        return False
    words = re.findall(r"[A-Za-z][A-Za-z']*", text)
    if not words:
        return True
    # Names such as OpenConfig are fine, but not in one of ten words.
    odd = sum(len(word) > 24 for word in words) + len(_JOINED.findall(text))
    return odd <= max(1, len(words) // 25)
