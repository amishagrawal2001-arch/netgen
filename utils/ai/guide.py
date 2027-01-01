"""What netgen can do and where it is, for the language model: a short map of
the client, and the chapters of the client's guides that fit to a question."""
from __future__ import annotations

import ast
import functools
import html
import logging
import math
import os
import re
from collections import Counter
from typing import List, NamedTuple

logger = logging.getLogger(__name__)

NETGEN = """netgen is a network test tool: servers send and count the traffic and emulate routers, \
the netgen client (a desktop program) controls them. Its parts:
- Server menu: Add TGEN Chassis... (add a netgen server, port 5050), Make Selected Servers Online.
- Streams tab: select a port of a server on the left, "+" adds a stream (frame size, rate, VLAN, MAC, IP, \
UDP/TCP, MPLS, RoCEv2, RX port). Engine: Scapy for low rates, DPDK for line rate. Then Start. The \
statistics below show TX, RX and loss.
- Devices tab: "+" adds an emulated router (FRR) on a port: IP, gateway, VLAN, BGP, OSPF, IS-IS, DHCP, \
VXLAN. Then Apply and Start. The sub-tabs BGP, OSPF, ISIS, DHCP and VXLAN show the state of each neighbor.
- L2 Emulation tab: LACP, LLDP, BFD, VRRP, PIM, IGMP and others: Start emulation…, Find peers.
- Stateful TCP tab: real TCP connections. Topology tab: a drawing of devices and streams.
- Telemetry tab: values of real switches by gNMI (after Install > Install Telemetry...). Check... compares
  what a switch reported of a test with what netgen sent and received, and measures how fast it reports.
- Capture menu: Start Packet Capture, All Captures… Replay: the stream's tab PCAP Replay.
- Netgen AI (button at the top right, or Tools > Netgen AI): Chat, Troubleshooting, Test Plans, Run Tests, \
Code Generator. Its Settings... choose who answers.
- Tools menu: DPDK > Setup DPDK..., DPDK > Blast a Flow..., RDMA > Setup RDMA..., RDMA > Blast a RDMA \
Flow..., RFC 2544 Throughput Test..., Test Report...
- Install menu: Install / Upgrade Server..., Install Telemetry..., Install Netgen AI..., About Netgen Client...
- Help menu: guides. The server's own page is http://SERVER:5050/admin.
- Everything also works with HTTP calls to the server (Help > API Guide...)."""

