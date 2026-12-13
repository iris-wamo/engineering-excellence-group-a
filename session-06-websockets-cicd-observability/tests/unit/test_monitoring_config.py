from __future__ import annotations

import json
import re
from pathlib import Path

import yaml
from prometheus_client import REGISTRY

import app.observability.celery_metrics
import app.observability.http
import app.observability.metrics  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
MONITORING = ROOT / "monitoring"
DASHBOARD = MONITORING / "grafana" / "dashboards" / "taskflow-overview.json"

EXTERNAL_METRICS = {"up", "probe_success", "ALERTS"}
PROMQL_WORDS = {
    "sum",
    "by",
    "rate",
    "increase",
    "histogram_quantile",
    "scalar",
    "vector",
    "count",
    "max",
    "or",
    "and",
    "le",
    "without",
    "humanize",
}


def _app_metric_names() -> set[str]:
    suffixes = {
        "counter": ("_total", "_created"),
        "histogram": ("_bucket", "_count", "_sum", "_created"),
        "gauge": ("",),
    }
    names: set[str] = set()
    for metric in REGISTRY.collect():
        names.add(metric.name)
        names.update(metric.name + suffix for suffix in suffixes.get(metric.type, ()))
    return names


def _metric_names(expr: str) -> set[str]:
    without_strings = re.sub(r'"[^"]*"', '""', expr)
    without_labels = re.sub(r"\{[^}]*\}", "", without_strings)
    without_labels = re.sub(r"\b(by|without)\s*\([^)]*\)", "", without_labels)
    without_ranges = re.sub(r"\[[^\]]*\]", "", without_labels)
    tokens = set(re.findall(r"[A-Za-z_:][A-Za-z0-9_:]*", without_ranges))
    return {
        token
        for token in tokens
        if token not in PROMQL_WORDS and ("_" in token or token in EXTERNAL_METRICS)
    }


def _alerts() -> list[dict]:
    groups = yaml.safe_load((MONITORING / "prometheus" / "alerts.yml").read_text())
    return [rule for group in groups["groups"] for rule in group["rules"]]


def _dashboard_exprs() -> list[str]:
    dashboard = json.loads(DASHBOARD.read_text())
    return [
        target["expr"]
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
    ]


def test_dashboard_and_alerts_only_use_metrics_the_app_exports():
    known = _app_metric_names() | EXTERNAL_METRICS
    exprs = _dashboard_exprs() + [rule["expr"] for rule in _alerts()]
    unknown = {name for expr in exprs for name in _metric_names(expr)} - known
    assert not unknown, f"dashboard/alerts reference unknown metrics: {unknown}"


def test_dashboard_has_the_required_panels():
    dashboard = json.loads(DASHBOARD.read_text())
    titles = {panel["title"] for panel in dashboard["panels"]}
    assert dashboard["uid"] == "taskflow-overview"
    for required in (
        "Request rate by route",
        "Error rate by status class",
        "p95 latency by route",
        "Live WebSocket connections",
        "Celery failures and retries",
    ):
        assert required in titles
    datasources = {
        panel["datasource"]["uid"]
        for panel in dashboard["panels"]
        if "datasource" in panel
    }
    assert datasources == {"prometheus"}


def test_alerts_cover_errors_latency_readiness_and_worker_failures():
    alerts = {rule["alert"]: rule for rule in _alerts()}
    for name in (
        "TaskflowApiHighErrorRate",
        "TaskflowApiHighLatency",
        "TaskflowTaskReadSloErrorRate",
        "TaskflowTaskReadSloLatency",
        "TaskflowApiNotReady",
        "TaskflowWorkerDown",
        "TaskflowCeleryTaskFailures",
    ):
        assert name in alerts
        assert alerts[name]["labels"]["severity"] in {"warning", "critical"}
    assert "probe_success" in alerts["TaskflowApiNotReady"]["expr"]
    assert "0.25" in alerts["TaskflowTaskReadSloLatency"]["expr"]


def test_prometheus_scrapes_api_worker_and_readiness_probe():
    config = yaml.safe_load((MONITORING / "prometheus" / "prometheus.yml").read_text())
    jobs = {job["job_name"]: job for job in config["scrape_configs"]}
    api_targets = jobs["taskflow-api"]["static_configs"][0]["targets"]
    assert "api:8000" in api_targets
    assert jobs["taskflow-worker"]["static_configs"][0]["targets"] == [
        "celery-worker:9808"
    ]
    assert jobs["api-readiness"]["metrics_path"] == "/probe"
    assert config["rule_files"] == ["/etc/prometheus/alerts.yml"]
