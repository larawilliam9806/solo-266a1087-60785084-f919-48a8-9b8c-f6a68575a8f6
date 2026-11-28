"""ConfigMap 删键影响分析：业务逻辑测试（真实 HTTP + 替身）。"""
from __future__ import annotations

from app.configmap_impact import ConfigMapImpactAnalyzer, CronJobNotFound
from tests.conftest import NS

CM = "app-config"


def cronjob(name: str, containers: list[dict], init_containers: list[dict] | None = None) -> dict:
    pod_spec: dict = {"containers": containers}
    if init_containers:
        pod_spec["initContainers"] = init_containers
    return {
        "namespace": NS,
        "name": name,
        "suspend": False,
        "template": {"spec": pod_spec},
    }


def configmap(name: str, data: dict[str, str], namespace: str = NS) -> dict:
    return {"namespace": namespace, "name": name, "data": data}


def analyze(service, namespace: str, cm: str, key: str, jobs: list[str]):
    return ConfigMapImpactAnalyzer(service.k8s).analyze(namespace, cm, key, jobs)


def _container(result: dict, cron_job: str, container: str) -> dict:
    job = next(j for j in result["cronjobs"] if j["cron_job"] == cron_job)
    return next(c for c in job["containers"] if c["container"] == container)


def test_envfrom_removed_key_is_source_loss(fake_server, service):
    fake_server.seed_with_configmaps(
        [cronjob("backup-job", [{"name": "main", "envFrom": [{"configMapRef": {"name": CM}}]}])],
        [configmap(CM, {"DB_HOST": "db", "DB_PORT": "5432"})],
    )

    result = analyze(service, NS, CM, "DB_HOST", ["backup-job"])

    assert result.key_present_before is True
    assert result.has_impact
    assert result.partial is False
    change = _container(result.to_dict(), "backup-job", "main")["source_changes"][0]
    assert change["variable"] == "DB_HOST"
    assert change["before"] == {"kind": "envFrom", "config_map": CM, "key": "DB_HOST", "prefix": ""}
    assert change["after"] is None
    # 未受影响且不在请求清单内的键不出现在变化里
    assert all(
        c["variable"] != "DB_PORT"
        for j in result.cronjobs for c in j["containers"] for c in c["source_changes"]
    )
    # 输出不含配置值（DB_HOST 的值是 "db"，只在命名空间/键名里出现的子串不算）
    assert '"db"' not in str(result.to_dict())
    assert "5432" not in str(result.to_dict())


def test_required_configmap_key_ref_becomes_new_blocker(fake_server, service):
    fake_server.seed_with_configmaps(
        [
            cronjob(
                "cleanup-job",
                [
                    {
                        "name": "worker",
                        "env": [
                            {
                                "name": "TOKEN",
                                "valueFrom": {
                                    "configMapKeyRef": {"name": CM, "key": "TOKEN"}
                                },
                            }
                        ],
                    }
                ],
            )
        ],
        [configmap(CM, {"TOKEN": "secret-value"})],
    )

    result = analyze(service, NS, CM, "TOKEN", ["cleanup-job"])

    assert len(result.blocked_containers) == 1
    blocker = result.blocked_containers[0]
    assert blocker["cron_job"] == "cleanup-job"
    assert blocker["container"] == "worker"
    assert blocker["variable"] == "TOKEN"
    assert blocker["config_map"] == CM
    assert blocker["key"] == "TOKEN"
    assert "secret-value" not in str(result.to_dict())

    change = _container(result.to_dict(), "cleanup-job", "worker")["source_changes"][0]
    assert change["blocked"] is True
    assert change["before"]["kind"] == "configMapKeyRef"
    assert change["after"] is None


def test_optional_key_ref_missing_is_not_a_blocker(fake_server, service):
    fake_server.seed_with_configmaps(
        [
            cronjob(
                "report-job",
                [
                    {
                        "name": "main",
                        "env": [
                            {
                                "name": "OPT",
                                "valueFrom": {
                                    "configMapKeyRef": {
                                        "name": CM,
                                        "key": "OPT",
                                        "optional": True,
                                    }
                                },
                            }
                        ],
                    }
                ],
            )
        ],
        [configmap(CM, {"OPT": "1", "OTHER": "x"})],
    )

    result = analyze(service, NS, CM, "OPT", ["report-job"])

    assert result.blocked_containers == []
    # 可选引用从“有来源”变成“无来源”仍是一次来源变化，但不阻塞
    change = _container(result.to_dict(), "report-job", "main")["source_changes"][0]
    assert change["after"] is None
    assert "blocked" not in change


