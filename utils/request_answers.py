"""Every request of the API gets an answer in JSON that says why it failed. The
client and the admin page show its "error"; of an HTML page they could show
only a number."""
import logging
import re

from flask import Request, jsonify, request
from werkzeug.exceptions import HTTPException, InternalServerError

# What a name means in all routes, and in the settings of a protocol. (In a
# stream, "ipv4" has several fields.) None and "" mean: not given.
_KINDS = {
    "text": (str, ("device_id", "stream_id", "session_id", "interface", "mac", "ipv4", "ipv6", "ipv4_gateway",
                   "ipv6_gateway", "loopback_ipv4", "loopback_ipv6", "dhcp_mode", "primary_pool", "pool_start",
                   "pool_end", "gateway", "bgp_neighbor_ipv4", "bgp_neighbor_ipv6")),
    "text or a number": ((str, int), ("vlan", "mtu", "ipv4_mask", "ipv6_mask")),
    "a list": (list, ("device_ids", "stream_ids", "tunnels", "pools", "all_route_pools")),
    "a list or text": ((list, str), ("protocols", "pool_names", "additional_pools")),
    "an object": ((dict, str), ("bgp_config", "ospf_config", "isis_config", "dhcp_config", "vxlan_config",
                         "device_config", "protocol_data", "protocol_selection"))}
_KIND_OF = {name: (kinds, said) for said, (kinds, names) in _KINDS.items() for name in names}
# Their values become lines of a configuration, which one more line would change.
_ONE_LINE = re.compile(r"/api/(device|bgp|ospf|isis|dhcp|vxlan|arp|l2)s?/(?!external/)")


class ApiRequest(Request):
    def on_json_loading_failed(self, error):
        # Without a body there is nothing to read: the route says what it needs.
        return super().on_json_loading_failed(error) if self.get_data() else {}


def _tidy(data):
    """null for a list says the same as leaving it out, and 10 for a VLAN the
    same as "10". The routes know only the second ones."""
    for name, value in list(data.items()):
        kinds, _said = _KIND_OF.get(name, (str, ""))
        if value is None and kinds in (list, (list, str)):
            del data[name]
        elif kinds == (str, int) and isinstance(value, int):
            data[name] = str(value)


def _wrong(data, one_line, inside=""):
    """What can't be right in a request, whatever its route does with it.
    Each of these ended in a fault of its own."""
    for name, value in data.items():
        known = not inside or inside.endswith("_config: ") and name != "interface"
        kinds, said = known and _KIND_OF.get(name) or (object, "")
        if value not in (None, "") and (not isinstance(value, kinds) or isinstance(value, bool) and said):
            return f"{inside}{name} must be {said}"
        for one in value if isinstance(value, list) else [value]:
            if one_line and isinstance(one, str) and name != "description" and re.search(r"[\r\n\0]", one.strip()):
                return f"{inside}{name} must not have a line break"
            if inside == "bgp_config: " and isinstance(one, str) and re.search(r"['\"\\]", one):
                return f"{inside}{name} must not have a quote"      # they part the words for vtysh
            wrong = _wrong(one, one_line, f"{inside}{name}: ") if isinstance(one, dict) else ""
            if wrong:
                return wrong
    return ""


def _refuse_wrong_json():
    if not (request.is_json and request.path.startswith("/api/") and request.get_data()):
        return None
    data = request.get_json(silent=True)
    why = (_wrong(data, _ONE_LINE.match(request.path)) if isinstance(data, dict) else
           'The request must have a JSON object as its body, such as {"interface": "ens1f0"}')
    if why:
        return jsonify(ok=False, error=why), 400
    if _ONE_LINE.match(request.path):
        _tidy(data)         # Flask gives the same object to the route
    return None


def _refused(error):
    """What Flask refuses by itself: an unknown route, a body that is too large"""
    if not request.path.startswith("/api/"):
        return error
    return jsonify(ok=False, error=error.description or error.name), error.code or 500


def _fault(error):
    logging.exception(f"[FAULT] {request.method} {request.path}")
    if not request.path.startswith("/api/"):
        return InternalServerError()
    return jsonify(ok=False, error=f"This failed because of a fault in netgen: {type(error).__name__}: "
                                   f"{error}. The log of the server says where."), 500


def install(app):
    app.request_class = ApiRequest
    app.before_request(_refuse_wrong_json)
    app.register_error_handler(HTTPException, _refused)
    app.register_error_handler(Exception, _fault)
