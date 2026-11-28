"""纯计算单测：Kubernetes 环境变量合并语义。

不启动 HTTP，直接构造 CronJob 子结构与 ConfigMap 快照。
"""
from __future__ import annotations

from app.env_resolve import (
    ConfigMapData,
    EnvSource,
    ParsedContainer,
    extract_containers,
    find_blockers,
    resolve_variable,
)


def _cronjob(containers: list[dict], init_containers: list[dict] | None = None) -> dict:
    pod_spec: dict = {"containers": containers}
    if init_containers:
        pod_spec["initContainers"] = init_containers
    return {
        "spec": {
            "jobTemplate": {
                "spec": {"template": {"spec": pod_spec}}
            }
        }
    }


def _env_of(container: dict) -> ParsedContainer:
    return extract_containers(_cronjob([container]))[0]


def _cm(name: str, data: dict[str, str]) -> ConfigMapData:
    return ConfigMapData(name=name, data=data)


def test_envfrom_order_later_wins_and_prefix():
    container = {
        "name": "c",
        "envFrom": [
            {"configMapRef": {"name": "cm-a"}},
            {"prefix": "P_", "configMapRef": {"name": "cm-b"}},
        ],
    }
    env = _env_of(container).env
    snapshots = {
        "cm-a": _cm("cm-a", {"FOO": "1", "P_BAR": "a"}),
        "cm-b": _cm("cm-b", {"BAR": "2", "FOO": "b"}),
    }
    # cm-b 后声明：P_FOO 来自 cm-b（前缀不同，不冲突）
    assert resolve_variable(env, "P_FOO", snapshots).source == EnvSource(
        kind="envFrom", configmap="cm-b", key="FOO", prefix="P_"
    )
    # 名字 P_BAR 同时可能来自 cm-a 的键 P_BAR 与 cm-b 的 BAR（带前缀）
    # cm-b 后声明，胜出
    assert resolve_variable(env, "P_BAR", snapshots).source == EnvSource(
        kind="envFrom", configmap="cm-b", key="BAR", prefix="P_"
    )
    # 普通 FOO 只被 cm-a 提供
    assert resolve_variable(env, "FOO", snapshots).source == EnvSource(
        kind="envFrom", configmap="cm-a", key="FOO", prefix=""
    )


def test_explicit_env_beats_envfrom():
    container = {
        "name": "c",
        "envFrom": [{"configMapRef": {"name": "cm"}}],
        "env": [{"name": "FOO", "value": "x"}],
    }
    env = _env_of(container).env
    assert resolve_variable(env, "FOO", {"cm": _cm("cm", {"FOO": "y"})}).source == (
        EnvSource(kind="literal")
    )


def test_later_explicit_env_wins():
    container = {
        "name": "c",
        "env": [
            {"name": "FOO", "valueFrom": {"configMapKeyRef": {"name": "a", "key": "k"}}},
            {"name": "FOO", "value": "const"},
        ],
    }
    env = _env_of(container).env
    assert resolve_variable(
        env, "FOO", {"a": _cm("a", {"k": "v"})}
    ).source == EnvSource(kind="literal")


def test_optional_missing_key_falls_back_to_envfrom():
    container = {
        "name": "c",
        "envFrom": [{"configMapRef": {"name": "cm"}}],
        "env": [
            {
                "name": "FOO",
                "valueFrom": {
                    "configMapKeyRef": {"name": "other", "key": "gone", "optional": True}
                },
            }
        ],
    }
    env = _env_of(container).env
    snapshots = {"cm": _cm("cm", {"FOO": "from-envfrom"}), "other": _cm("other", {})}
    winner = resolve_variable(env, "FOO", snapshots)
    assert winner.certain and not winner.blocked
    assert winner.source == EnvSource(
        kind="envFrom", configmap="cm", key="FOO", prefix=""
    )
    # 可选引用缺键不算启动阻塞
    assert find_blockers(env, snapshots) == {}


def test_optional_missing_key_without_fallback_has_no_source():
    container = {
        "name": "c",
        "env": [
            {
                "name": "FOO",
                "valueFrom": {
                    "configMapKeyRef": {"name": "cm", "key": "gone", "optional": True}
                },
            }
        ],
    }
    env = _env_of(container).env
    winner = resolve_variable(env, "FOO", {"cm": _cm("cm", {})})
    assert winner.certain and not winner.blocked and winner.source is None


def test_required_missing_key_blocks_even_if_overridden():
    """必需引用缺键时容器无法启动，即使同名变量被后面的常量 env 覆盖。"""
    container = {
        "name": "c",
        "env": [
            {
                "name": "FOO",
                "valueFrom": {"configMapKeyRef": {"name": "cm", "key": "gone"}},
            },
            {"name": "FOO", "value": "const"},
        ],
    }
    env = _env_of(container).env
    snapshots = {"cm": _cm("cm", {})}
    blockers = find_blockers(env, snapshots)
    assert ("FOO", "cm", "gone") in blockers


def test_unreadable_configmap_is_uncertain():
    env = _env_of(
        {
            "name": "c",
            "env": [
                {
                    "name": "FOO",
                    "valueFrom": {"configMapKeyRef": {"name": "cm", "key": "k"}},
                }
            ],
        }
    ).env
    snapshots = {"cm": ConfigMapData(name="cm", data=None, error="timeout")}
    winner = resolve_variable(env, "FOO", snapshots)
    assert not winner.certain
    # 读不到时不能断言存在阻塞
    assert find_blockers(env, snapshots) == {}


def test_unsupported_source_makes_variable_uncertain():
    env = _env_of(
        {
            "name": "c",
            "env": [
                {"name": "FOO", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}}
            ],
        }
    ).env
    winner = resolve_variable(env, "FOO", {})
    assert not winner.certain
