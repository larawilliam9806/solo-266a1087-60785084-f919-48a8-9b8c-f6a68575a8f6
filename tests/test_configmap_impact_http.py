"""ConfigMap 删键影响分析的 HTTP 接口测试。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import main as web
from tests.conftest import NS


@pytest.fixture
def client(service, monkeypatch) -> TestClient:
    monkeypatch.setattr(web, "service", service)
    monkeypatch.setattr(web, "db", service.db)
    monkeypatch.setattr(web, "k8s", service.k8s)
    monkeypatch.setattr(
        web, "impact_analyzer", web.ConfigMapImpactAnalyzer(service.k8s)
    )
    return TestClient(web.app)


def _seed(fake_server, extra_cm: dict | None = None) -> None:
    fake_server.seed_with_configmaps(
        [
            {
                "namespace": NS,
                "name": "backup-job",
                "suspend": False,
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "main",
                                "envFrom": [{"configMapRef": {"name": "app-config"}}],
                            }
                        ]
                    }
                },
            }
        ],
        [
            {"namespace": NS, "name": "app-config", "data": {"DB_HOST": "db", **(extra_cm or {})}},
        ],
    )


def test_http_impact_endpoint_reports_source_change(client, fake_server):
    _seed(fake_server)

    r = client.post(
        "/configmap-impact",
        json={
            "namespace": NS,
            "configmap": "app-config",
            "key": "DB_HOST",
            "cron_jobs": ["backup-job"],
        },
    )

    assert r.status_code == 200
    body = r.json()
    assert body["namespace"] == NS
    assert body["configmap"] == "app-config"
    assert body["deleted_key"] == "DB_HOST"
    assert body["key_present_before"] is True
    assert body["has_impact"] is True
    assert body["partial"] is False
    change = body["cronjobs"][0]["containers"][0]["source_changes"][0]
    assert change["variable"] == "DB_HOST"
    assert change["before"]["kind"] == "envFrom"
    assert change["after"] is None


def test_http_impact_accepts_snake_case_alias(client, fake_server):
    _seed(fake_server)
    r = client.post(
        "/configmap-impact",
        json={
            "namespace": NS,
            "config_map": "app-config",
            "data_key": "DB_HOST",
            "cronjobs": ["backup-job"],
        },
    )
    assert r.status_code == 200
    assert r.json()["deleted_key"] == "DB_HOST"


def test_http_impact_accepts_get_query_form(client, fake_server):
    _seed(fake_server)
    r = client.get(
        "/configmap-impact",
        params={
            "namespace": NS,
            "configmap": "app-config",
            "key": "DB_HOST",
            "cron_jobs": ["backup-job"],
        },
    )
    assert r.status_code == 200
    assert r.json()["has_impact"] is True


def test_http_impact_unknown_cronjob_is_404(client, fake_server):
    _seed(fake_server)
    r = client.post(
        "/configmap-impact",
        json={
            "namespace": NS,
            "configmap": "app-config",
            "key": "DB_HOST",
            "cron_jobs": ["ghost-job"],
        },
    )
    assert r.status_code == 404


def test_http_impact_validation_error_on_empty_jobs(client):
    r = client.post(
        "/configmap-impact",
        json={"namespace": NS, "configmap": "x", "key": "k", "cron_jobs": []},
    )
    assert r.status_code == 422


def test_http_impact_is_read_only(client, fake_server):
    """分析接口不得修改 CronJob 或 ConfigMap。"""
    _seed(fake_server)
    before_cm = fake_server.admin("GET", f"/__admin__/configmap-state/{NS}/app-config").json()
    before_cj = fake_server.state(NS, "backup-job")

    client.post(
        "/configmap-impact",
        json={
            "namespace": NS,
            "configmap": "app-config",
            "key": "DB_HOST",
            "cron_jobs": ["backup-job"],
        },
    )

    assert fake_server.admin(
        "GET", f"/__admin__/configmap-state/{NS}/app-config"
    ).json() == before_cm
    after_cj = fake_server.state(NS, "backup-job")
    assert after_cj["spec"]["suspend"] == before_cj["spec"]["suspend"]
    assert all(r["method"] == "GET" for r in fake_server.requests())


def test_http_impact_configmap_read_failure_returns_partial(client, fake_server):
    _seed(fake_server)
    fake_server.add_fault({
        "method": "GET", "namespace": NS, "name": "app-config",
        "action": "error", "times": 1,
    })

    r = client.post(
        "/configmap-impact",
        json={
            "namespace": NS,
            "configmap": "app-config",
            "key": "DB_HOST",
            "cron_jobs": ["backup-job"],
        },
    )

    assert r.status_code == 200
    body = r.json()
    assert body["partial"] is True
    assert body["unknown"]
    assert body["configmap_reads"][0]["status"] == "error"
