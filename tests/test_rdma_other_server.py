"""Where one server finds the other for an RDMA test.

The client gave it the host of the URL. That is often a name, and the other
server could have no address for it, or a wrong one (127.0.1.1 on a cloned
server): "Couldn't connect to tgen-b". The server now says at which address
the client reached it.
"""
import os
import tempfile
import types

import pytest

os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
from widgets.rdma_run import Half, RdmaRunWindow  # noqa: E402


@pytest.mark.parametrize("url,said,peer", [
    ("http://tgen-b:5050", {"reached_at": "192.0.2.20"}, "192.0.2.20"),
    ("http://tgen-b:5050", {}, "tgen-b"),                       # an older server
    ("http://192.0.2.7:5050", {"reached_at": "192.0.2.20"}, "192.0.2.7"),
    ("http://[2001:db8::7]:5050", {"reached_at": "192.0.2.20"}, "2001:db8::7")])
def test_the_client_side_gets_an_address(url, said, peer):
    assert RdmaRunWindow._peer_addr(None, Half(url, {}), said) == peer


@pytest.mark.parametrize("local,ipv6,said", [
    ("192.0.2.20", False, "192.0.2.20"), ("::ffff:192.0.2.20", False, "192.0.2.20"),
    ("192.0.2.20", True, None), ("2001:db8::7", True, "2001:db8::7"), ("2001:db8::7", False, None),
    ("127.0.0.1", False, None), ("fe80::1%eno1", True, None), ("0.0.0.0", False, None), (None, False, None)])
def test_the_server_says_where_it_was_reached(local, ipv6, said):
    import run_tgen_server as srv
    socket = types.SimpleNamespace(getsockname=lambda: (local, 5050)) if local else None
    with srv.app.test_request_context("/", environ_overrides={"werkzeug.socket": socket}):
        assert srv._reached_at(ipv6) == said
