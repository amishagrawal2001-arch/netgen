"""The dashboard file for Grafana: only numbers that exist, and no secrets."""
import json
import re

from utils import telemetry_dashboard, telemetry_gnmi, telemetry_metrics


def test_the_file():
    made = json.loads(telemetry_dashboard.text())
    ids = [p["id"] for p in made["panels"]]
    assert len(ids) == len(set(ids)) and made["uid"] if "uid" in made else True
    places = [(p["gridPos"]["x"], p["gridPos"]["y"]) for p in made["panels"]]
    assert len(places) == len(set(places))
    assert not re.search(r"https?://|password|:9090", telemetry_dashboard.text())


def test_every_number_exists():
    known = set(telemetry_metrics.HELP)
    text = telemetry_gnmi.NORMALIZE
    for name in {n for q in telemetry_dashboard.queries() for n in re.findall(r"\b(?:netgen|switch)_\w+", q)}:
        if name.startswith("netgen_"):
            assert name in known, name
        else:
            kind = next(k for k in ("switch_port", "switch_queue", "switch_pfc", "switch_session",
                                    "switch_optic", "switch_cpu") if name.startswith(k + "_"))
            assert f'"{kind}"' in text and name[len(kind) + 1:] in text, name
    assert all(q.count("(") == q.count(")") and "$" not in q for q in telemetry_dashboard.queries())
