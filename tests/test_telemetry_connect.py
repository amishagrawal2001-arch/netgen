"""Settings for the user's own Prometheus and Telegraf."""
import tomllib
from urllib.parse import parse_qs, urlsplit

import pytest

from utils import telemetry_connect as connect
from utils.telemetry_connect import Source

yaml = pytest.importorskip("yaml")
PASSWORD = "it's \"odd\" \\ : # {x}"


def test_a_prometheus_that_reads_the_database():
    job, = yaml.safe_load(connect.prometheus_database(
        "http://[2001:db8::1]:9090", "netgen", PASSWORD))["scrape_configs"]
    assert job["basic_auth"] == {"username": "netgen", "password": PASSWORD}
    assert job["params"] == {"match[]": [connect.STORED]} and job["honor_labels"] is True
    assert job["static_configs"] == [{"targets": ["[2001:db8::1]:9090"]}] and "scheme" not in job


def test_a_prometheus_that_reads_the_servers():
    first, second = yaml.safe_load(connect.prometheus_servers([
        Source("tgen a", "https://tgen-a:5050", PASSWORD),
        Source("tgen-b", "http://tgen-b:5050", "")]))["scrape_configs"]
    assert first["job_name"] == "netgen-tgen-a" and first["scheme"] == "https"
    assert first["authorization"] == {"credentials": PASSWORD} and "authorization" not in second


def test_a_telegraf():
    one, = tomllib.loads(connect.telegraf_database("http://tgen-a:9090", "netgen", PASSWORD))[
        "inputs"]["prometheus"]
    assert one["password"] == PASSWORD
    assert parse_qs(urlsplit(one["urls"][0]).query) == {"match[]": [connect.STORED]}
    first, second = tomllib.loads(connect.telegraf_servers([
        Source("a", "http://a:5050", PASSWORD), Source("b", "http://b:5050", "")]))["inputs"]["prometheus"]
    assert first["bearer_token_string"] == PASSWORD and "bearer_token_string" not in second


def test_a_script():
    assert "-u 'netgen:it'\\''s'" in connect.script("http://a:9090", "netgen", "it's")
