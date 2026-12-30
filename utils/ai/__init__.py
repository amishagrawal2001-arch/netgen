"""Netgen AI. model.py asks a language model, facts.py knows the state of this
server, guide.py knows netgen, assistant.py answers with them. The other
modules are for tests, code and devices.

Each name is loaded when it is used: some need libraries that take seconds to
load or that are not there, and the rest must work without them."""
from importlib import import_module

_WHERE = {
    "NetworkConfigParser": "network_troubleshooter",
    "ConfigKnowledgeBase": "network_troubleshooter",
    "import_device_configs_from_ostg": "network_troubleshooter",
    "PytestRunner": "pytest_runner",
    "LocalAIEngine": "local_ai_engine",
    "CodeAnalyzer": "code_analyzer",
}
__all__ = sorted(_WHERE)


def __getattr__(name):
    if name in _WHERE:
        value = globals()[name] = getattr(import_module(f"{__name__}.{_WHERE[name]}"), name)
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
