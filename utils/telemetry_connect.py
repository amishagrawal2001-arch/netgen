"""Ready-made settings for the user's own Prometheus or Telegraf that reads
from netgen: from its database, or from the netgen servers themselves where no
telemetry is installed."""
from __future__ import annotations

import json
import re
from typing import Iterable, List, NamedTuple
from urllib.parse import quote, urlsplit

STORED = '{job=~"switches|netgen.*"}'       # all that netgen's database has


class Source(NamedTuple):
    """A netgen server that is read directly"""
    name: str
    address: str
    token: str


def _yaml(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _place(address: str):
    parts = urlsplit(address)
    return parts.scheme or "http", parts.netloc


def _job(name: str, lines: Iterable[str], address: str) -> List[str]:
    scheme, place = _place(address)
    return [f"  - job_name: {_yaml(name)}", "    honor_labels: true",
            *([f"    scheme: {scheme}"] if scheme != "http" else []),
            *(f"    {line}" for line in lines),
            "    static_configs:", f"      - targets: [{_yaml(place)}]"]


def prometheus_database(address: str, user: str, password: str) -> str:
    return "\n".join(["scrape_configs:", *_job("netgen", [
        "metrics_path: /federate", "params:", f"  'match[]': [{_yaml(STORED)}]",
        "scrape_interval: 10s", "basic_auth:", f"  username: {_yaml(user)}",
        f"  password: {_yaml(password)}"], address)]) + "\n"


def prometheus_servers(sources: Iterable[Source]) -> str:
    out = ["scrape_configs:"]
    for one in sources:
        out += _job("netgen-" + (re.sub(r"[^A-Za-z0-9_.-]", "-", one.name) or "server"), [
            "metrics_path: /metrics", "scrape_interval: 10s",
            *(["authorization:", f"  credentials: {_yaml(one.token)}"] if one.token else [])],
            one.address)
    return "\n".join(out) + "\n"


def telegraf_database(address: str, user: str, password: str) -> str:
    # JSON's way to write a text is that of TOML as well.
    url = f"{address}/federate?match[]={quote(STORED, safe='')}"
    return "\n".join(["[[inputs.prometheus]]", f"  urls = [{json.dumps(url)}]",
                      f"  username = {json.dumps(user)}", f"  password = {json.dumps(password)}",
                      '  interval = "10s"']) + "\n"


def telegraf_servers(sources: Iterable[Source]) -> str:
    return "\n".join("\n".join([
        "[[inputs.prometheus]]", f"  urls = [{json.dumps(one.address + '/metrics')}]",
        *([f"  bearer_token_string = {json.dumps(one.token)}"] if one.token else []),
        '  interval = "10s"']) + "\n" for one in sources)


def script(address: str, user: str, password: str) -> str:
    """For a shell"""
    login = "'" + f"{user}:{password}".replace("'", "'\\''") + "'"
    return (f"curl -G -u {login} '{address}/api/v1/query' \\\n"
            "  --data-urlencode 'query=rate(switch_port_in_packets_total[1m])'\n")