# Questions about Netgen AI itself: people decide by the answer what they type,
# and small models twist it. So netgen answers them, and no model.
_SETTINGS = "**Tools → Netgen AI → Settings…**"
_ITSELF = (
    (r"\b(privacy|private|secret|gdpr)\b.*\b(data|questions?|chat|names|ai)\b|\b(data|questions?|chat|names|ai)\b.*"
     r"\b(privacy|private|secret|gdpr)\b|\bcloud\b.*\b(sees?|gets?|reads?)\b|"
     r"\b(data|names|questions?|(any|some)thing|sent|upload\w*)\b.*\bcloud\b|\bleaves? (the|this|my) server\b",
     "As long as the AI of the server answers, nothing leaves the server: no question, no name, no address.\n\n"
     f"A cloud AI is asked only if you chose one in {_SETTINGS} and entered its API key. It then gets your questions and "
     "what was said before, without what netgen measured. It gets the names, addresses and states of your devices and "
     "streams only if you ticked that in the same settings. A name that you type yourself is part of your question."),
    (r"\b(install|set ?up|get|add|remove|uninstall)\b.*\b(netgen'?s? ai|ollama|language model)\b",
     "Netgen AI is installed **on a netgen server**, not on your computer: menu **Install → Install Netgen AI…**, choose "
     "the server, press Install. Every server that has to answer needs it once. It is the program Ollama, and then the "
     "language model llama3.2, which comes in the background. About 4 GB are downloaded. You can go on working, and "
     "the client tells you when it is ready.\n\n"
     "(**Install / Upgrade Server…** in the same menu is for netgen itself.)"),
    (r"\b(another|other|better|bigger|different|which|what|smarter|change|new)\b.*\b(language |ai )?models?\b(?! of\b).*"
     r"(\b(ai|you|use|answers?|ollama|pull)\b|\?$)|\bollama pull\b|\bllama",
     f"The model is chosen in {_SETTINGS}, under AI of the Server. More models come with this command on the server: "
     "`ollama pull NAME`. The names are on ollama.com. Bigger models answer better, but slower, and need more memory."),
    (r"^(?!.*\b(rdma|gpudirect|dpdk)\b).*(\b(gpus?|cpu|graphics card|cuda)\b.*\b(you|ai|ollama|llama\S*|models?|answers?)\b|"
     r"\b(you|ai|ollama|llama\S*|models?|answers?)\b.*\b(gpus?|cpu|graphics card|cuda)\b)",
     "The AI of a server uses its NVIDIA GPU by itself, when there is one and its driver is installed, else the CPU. There "
     "is nothing to set. The server decides it when it loads the model, which is with the first question."),
    (r"\b(openai|gpt\S*|groq|openrouter|azure|cloud ai|chatgpt)\b.*\b(key|use|instead|connect|set ?up|choose)\b|"
     r"\b(key|use|connect|set ?up|choose|enter)\b.*\b(openai|gpt\S*|groq|openrouter|azure|cloud ai|chatgpt)\b",
     f"To let a cloud AI answer: {_SETTINGS}, choose it under Who Answers, then the service and its API key, and Save. OpenAI, "
     "Azure OpenAI, OpenRouter and Groq work. The key is saved on your netgen servers, as they ask the cloud AI."),
    (r"\b(who|what) are you\b|\bwhat can you do\b|\bare you an?\b|\bcan you (change|configure)\b|"
     r"\bwhat (is|does|can) netgen'?s? ai\b",
     "I am Netgen AI, the assistant in netgen. I answer questions about netgen and about the devices, streams and ports of "
     "this server as they are now. I find causes, and write test plans, pytest and scripts. I can't change anything "
     "myself.\n\nTroubleshooting, Test Plans and Run Tests also work without a language model."),
)


def itself(question: str) -> str:
    """"" when the question is about something else"""
    return "\n\n".join(text for pattern, text in _ITSELF if re.search(pattern, question, re.I | re.S))


# The guides of the client, without what was new in old versions.
_GUIDES = {"_API_GUIDE_HTML": "API Guide", "_CAPABILITIES_GUIDE_HTML": "Supported Features",
           "_DPDK_GUIDE_HTML": "DPDK Traffic Blast Workflow", "_RDMA_GUIDE_HTML": "RDMA Guide",
           "_INSTALL_GUIDE_HTML": "Install Guide", "_FEATURE_GUIDE_HTML": "What's New"}
_OLD_NEWS = re.compile(r"highlights|additions|refreshed|User workflow|Comparison with|See also|not$")
# Words that say nothing about the subject.
_EMPTY = set("""a about after all also am an and any are as at be been but by can could did do does each for from get
give had has have how i if in into is it its just make me my need no not of on one only or our please should show so
some tell than that the their them then there these they this to up use using want was we were what when where which
who why will with would you your netgen server client write script python code device devices test""".split())
_SAME = {"lose": "loss", "losing": "loss", "lost": "loss", "drop": "loss", "drops": "loss", "dropped": "loss",
         "is-is": "isis", "ip": "address", "speed": "rate", "pps": "rate", "gbps": "rate", "login": "authentication",
         "token": "authentication", "roce": "rdma", "rocev2": "rdma", "switch": "telemetry", "replay": "pcap"}


class Chapter(NamedTuple):
    guide: str
    title: str
    text: str
    words: Counter