def test_explicit_env_beats_envfrom_and_is_unaffected(fake_server, service):
    fake_server.seed_with_configmaps(
        [
            cronjob(
                "backup-job",
                [
                    {
                        "name": "main",
                        "envFrom": [{"configMapRef": {"name": CM}}],
                        "env": [{"name": "MODE", "value": "prod"}],
                    }
                ],
            )
        ],
        [configmap(CM, {"MODE": "cfg", "LOG_LEVEL": "info"})],
    )

    result = analyze(service, NS, CM, "MODE", ["backup-job"])

    # 显式 env 覆盖了 envFrom 同名键，删键不影响 MODE
    assert not result.has_impact
    job = result.cronjobs[0]
    assert job["affected"] is False
    container = job["containers"][0]
    assert container["source_changes"] == []


def test_later_envfrom_with_prefix_wins_and_reports_new_source(fake_server, service):
    fake_server.seed_with_configmaps(
        [
            cronjob(
                "backup-job",
                [
                    {
                        "name": "main",
                        "envFrom": [
                            {"configMapRef": {"name": "base"}},
                            {"prefix": "APP_", "configMapRef": {"name": CM}},
                        ],
                    }
                ],
            )
        ],
        [
            configmap("base", {"APP_REGION": "legacy"}),
            configmap(CM, {"REGION": "cn"}),
        ],
    )

    result = analyze(service, NS, CM, "REGION", ["backup-job"])

    change = _container(result.to_dict(), "backup-job", "main")["source_changes"][0]
    assert change["variable"] == "APP_REGION"
    # 后声明的 CM（带前缀）覆盖了 base
    assert change["before"] == {
        "kind": "envFrom", "config_map": CM, "key": "REGION", "prefix": "APP_",
    }
    # 删掉后回落到更早声明的 base
    assert change["after"] == {
        "kind": "envFrom", "config_map": "base", "key": "APP_REGION", "prefix": "",
    }


def test_each_configmap_read_once_shared_before_and_after(fake_server, service):
    jobs = [
        cronjob("job-a", [{"name": "a", "envFrom": [{"configMapRef": {"name": CM}}]}]),
        cronjob("job-b", [{"name": "b", "envFrom": [{"configMapRef": {"name": CM}}]}]),
    ]
    fake_server.seed_with_configmaps(jobs, [configmap(CM, {"X": "1"})])

    analyze(service, NS, CM, "X", ["job-a", "job-b"])

    # 两个任务共用目标 ConfigMap，删键前后共用同一快照 -> 只读一次
    assert fake_server.configmap_gets(NS, CM) == 1


def test_configmap_read_timeout_marks_unknown_but_keeps_certain_jobs(fake_server, service):
    # 这个 ConfigMap 读不到；backup-job 仅依赖它 -> 未知
    fake_server.seed_with_configmaps(
        [
            cronjob("backup-job", [{"name": "main", "envFrom": [{"configMapRef": {"name": CM}}]}]),
            # cleanup-job 不受影响，结论仍应确定
            cronjob("cleanup-job", [{"name": "main", "envFrom": [{"configMapRef": {"name": "other"}}]}]),
        ],
        [configmap(CM, {"X": "1"}), configmap("other", {"Y": "2"})],
    )
    fake_server.add_fault({
        "method": "GET", "namespace": NS, "name": CM,
        "action": "error", "times": 1,
    })

    result = analyze(service, NS, CM, "X", ["backup-job", "cleanup-job"])

    assert result.partial is True
    assert result.key_present_before is None
    # 受影响的无法判断项被标为 unknown
    assert any(item["cron_job"] == "backup-job" for item in result.unknown)
    # 不受影响的任务照常给出“无变化”的确定结论
    cleanup = next(j for j in result.cronjobs if j["cron_job"] == "cleanup-job")
    assert cleanup["affected"] is False
    # 读取状态被记录
    reads = {r["name"]: r["status"] for r in result.configmap_reads}
    assert reads[CM] == "error"
    assert reads["other"] == "ok"


def test_configmap_delay_fault_counts_single_read(fake_server, service):
    fake_server.seed_with_configmaps(
        [cronjob("backup-job", [{"name": "m", "envFrom": [{"configMapRef": {"name": CM}}]}])],
        [configmap(CM, {"X": "1"})],
    )
    fake_server.add_fault({
        "method": "GET", "namespace": NS, "name": CM,
        "action": "delay", "delay": 1.0, "times": 1,
    })

    result = analyze(service, NS, CM, "X", ["backup-job"])

    assert result.partial is True
    assert fake_server.configmap_gets(NS, CM) == 1  # 超时后不重读


def test_missing_cronjob_raises(fake_server, service):
    fake_server.seed_with_configmaps([], [configmap(CM, {"X": "1"})])
    import pytest

    with pytest.raises(CronJobNotFound):
        analyze(service, NS, CM, "X", ["ghost-job"])


