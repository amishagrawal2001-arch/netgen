"""A text that sends the user to "Tools → X → Y" names a menu that exists.
Menus were renamed and moved, and messages went on naming the old ones."""
import ast
import html
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARROW = r" ?(?:→|▸|&rarr;)\s*"
HISTORY = {"_FEATURE_GUIDE_HTML"}       # What's New: it tells of each version as it was


def plain(text):
    return re.sub(r"[.…★&]|</?\w+[^>]*>", "", html.unescape(text)).strip().lower()


def menus():
    """{"tools": {"dpdk": {"advanced": {…}}}}"""
    source = "".join((ROOT / "traffic_client" / name).read_text(encoding="utf-8")
                     for name in ("main.py", "ai_menu_actions.py"))
    titles = dict(re.findall(r'(\w+)(?: = (?:QAction|QMenu)|\.setText)\(\s*"([^"]+)"', source))
    below = re.findall(r"(\w+)\.add(?:Action|Menu)\(\s*(?:self\.|client\.)?(\w+)\s*\)", source)
    assert '(getattr(client, "tools_menu", None) or client.menuBar()).addMenu(client.ai_menu)' in source
    below.append(("tools_menu", "ai_menu"))

    def children(menu):
        return {plain(titles[c]): children(c) for m, c in below if m == menu and c in titles}
    return children("menu_bar")


def texts(path):
    """(line, text) of every text, without docstrings and comments"""
    source = path.read_text(encoding="utf-8")
    if path.suffix != ".py":
        return [(0, source)]
    tree, skip, found = ast.parse(source), set(), []
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list):
            skip |= {id(s.value) for s in body if isinstance(s, ast.Expr)}
        if isinstance(node, ast.Assign) and {getattr(t, "id", "") for t in node.targets} & HISTORY:
            skip.add(id(node.value))
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.JoinedStr):
            skip |= {id(v) for v in node.values}
            found.append((node.lineno, "".join(getattr(v, "value", "") if isinstance(v, ast.Constant)
                                               else "{}" for v in node.values)))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.append((node.lineno, node.value))
    return found


def wrong_paths(text, tree):
    names = "|".join(t.capitalize() for t in tree)
    text = re.sub(r"</?(?:b|i|em|strong|code)>|\*\*", "", text)
    text = re.sub(r" *\n *(?=\w)", " ", text)
    for found in re.finditer(rf"\b(?:{names})(?:{ARROW}[★\w][^→▸\n\"“”,;:()<&]*)+", text):
        before = re.search(rf"[\w)]{ARROW}$", text[:found.start()])
        here = tree
        for step in [] if before else re.split(ARROW, found[0]):
            step = plain(step)
            fits = [t for t in here if re.match(re.escape(t) + r"(?!\w)", step)]
            if not fits:
                yield found[0].strip()
                break
            here = here[max(fits, key=len)]
            if not here:
                break           # what follows is a button or a tab of its window


def test_the_menus_are_read():
    tree = menus()
    assert {"tools", "install", "help", "server", "capture"} <= set(tree)
    assert "unbind interface" in tree["tools"]["dpdk"]["advanced"]
    assert list(wrong_paths("See Tools → DPDK → Unbind Interface…", tree))
    assert not list(wrong_paths("See <b>Tools → DPDK → Advanced → Unbind Interface…</b> for it", tree))


def test_every_text_names_a_menu_that_exists():
    tree, wrong = menus(), []
    files = [ROOT / "run_tgen_server.py", ROOT / "INSTALL.md", ROOT / "README.md", ROOT / "API_GUIDE.md"]
    for folder in ("widgets", "traffic_client", "utils", "server"):
        files += sorted((ROOT / folder).rglob("*.py"))
    for path in files:
        for line, text in texts(path):
            wrong += [f"{path.relative_to(ROOT)}:{line}: {w}" for w in wrong_paths(text, tree)]
    assert not wrong, "No such menu:\n" + "\n".join(wrong)
