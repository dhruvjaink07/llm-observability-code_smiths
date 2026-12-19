"""The fault command must match the app, the dashboard and the alert rules."""

import importlib
import sys
from pathlib import Path

from demo.server import VALID_CHAOS_PROFILES

REPO = Path(__file__).resolve().parents[2]
DASHBOARD = (REPO / "dashboards/json/llm-observability.json").read_text(encoding="utf-8")
ALERTS = (REPO / "dashboards/provisioning/alerting/llm-observability.yaml").read_text(
    encoding="utf-8"
)


def load_fault(monkeypatch):
    # fault.py runs as a script, so it imports traffic.py from its own folder.
    monkeypatch.syspath_prepend(str(REPO / "demo/demo"))
    sys.modules.pop("fault", None)
    return importlib.import_module("fault")


def test_every_app_fault_has_a_command(monkeypatch):
    assert set(load_fault(monkeypatch).FAULTS) == VALID_CHAOS_PROFILES - {None}


def test_faults_point_to_real_panels_and_alerts(monkeypatch):
    for fault in load_fault(monkeypatch).FAULTS.values():
        assert f'"title": "{fault.panel}"' in DASHBOARD
        for alert in fault.alert.split(", "):
            assert f"title: {alert}" in ALERTS