def test_absent_key_reports_no_impact(fake_server, service):
    fake_server.seed_with_configmaps(
        [cronjob("backup-job", [{"name": "m", "envFrom": [{"configMapRef": {"name": CM}}]}])],
        [configmap(CM, {"X": "1"})],
    )

    result = analyze(service, NS, CM, "NOT_THERE", ["backup-job"])

    assert result.key_present_before is False
    assert result.has_impact is False
    assert result.partial is False


def test_init_container_blocker_is_reported(fake_server, service):
    fake_server.seed_with_configmaps(
        [
            cronjob(
                "backup-job",
                [{"name": "main", "envFrom": [{"configMapRef": {"name": CM}}]}],
                init_containers=[
                    {
                        "name": "init",
                        "env": [
                            {
                                "name": "INIT_TOKEN",
                                "valueFrom": {
                                    "configMapKeyRef": {"name": CM, "key": "INIT_TOKEN"}
                                },
                            }
                        ],
                    }
                ],
            )
        ],
        [configmap(CM, {"INIT_TOKEN": "x", "X": "1"})],
    )

    result = analyze(service, NS, CM, "INIT_TOKEN", ["backup-job"])

    blocked = {b["container"] for b in result.blocked_containers}
    assert blocked == {"init"}
    assert result.blocked_containers[0]["container_type"] == "initContainers"


def test_required_target_ref_overridden_still_blocks(fake_server, service):
    """必需引用缺键会阻止启动，即使同名变量被后续常量覆盖。"""
    fake_server.seed_with_configmaps(
        [
            cronjob(
                "backup-job",
                [
                    {
                        "name": "main",
                        "env": [
                            {
                                "name": "MODE",
                                "valueFrom": {
                                    "configMapKeyRef": {"name": CM, "key": "MODE"}
                                },
                            },
                            {"name": "MODE", "value": "safe"},
                        ],
                    }
                ],
            )
        ],
        [configmap(CM, {"MODE": "prod"})],
    )

    result = analyze(service, NS, CM, "MODE", ["backup-job"])

    assert [b["variable"] for b in result.blocked_containers] == ["MODE"]
    # 最终来源仍是后面的常量 env，来源本身不变；但容器因必需引用缺键无法启动
    container = _container(result.to_dict(), "backup-job", "main")
    assert container["source_changes"] == []
    assert container["new_blockers"][0]["variable"] == "MODE"


def test_other_configmap_read_failure_only_affects_dependent_container(fake_server, service):
    """非目标 ConfigMap 读取失败只影响依赖它的来源，其他结论仍然确定。"""
    fake_server.seed_with_configmaps(
        [
            cronjob(
                "backup-job",
                [
                    {
                        "name": "main",
                        "envFrom": [{"configMapRef": {"name": "extra"}}],
                        "env": [
                            {
                                "name": "X",
                                "valueFrom": {"configMapKeyRef": {"name": CM, "key": "X"}},
                            }
                        ],
                    }
                ],
            )
        ],
        [configmap(CM, {"X": "1"}), configmap("extra", {"E": "2"})],
    )
    fake_server.add_fault({
        "method": "GET", "namespace": NS, "name": "extra",
        "action": "error", "times": 1,
    })

    result = analyze(service, NS, CM, "X", ["backup-job"])

    # 目标键来自一个成功读取的 ConfigMap，来源变化可以确定
    change = _container(result.to_dict(), "backup-job", "main")["source_changes"][0]
    assert change["variable"] == "X" and change["after"] is None
    # extra 读不到只影响 E（不受目标键影响，不应产生 unknown）
    reads = {r["name"]: r["status"] for r in result.configmap_reads}
    assert reads["extra"] == "error"
    assert result.unknown == []


def test_target_read_failure_still_reports_unaffected_jobs(fake_server, service):
    """目标 ConfigMap 读不到时，完全无关的任务仍给出确定结论。"""
    fake_server.seed_with_configmaps(
        [
            cronjob("a", [{"name": "m", "envFrom": [{"configMapRef": {"name": CM}}]}]),
            cronjob("b", [{"name": "m", "envFrom": [{"configMapRef": {"name": "other"}}]}]),
        ],
        [configmap(CM, {"X": "1"}), configmap("other", {"Y": "2"})],
    )
    fake_server.add_fault({
        "method": "GET", "namespace": NS, "name": CM, "action": "error", "times": 1,
    })

    result = analyze(service, NS, CM, "X", ["a", "b"])

    jobs = {j["cron_job"]: j for j in result.cronjobs}
    assert jobs["a"]["affected"] is False
    assert jobs["a"]["unknown"]  # 无法判断
    assert jobs["b"]["affected"] is False
    assert jobs["b"]["unknown"] == []  # 确定无影响