def _words(text: str) -> List[str]:
    found = []
    for word in re.findall(r"[a-z][a-z0-9-]+", text.lower()):
        word = _SAME.get(word, word)
        if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        if word not in _EMPTY:
            found.append(_SAME.get(word, word))
    return found


def _plain(source: str) -> str:
    """HTML to text; examples keep their lines."""
    kept: List[str] = []

    def keep(m):
        kept.append(re.sub("<[^>]+>", "", m[1]).strip("\n"))
        return f"\0{len(kept) - 1}\0"
    text = re.sub(r"<pre[^>]*>(.*?)</pre>", keep, source, flags=re.S)
    text = re.sub(r"<(h3|tr|li|p|div)\b[^>]*>", "\n", text)
    text = re.sub(r"</t[dh]>", "  ", text)
    text = "\n".join(line for line in (re.sub(r"\s+", " ", x).strip() for x in
                                       re.sub("<[^>]+>", " ", text).split("\n")) if line)
    return html.unescape(re.sub("\0(\\d+)\0", lambda m: f"\n```\n{kept[int(m[1])]}\n```\n", text))


@functools.lru_cache(maxsize=1)
def chapters() -> List[Chapter]:
    """They are in a file of the client, which is read and not imported: a
    server has no Qt."""
    path = os.path.join(os.path.dirname(__file__), "..", "..", "widgets", "stream_dialog.py")
    found = []
    try:
        with open(path, encoding="utf-8") as file:
            tree = ast.parse(file.read())
        for node in tree.body:
            guide = _GUIDES.get(getattr(node.targets[0], "id", "")) if isinstance(node, ast.Assign) else None
            if not guide:
                continue
            text = re.sub(r"<style>.*?</style>", "", ast.literal_eval(node.value), flags=re.S)
            for part in re.split(r"(?=<h2)", text)[1:]:
                head, _, body = part.partition("</h2>")
                title = re.sub(r"[\s\d.]*$", "", _plain(re.sub("<span.*?</span>", "", head)).replace("\n", " "))
                title = re.sub(r"^[\d.]+\s*", "", title)
                if _OLD_NEWS.search(title):
                    continue
                # A long chapter is several: one for each of its headings.
                pieces = re.split(r"(?=<h3)", body) if len(body) > 6000 else [body]
                for piece in pieces:
                    sub = re.match(r"<h3[^>]*>(.*?)</h3>", piece, re.S)
                    name = f"{title}: {_plain(sub[1]).strip()}" if sub else title
                    plain = _plain(piece)
                    if len(plain) > 80:
                        found.append(Chapter(guide, name, plain, Counter(_words(plain) + 4 * _words(name))))
    except (OSError, SyntaxError, ValueError) as exc:
        logger.warning("[AI] the guides can't be read: %s", exc)
    return found


def about(question: str, most: int = 5000, only: str = "", without: str = "") -> List[Chapter]:
    """The chapters that fit best, the best one first, together not longer
    than `most` characters. only, without: the name of a guide."""
    asked = set(_words(question))
    every = [c for c in chapters() if c.guide != without and only in ("", c.guide)]
    if not asked or not every:
        return []
    in_how_many = Counter(w for c in every for w in c.words)
    ranked = []
    for chapter in every:
        long = sum(chapter.words.values())
        points = sum(math.log(1 + len(every) / in_how_many[w]) * n * 2.2 / (n + 1.2 * (.4 + .6 * long / 220))
                     for w in asked if (n := chapter.words.get(w)))
        ranked.append((points, chapter))
    ranked.sort(key=lambda x: -x[0])
    best = ranked[0][0]
    found, room = [], most
    for points, chapter in ranked[:4]:
        if points < 2 or points < best * .5 or room < 400:
            break
        text = chapter.text if len(chapter.text) <= room else chapter.text[:room].rsplit("\n", 1)[0] + "\n[…]"
        found.append(chapter._replace(text=text))
        room -= len(text)
    return found
