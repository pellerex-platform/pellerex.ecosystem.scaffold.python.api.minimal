"""The chart's Kubernetes checks act on the health test, which runs once a minute: out of traffic
after two failed tests, restarted after five, about 5 minutes, and an answer that takes over 5
seconds counts as failed. Its autoscaler is off until the app's owner switches it on. And its pod
holds no token for the Kubernetes API."""

from pathlib import Path

import pytest

HELM = Path(__file__).parent.parent / "infrastructure/Helm"
CHART = HELM / "templates/deployment.yaml"


def probe_settings(probe: str) -> dict[str, str]:
    """Every 'key: value' line under one Kubernetes check of the chart, with the nesting dropped
    ('path', 'periodSeconds'). The chart is a Helm template, not plain YAML, so it is read as
    text."""
    chart = CHART.read_text(encoding="utf-8").splitlines()
    start = [line.strip() for line in chart].index(f"{probe}:")
    indent = chart[start].index(probe)
    settings = {}
    for line in chart[start + 1 :]:
        if len(line) - len(line.lstrip()) <= indent:
            break
        key, _, value = line.strip().partition(":")
        if value.strip():
            settings[key] = value.strip()
    return settings


def test_the_chart_waits_up_to_2_minutes_for_the_first_health_test():
    assert probe_settings("startupProbe") == {
        "path": "/health/startup",
        "port": "http",
        "periodSeconds": "5",
        "failureThreshold": "24",
    }


def test_the_chart_takes_the_pod_out_of_traffic_after_two_failed_tests():
    assert probe_settings("readinessProbe") == {
        "path": "/health/ready",
        "port": "http",
        "periodSeconds": "60",
        "timeoutSeconds": "5",
        "failureThreshold": "2",
    }


def test_the_chart_restarts_the_pod_after_5_minutes_of_failed_tests():
    assert probe_settings("livenessProbe") == {
        "path": "/health/live",
        "port": "http",
        "periodSeconds": "60",
        "timeoutSeconds": "5",
        "failureThreshold": "5",
    }


def autoscaling_settings(values: str) -> dict[str, str]:
    """The settings under autoscaling in a values file."""
    lines = values.splitlines()
    settings = {}
    for line in lines[lines.index("autoscaling:") + 1 :]:
        if not line.startswith("  "):
            break
        key, _, value = line.strip().partition(":")
        settings[key] = value.strip()
    return settings


@pytest.mark.parametrize(
    ("environment", "copies"), [("production", "2"), ("staging", "2"), ("qualityassurance", "1")]
)
def test_the_autoscaler_is_off_and_never_goes_below_the_copies_the_app_runs(environment, copies):
    values = (HELM / f"values.{environment}.yaml").read_text(encoding="utf-8")

    assert f"replicaCount: {copies}" in values.splitlines()
    assert autoscaling_settings(values) == {
        "enabled": "false",
        "minReplicas": copies,
        "maxReplicas": "4",
        "targetCPUAverageValue": "150m",
    }


def test_the_autoscaler_acts_on_every_setting_the_values_files_give_it():
    autoscaler = (HELM / "templates/hpa.yaml").read_text(encoding="utf-8")
    values = (HELM / "values.production.yaml").read_text(encoding="utf-8")

    for setting in autoscaling_settings(values):
        assert f".Values.autoscaling.{setting} }}}}" in autoscaler


def test_the_pod_holds_no_token_for_the_kubernetes_api():
    # The app never calls the Kubernetes API, and the vault is read with the node's own identity,
    # so the pod is given no service account token. The setting sits beside serviceAccountName in
    # the pod spec.
    chart = CHART.read_text(encoding="utf-8").splitlines()
    (account,) = [line for line in chart if line.strip().startswith("serviceAccountName:")]
    indent = account[: len(account) - len(account.lstrip())]

    assert f"{indent}automountServiceAccountToken: false" in chart
