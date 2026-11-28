"""容器环境变量合并规则（与 Kubernetes 语义一致）。

本模块只做“纯计算”：给定 CronJob 的 Pod 模板和一组已读取的 ConfigMap，
按容器算出某个变量名最终由谁提供。所有 ConfigMap 数据由调用方预先读取，
因此本模块不发起 I/O，也方便同一份读取结果同时用于“删键前”和“删键后”。

支持的来源（按需求限定）
------------------------
- 常量 ``env[].value``；
- ``envFrom[].configMapRef``（可带 ``prefix``）；
- ``env[].valueFrom.configMapKeyRef``（``optional`` 可能为真）。

合并优先级（高 -> 低）
----------------------
1. 显式 ``env``：同名时后声明的覆盖先声明的；
2. ``envFrom``：后声明的覆盖先声明的；
3. 显式 env 恒优先于 envFrom；显式 env 中可选的键引用缺键时“什么都不设置”，
   于是会继续沿用更早的显式 env 或 envFrom 提供的同名变量。

因此判断一个变量名的最终来源时，从最高优先级候选开始逐个检查：
- 常量 env：确定；
- configMapKeyRef：ConfigMap 可读且键存在则确定；键不存在且为可选的则继续
  往更低优先级找；键不存在且为必需则容器启动被阻止；ConfigMap 读不到则无法判断；
- envFrom：ConfigMap 可读且对应键存在则确定；否则继续；ConfigMap 读不到则无法判断。

只处理 ConfigMap 相关来源。``secretKeyRef``、``fieldRef`` 等不在需求范围内：
若它们声明了受影响的变量名，会使得该变量的最终来源“无法判断”，而不是被忽略。

缺键语义
--------
- 必需（``optional=false``，默认）的 ``configMapKeyRef`` 缺键：容器无法启动；
  无论同名变量是否被后续 env 覆盖，Kubernetes 都会在处理该条目时报错；
- 可选的 ``configMapKeyRef`` 缺键：该条目不注入变量，继续按更低优先级来源判断；
- ``envFrom`` 引用的 ConfigMap 缺某个键只是不注入该键；整份 ConfigMap 读取
  超时/上游报错时无法枚举它会注入哪些变量，相关结论标为无法判断。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


class TemplateInvalid(Exception):
    """CronJob 模板本身不合法（缺少必要结构），无法据此判断。"""


@dataclass(frozen=True)
class EnvSource:
    """一个变量的最终来源。

    kind:
      - ``literal``         常量 env.value
      - ``envFrom``         envFrom.configMapRef + prefix
      - ``configMapKeyRef`` env.valueFrom.configMapKeyRef
    """

    kind: str
    configmap: str | None = None
    key: str | None = None
    prefix: str | None = None

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"kind": self.kind}
        if self.configmap is not None:
            data["config_map"] = self.configmap
        if self.key is not None:
            data["key"] = self.key
        if self.kind == "envFrom":
            data["prefix"] = self.prefix or ""
        return data


@dataclass(frozen=True)
class ConfigMapData:
    """一份 ConfigMap 的读取结果快照。

    ``data`` 为 None 表示读取失败（超时/上游报错），无法判断任何依赖它的键；
    ``missing`` 为真表示 ConfigMap 确定不存在（404），等价于没有任何数据。
    """

    name: str
    data: Mapping[str, str] | None
    error: str | None = None
    missing: bool = False

    @property
    def readable(self) -> bool:
        return self.data is not None

    @classmethod
    def absent(cls, name: str) -> "ConfigMapData":
        return cls(name=name, data={}, missing=True)

    def without_key(self, key: str) -> "ConfigMapData":
        """返回删掉指定 data 键后的快照（不重新读取）。"""
        if self.data is None:
            return self
        return ConfigMapData(
            name=self.name,
            data={k: v for k, v in self.data.items() if k != key},
            error=self.error,
            missing=self.missing,
        )


@dataclass(frozen=True)
class ExplicitEnv:
    """一条显式 env 声明（按模板声明顺序保存）。"""

    name: str
    kind: str  # literal | configMapKeyRef | unsupported
    configmap: str | None = None
    key: str | None = None
    optional: bool = False


@dataclass(frozen=True)
class EnvFromRef:
    """一条 envFrom.configMapRef 声明（按模板声明顺序保存）。"""

    configmap: str
    prefix: str = ""
    optional: bool = False


@dataclass
class ContainerEnv:
    """一个容器解析后的环境变量声明结构。"""

    explicit: list[ExplicitEnv] = field(default_factory=list)
    env_from: list[EnvFromRef] = field(default_factory=list)

    def affected_names(self, target_configmap: str, deleted_key: str) -> set[str]:
        """删除目标键后，可能受影响的变量名集合（无需读取 ConfigMap 数据）。"""
        names: set[str] = set()
        for ref in self.env_from:
            if ref.configmap == target_configmap:
                names.add(ref.prefix + deleted_key)
        for entry in self.explicit:
            if (
                entry.kind == "configMapKeyRef"
                and entry.configmap == target_configmap
                and entry.key == deleted_key
            ):
                names.add(entry.name)
        return names

    def has_required_target_ref(self, target_configmap: str, deleted_key: str) -> bool:
        """是否存在指向 (目标 ConfigMap, 待删键) 的必需引用。

        只有这种引用在“ConfigMap 读不到”时才会让启动阻塞变得无法判断。
        """
        return any(
            entry.kind == "configMapKeyRef"
            and entry.configmap == target_configmap
            and entry.key == deleted_key
            and not entry.optional
            for entry in self.explicit
        )


@dataclass
class Winner:
    """某个变量名的胜出来源。

    ``certain`` 为假表示受不可读 ConfigMap 或未支持来源影响，无法判断；
    ``blocked`` 为真表示必需的键引用缺键，容器不会启动，因而没有最终变量。
    """

    source: EnvSource | None
    certain: bool
    reason: str | None = None
    blocked: bool = False


@dataclass
class ParsedContainer:
    container_type: str
    name: str
    env: ContainerEnv


def _parse_container_env(container: Mapping[str, Any]) -> ContainerEnv:
    env = ContainerEnv()

    env_from = container.get("envFrom") or []
    if not isinstance(env_from, list):
        raise TemplateInvalid("envFrom 不是列表")
    for entry in env_from:
        if not isinstance(entry, Mapping):
            raise TemplateInvalid("envFrom 条目格式非法")
        ref = entry.get("configMapRef")
        if not isinstance(ref, Mapping):
            # 只支持 ConfigMap 的 envFrom；secretRef 等其他来源忽略
            continue
        cm_name = ref.get("name")
        if not isinstance(cm_name, str) or not cm_name:
            raise TemplateInvalid("envFrom.configMapRef 缺少 name")
        prefix = entry.get("prefix") or ""
        if not isinstance(prefix, str):
            raise TemplateInvalid("envFrom.prefix 不是字符串")
        env.env_from.append(
            EnvFromRef(
                configmap=cm_name,
                prefix=prefix,
                optional=bool(ref.get("optional", False)),
            )
        )

    env_entries = container.get("env") or []
    if not isinstance(env_entries, list):
        raise TemplateInvalid("env 不是列表")
    for entry in env_entries:
        if not isinstance(entry, Mapping):
            raise TemplateInvalid("env 条目格式非法")
        var_name = entry.get("name")
        if not isinstance(var_name, str) or not var_name:
            raise TemplateInvalid("env 条目缺少 name")

        value_from = entry.get("valueFrom")
        if value_from is None:
            env.explicit.append(ExplicitEnv(name=var_name, kind="literal"))
            continue
        if not isinstance(value_from, Mapping):
            raise TemplateInvalid(f"env {var_name} 的 valueFrom 格式非法")
        ref = value_from.get("configMapKeyRef")
        if not isinstance(ref, Mapping):
            # secretKeyRef/fieldRef 等不在支持范围，但会覆盖同名变量的来源
            env.explicit.append(ExplicitEnv(name=var_name, kind="unsupported"))
            continue
        cm_name = ref.get("name")
        key = ref.get("key")
        if not isinstance(cm_name, str) or not cm_name or not isinstance(key, str) or not key:
            raise TemplateInvalid(f"env {var_name} 的 configMapKeyRef 缺少 name/key")
        env.explicit.append(
            ExplicitEnv(
                name=var_name,
                kind="configMapKeyRef",
                configmap=cm_name,
                key=key,
                optional=bool(ref.get("optional", False)),
            )
        )
    return env


def _container_list(pod_spec: Mapping[str, Any], kind: str) -> list[Any]:
    containers = pod_spec.get(kind) or []
    if not isinstance(containers, list):
        raise TemplateInvalid(f"{kind} 不是列表")
    return containers


def extract_containers(cronjob: Mapping[str, Any]) -> list[ParsedContainer]:
    """从 CronJob 对象中解析所有容器（initContainers 在前）。

    两类容器都参与判断：任一个容器启动失败都会阻止任务启动。
    """
    if not isinstance(cronjob, Mapping):
        raise TemplateInvalid("CronJob 对象格式非法")
    spec = cronjob.get("spec")
    if not isinstance(spec, Mapping):
        raise TemplateInvalid("CronJob 缺少 spec")
    job_template = spec.get("jobTemplate")
    if not isinstance(job_template, Mapping):
        raise TemplateInvalid("CronJob 缺少 spec.jobTemplate")
    job_spec = job_template.get("spec")
    if not isinstance(job_spec, Mapping):
        raise TemplateInvalid("CronJob 缺少 spec.jobTemplate.spec")
    pod_template = job_spec.get("template")
    if not isinstance(pod_template, Mapping):
        raise TemplateInvalid("CronJob 缺少 spec.jobTemplate.spec.template")
    pod_spec = pod_template.get("spec")
    if not isinstance(pod_spec, Mapping):
        raise TemplateInvalid("CronJob 缺少 spec.jobTemplate.spec.template.spec")

    parsed: list[ParsedContainer] = []
    for kind in ("initContainers", "containers"):
        for container in _container_list(pod_spec, kind):
            if not isinstance(container, Mapping) or not isinstance(
                container.get("name"), str
            ):
                raise TemplateInvalid(f"{kind} 中存在没有名称的容器")
            parsed.append(
                ParsedContainer(
                    container_type=kind,
                    name=container["name"],
                    env=_parse_container_env(container),
                )
            )
    return parsed


def referenced_configmaps(containers: list[ParsedContainer]) -> list[str]:
    """收集容器引用到的全部 ConfigMap 名称（去重、保持首次出现顺序）。"""
    names: list[str] = []
    for container in containers:
        for ref in container.env.env_from:
            names.append(ref.configmap)
        for entry in container.env.explicit:
            if entry.kind == "configMapKeyRef" and entry.configmap:
                names.append(entry.configmap)
    return list(dict.fromkeys(names))


def _lookup(
    name: str, configmaps: Mapping[str, ConfigMapData]
) -> ConfigMapData:
    """取读取结果快照；未提供的 ConfigMap 视为“未读取/无法判断”。"""
    cm = configmaps.get(name)
    if cm is not None:
        return cm
    return ConfigMapData(name=name, data=None, error=f"ConfigMap {name} 未被读取")


def resolve_variable(
    env: ContainerEnv,
    variable: str,
    configmaps: Mapping[str, ConfigMapData],
) -> Winner:
    """判断变量名的最终来源；无法确定时返回 ``certain=False``。"""
    # 1) 显式 env：后声明优先
    for entry in reversed(env.explicit):
        if entry.name != variable:
            continue
        if entry.kind == "literal":
            return Winner(EnvSource(kind="literal"), certain=True)
        if entry.kind == "configMapKeyRef":
            cm = _lookup(entry.configmap or "", configmaps)
            if not cm.readable:
                return Winner(
                    None,
                    certain=False,
                    reason=cm.error or f"ConfigMap {entry.configmap} 读取失败",
                )
            assert entry.key is not None
            if entry.key in cm.data:  # type: ignore[operator]
                return Winner(
                    EnvSource(
                        kind="configMapKeyRef",
                        configmap=entry.configmap,
                        key=entry.key,
                    ),
                    certain=True,
                )
            if entry.optional:
                # 可选引用缺键：不注入，继续按更低优先级来源判断
                continue
            return Winner(None, certain=True, blocked=True)
        # unsupported：无法判断它是否提供了该变量
        return Winner(
            None,
            certain=False,
            reason=(
                f"变量 {variable} 使用了未支持的来源（如 secretKeyRef/fieldRef），"
                "无法判断最终来源"
            ),
        )

    # 2) envFrom：后声明优先
    for ref in reversed(env.env_from):
        if not variable.startswith(ref.prefix):
            continue
        key = variable[len(ref.prefix):]
        if not key:
            continue
        cm = _lookup(ref.configmap, configmaps)
        if not cm.readable:
            return Winner(
                None,
                certain=False,
                reason=cm.error or f"ConfigMap {ref.configmap} 读取失败",
            )
        if key in cm.data:  # type: ignore[operator]
            return Winner(
                EnvSource(
                    kind="envFrom",
                    configmap=ref.configmap,
                    key=key,
                    prefix=ref.prefix,
                ),
                certain=True,
            )

    # 3) 确定没有任何来源提供该变量
    return Winner(None, certain=True)


def find_blockers(
    env: ContainerEnv,
    configmaps: Mapping[str, ConfigMapData],
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """返回可确定的“必需键引用缺键”阻塞项。

    键为 ``(变量名, ConfigMap, 键名)``。ConfigMap 读取失败的必需引用无法判断，
    由调用方结合目标 ConfigMap 的读取状态单独标注为未知。
    """
    blockers: dict[tuple[str, str, str], dict[str, Any]] = {}
    for entry in env.explicit:
        if entry.kind != "configMapKeyRef" or entry.optional:
            continue
        cm = _lookup(entry.configmap or "", configmaps)
        if not cm.readable:
            continue
        assert entry.key is not None
        if entry.key not in cm.data:  # type: ignore[operator]
            blockers[(entry.name, entry.configmap or "", entry.key)] = {
                "variable": entry.name,
                "kind": "configMapKeyRef",
                "config_map": entry.configmap,
                "key": entry.key,
            }
    return blockers
