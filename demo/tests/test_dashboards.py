"""Keep the provisioned dashboard and alert rules valid and consistent."""

import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DASHBOARD = json.loads(
    (REPO / "dashboards/json/llm-observability.json").read_text(encoding="utf-8")
)
ALERTS = (REPO / "dashboards/provisioning/alerting/llm-observability.yaml").read_text(
    encoding="utf-8"
)
DATASOURCES = (REPO / "dashboards/provisioning/datasources/otel-lgtm.yaml").read_text(
    encoding="utf-8"
)
PANELS = [panel for panel in DASHBOARD["panels"] if panel["type"] != "row"]


def test_dashboard_has_identity_and_tags():
    assert DASHBOARD["uid"] == "llm-observability"
    assert DASHBOARD["title"]
    assert "llm-observability" in DASHBOARD["tags"]
    # A file-provisioned dashboard must not carry a database id.
    assert DASHBOARD.get("id") is None


def test_panel_ids_are_unique_and_panels_are_described():
    ids = [panel["id"] for panel in DASHBOARD["panels"]]
    assert len(ids) == len(set(ids))
    for panel in PANELS:
        assert panel["title"]
        assert panel["description"], panel["title"]


def test_panels_fit_the_grid_without_overlap():
    cells = set()
    for panel in DASHBOARD["panels"]:
        grid = panel["gridPos"]
        assert grid["x"] + grid["w"] <= 24, panel["title"]
        for x in range(grid["x"], grid["x"] + grid["w"]):
            for y in range(grid["y"], grid["y"] + grid["h"]):
                assert (x, y) not in cells, panel["title"]
                cells.add((x, y))


def test_queries_use_provisioned_datasources():
    provisioned = set(re.findall(r"^    uid: (\S+)", DATASOURCES, re.MULTILINE))
    used = {target["datasource"]["uid"] for p in PANELS for target in p.get("targets", [])}
    assert used == {"prometheus", "loki", "tempo"}
    assert used <= provisioned


def test_every_alert_links_to_an_existing_panel_traces_and_logs():
    rules = re.findall(r"^  - uid: (\S+)", ALERTS, re.MULTILINE)
    assert len(rules) == len(set(rules)) >= 10
    panel_ids = {panel["id"] for panel in PANELS}
    linked = [int(i) for i in re.findall(r"^    panelId: (\d+)", ALERTS, re.MULTILINE)]
    assert len(linked) == len(rules)
    assert set(linked) <= panel_ids
    for annotation in ("summary", "description", "traces", "logs"):
        found = re.findall(rf"^      {annotation}: ", ALERTS, re.MULTILINE)
        assert len(found) == len(rules), annotation


def test_each_known_issue_goes_to_one_person_in_slack():
    found = re.findall(r'^      team: (\w+)\n      issue: "Issue (\d)', ALERTS, re.MULTILINE)
    owners = {number: team for team, number in found}
    assert owners == {
        "1": "devops",
        "3": "devops",
        "4": "devops",
        "2": "sde",
        "5": "sde",
        "6": "sde",
    }


def test_slack_webhook_is_not_committed():
    slack = (REPO / "dashboards/provisioning/alerting/slack.yaml").read_text(encoding="utf-8")
    example = (REPO / ".env.example").read_text(encoding="utf-8")
    assert "url: $SLACK_WEBHOOK_URL" in slack
    assert "hooks.slack.com" not in slack + example


def test_at_most_two_bar_charts():
    bars = [
        p["title"]
        for p in PANELS
        if p.get("fieldConfig", {}).get("defaults", {}).get("custom", {}).get("drawStyle") == "bars"
    ]
    assert len(bars) <= 2, bars
