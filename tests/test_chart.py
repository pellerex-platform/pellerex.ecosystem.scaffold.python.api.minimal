"""The chart's Kubernetes checks act on the health test, which runs once a minute: out of traffic
after two failed tests, restarted after five, about 5 minutes, and an answer that takes over 5
seconds counts as failed. Its autoscaler is off until the app's owner switches it on. Its names
fit, however long the app's own name is, and the release file installs it under a name of its own.
Its pod holds no token for the Kubernetes API. And a pod that stops waits 15 seconds first, so the
calls it holds finish, with up to 2 minutes in all to leave."""

from pathlib import Path

import pytest

HELM = Path(__file__).parent.parent / "infrastructure/Helm"
CHART = HELM / "templates/deployment.yaml"
RELEASE_FILE = Path(__file__).parent.parent / ".github/workflows/cd.yaml"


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


def test_no_kubernetes_check_calls_the_database_check():
    # The database check signs in to the database on every call, so a Kubernetes check calling it
    # would take the pod out of traffic, and restart it, whenever the database is down.
    assert "/health/database" not in CHART.read_text(encoding="utf-8")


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


# Kubernetes allows 63 characters in the name of a volume and of a container. The vault's volume has
# a fixed name, as it only has to be unique in the app's own pod, and the container's name is cut.
@pytest.mark.parametrize("environment", ["production", "staging", "qualityassurance"])
def test_every_name_fits_when_the_app_and_its_app_space_have_40_characters_each(environment):
    long_app_name = f"{'a' * 40}-{'b' * 40}"
    values = (HELM / f"values.{environment}.yaml").read_text(encoding="utf-8")
    lines = values.replace("RepoUniqueNormalisedIdentifier", long_app_name).splitlines()
    starts = "- name: "
    names = [
        line.strip().removeprefix(starts).strip('"')
        for line in lines
        if line.strip().startswith(starts)
    ]
    container_name = '        - name: {{ .Chart.Name | trunc 63 | trimSuffix "-" }}'

    assert names.count("keyvault-volume") == 2
    assert [name for name in names if len(name) > 63] == []
    assert container_name in CHART.read_text(encoding="utf-8").splitlines()


def test_the_pod_holds_no_token_for_the_kubernetes_api():
    # The app never calls the Kubernetes API, and the vault is read with the node's own identity,
    # so the pod is given no service account token. The setting sits beside serviceAccountName in
    # the pod spec.
    chart = CHART.read_text(encoding="utf-8").splitlines()
    (account,) = [line for line in chart if line.strip().startswith("serviceAccountName:")]
    indent = account[: len(account) - len(account.lstrip())]

    assert f"{indent}automountServiceAccountToken: false" in chart


def test_a_pod_that_stops_waits_15_seconds_before_the_app_is_told_to_stop():
    # The front door stops sending to the pod first, and the calls it holds finish, their records
    # with them, as in the platform charts. The wait sits in the app container, beside its
    # imagePullPolicy.
    chart = CHART.read_text(encoding="utf-8").splitlines()
    (pull_policy,) = [line for line in chart if line.strip().startswith("imagePullPolicy:")]
    indent = pull_policy[: len(pull_policy) - len(pull_policy.lstrip())]
    start = chart.index(f"{indent}lifecycle:")

    assert chart[start : start + 4] == [
        f"{indent}lifecycle:",
        f"{indent}  preStop:",
        f"{indent}    sleep:",
        f"{indent}      seconds: 15",
    ]


def test_a_pod_that_stops_has_up_to_2_minutes_in_all_to_leave():
    # The 15 second wait, then the time the app takes to finish its calls, and spare. Set once, in
    # the pod spec beside serviceAccountName, and in no values file.
    chart = CHART.read_text(encoding="utf-8").splitlines()
    (account,) = [line for line in chart if line.strip().startswith("serviceAccountName:")]
    indent = account[: len(account) - len(account.lstrip())]
    stop_times = [line for line in chart if "terminationGracePeriodSeconds" in line]

    assert stop_times == [f"{indent}terminationGracePeriodSeconds: 120"]
    for values in HELM.glob("values*.yaml"):
        assert "terminationGracePeriodSeconds" not in values.read_text(encoding="utf-8")


@pytest.mark.parametrize("environment", ["production", "staging", "qualityassurance"])
def test_no_values_file_names_a_node_collector_so_the_app_sends_no_otlp(environment):
    # The address that switches the traces and log lines to a shard's node collector on comes with
    # the templates' AWS values, not here.
    values = (HELM / f"values.{environment}.yaml").read_text(encoding="utf-8").splitlines()

    assert 'nodeCollectorEndpoint: ""' in values


def test_the_pod_is_given_the_node_collector_address_only_when_the_shard_names_one():
    # Inside the with block, an empty value writes nothing: the variable is left out of the pod.
    chart = CHART.read_text(encoding="utf-8").splitlines()
    start = [line.strip() for line in chart].index("{{- with .Values.nodeCollectorEndpoint }}")
    indent = chart[start][: len(chart[start]) - len(chart[start].lstrip())]

    assert chart[start : start + 4] == [
        f"{indent}{{{{- with .Values.nodeCollectorEndpoint }}}}",
        f"{indent}- name: OTEL_EXPORTER_OTLP_ENDPOINT",
        f"{indent}  value: {{{{ . | quote }}}}",
        f"{indent}{{{{- end }}}}",
    ]
    assert sum("OTEL_EXPORTER_OTLP_ENDPOINT" in line for line in chart) == 1


# The release file names what the cluster installs the app as, once for each environment. The setup
# fills the mark in with the app's own name, hyphens kept, so no two apps of an app space are
# installed under one name. The Dockerfile's unit-tests stage copies in only the chart and the code.
@pytest.mark.skipif(not RELEASE_FILE.exists(), reason="the release file is not in this build")
def test_the_app_is_installed_under_a_name_of_its_own_in_every_environment():
    lines = [line.strip() for line in RELEASE_FILE.read_text(encoding="utf-8").splitlines()]
    installed_names = [line for line in lines if line.startswith("helm_release_name")]

    assert installed_names == ['helm_release_name: "<managed-service-name>-app"'] * 3
