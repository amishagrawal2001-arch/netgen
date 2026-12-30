"""The server "repaired" every answer of the AI assistant. A good one lost the
space before each bold word, got headings in the middle of a list, and VoIP
became "Vo IP"."""
import pytest

from utils.ai_text import reads_well

GOOD = """## Latency and Jitter

* **Definition:** Latency is the time that a packet needs.
* **Impact:** High latency disturbs VoIP and video calls.

### Key Differences:

1. **Latency** is a delay.
2. **Jitter** is how much it changes, for example 3 ms.

```
show interfaces ens5f0np0 | match rate
```
See https://www.rfc-editor.org/rfc/rfc2544.html for more, or ask OpenConfig."""


def test_a_good_answer_is_good():
    assert reads_well(GOOD)
    assert reads_well("Yes.") and reads_well("42") and reads_well("NetGen can do that.")


@pytest.mark.parametrize("text", [
    "**Device Summary**================### Interfaces\nAll are up.",
    "Icanhelpyouwiththattestofyournetwork and withanyotherquestionthatyouhave today",
    "The log says flappingBGP and then interfaceDown while neighborLost was seen.",
])
def test_a_broken_one_is_repaired(text):
    assert not reads_well(text)


def repair():
    """The function of the server. It is inside the one for the request."""
    import ast
    import pathlib
    path = pathlib.Path(__file__).parents[1] / "run_tgen_server.py"
    found, = [node for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
              if isinstance(node, ast.FunctionDef) and node.name == "normalize_ai_response"]
    space = {"logging": __import__("logging")}
    exec(compile(ast.Module([found], []), str(path), "exec"), space)
    return space["normalize_ai_response"]


def test_an_answer_that_reads_well_comes_as_it_is():
    assert repair()(GOOD) == GOOD and repair()("") == ""
    assert "### Interfaces" in repair()(
        "**Device Summary**================### Interfaces\nAll are up.").splitlines()


def test_no_private_debug_file():
    import pathlib
    root = pathlib.Path(__file__).parents[1]
    for name in ("run_tgen_server.py", "widgets/ai_unified_dialog.py"):
        assert "debug.log" not in (root / name).read_text(encoding="utf-8")
