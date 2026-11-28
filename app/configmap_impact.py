"""只读分析：删除 ConfigMap 某个 data 键对 CronJob 环境变量的影响。

分析口径
--------
- 只看 ``CronJob.spec.jobTemplate.spec.template.spec`` 下的 ``initContainers``
  和 ``containers``，按容器分别比较；
- 只处理常量 ``env``、``envFrom.configMapRef``、``env.valueFrom.configMapKeyRef``；
- 报告两类变化：
  1. **新增启动阻塞**：删键后出现、删键前不存在的“必需键引用缺键”；
  2. **变量直接来源变化**：变量的最终提供者（literal/envFrom/configMapKeyRef，
     含 ConfigMap 与键名）发生变化，或变量从“有来源”变为“无来源”/反之。

读取策略
--------
- 每份 ConfigMap 在同一轮分析中**最多读取一次**；删键前后共用同一份快照，
  删键后视图只是内存中把目标键去掉（``ConfigMapData.without_key``），不再请求；
- CronJob 模板也按清单读取，不清单以外的对象；
- 读取超时/上游报错时，已能确定的结论照常输出；受该读取失败影响、无法判断
  的结果标为 ``unknown``，不臆造“无变化”。

输出中不包含任何配置值：只给出变量名、来源种类、ConfigMap/键名。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from .env_resolve import (
    ConfigMapData,
    ContainerEnv,
    EnvSource,
    ParsedContainer,
    TemplateInvalid,
    extract_containers,
    find_blockers,
    referenced_configmaps,
    resolve_variable,
)
from .k8s_client import K8sClient, K8sPermanentError, K8sRetryableError


class CronJobNotFound(Exception):
    """请求清单中的 CronJob 在集群中不存在。"""


@dataclass
class _ContainerFindings:
    container: str
    container_type: str
    new_blockers: list[dict[str, Any]] = field(default_factory=list)
    source_changes: list[dict[str, Any]] = field(default_factory=list)
    unknown: list[dict[str, Any]] = field(default_factory=list)

    @property
    def affected(self) -> bool:
        return bool(self.new_blockers or self.source_changes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "container": self.container,
            "container_type": self.container_type,
            "affected": self.affected,
            "new_blockers": self.new_blockers,
            "source_changes": self.source_changes,
            "unknown": self.unknown,
        }


@dataclass
class AnalysisResult:
    namespace: str
    configmap: str
    deleted_key: str
    # 目标键在删键前是否存在（ConfigMap 读取失败时为 None）
    key_present_before: bool | None = None
    # 删键后新增了启动阻塞的容器（扁平汇总，便于快速浏览）
    blocked_containers: list[dict[str, Any]] = field(default_factory=list)
    # 按 CronJob 分组的明细
    cronjobs: list[dict[str, Any]] = field(default_factory=list)
    # 因读取失败/来源不支持而无法判断的条目
    unknown: list[dict[str, Any]] = field(default_factory=list)
    # 本轮读取的 ConfigMap 及其状态（ok/not_found/error）
    configmap_reads: list[dict[str, Any]] = field(default_factory=list)
    partial: bool = False

    @property
    def has_impact(self) -> bool:
        return any(job["affected"] for job in self.cronjobs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "namespace": self.namespace,
            "configmap": self.configmap,
            "deleted_key": self.deleted_key,
            "key_present_before": self.key_present_before,
            "has_impact": self.has_impact,
            "partial": self.partial,
            "blocked_containers": self.blocked_containers,
            "cronjobs": self.cronjobs,
            "unknown": self.unknown,
            "configmap_reads": self.configmap_reads,
        }


class ConfigMapImpactAnalyzer:
    """只读分析器；不写任何集群对象，也不触碰本地 SQLite。"""

    def __init__(self, k8s: K8sClient) -> None:
        self.k8s = k8s

    # ------------------------------------------------------------------ #
    # 读取
    # ------------------------------------------------------------------ #
    def _read_configmaps(
        self, namespace: str, names: list[str]
    ) -> dict[str, ConfigMapData]:
        """每份 ConfigMap 最多读取一次；失败归一化为带错误信息的快照。"""
        snapshots: dict[str, ConfigMapData] = {}
        for name in names:
            if name in snapshots:
                continue
            try:
                data = self.k8s.get_configmap(namespace, name)
            except (K8sRetryableError, K8sPermanentError) as exc:
                snapshots[name] = ConfigMapData(
                    name=name, data=None, error=f"读取 ConfigMap 失败：{exc}"
                )
                continue
            if data is None:
                snapshots[name] = ConfigMapData.absent(name)
            else:
                snapshots[name] = ConfigMapData(name=name, data=data)
        return snapshots

    def analyze(
        self,
        namespace: str,
        configmap: str,
        deleted_key: str,
        cron_jobs: list[str],
    ) -> AnalysisResult:
        unique_jobs = list(dict.fromkeys(cron_jobs))
        result = AnalysisResult(
            namespace=namespace, configmap=configmap, deleted_key=deleted_key
        )

        # 1) 读取 CronJob 模板。404 视为请求清单错误；读取失败只影响该任务。
        parsed: dict[str, list[ParsedContainer]] = {}
        for name in unique_jobs:
            try:
                obj = self.k8s.get_cronjob(namespace, name)
            except (K8sRetryableError, K8sPermanentError) as exc:
                result.cronjobs.append(
                    {
                        "cron_job": name,
                        "affected": False,
                        "containers": [],
                        "unknown": [
                            {
                                "cron_job": name,
                                "reason": f"读取 CronJob 模板失败，无法判断：{exc}",
                            }
                        ],
                    }
                )
                result.unknown.append(
                    {
                        "cron_job": name,
                        "reason": f"读取 CronJob 模板失败，无法判断：{exc}",
                    }
                )
                result.partial = True
                continue
            if obj is None:
                raise CronJobNotFound(f"CronJob {namespace}/{name} 不存在")
            try:
                parsed[name] = extract_containers(obj)
            except TemplateInvalid as exc:
                result.cronjobs.append(
                    {
                        "cron_job": name,
                        "affected": False,
                        "containers": [],
                        "unknown": [
                            {"cron_job": name, "reason": f"CronJob 模板无法解析：{exc}"}
                        ],
                    }
                )
                result.unknown.append(
                    {"cron_job": name, "reason": f"CronJob 模板无法解析：{exc}"}
                )
                result.partial = True

        # 2) 收集需要读取的 ConfigMap（含目标本身），每份只读一次
        needed: list[str] = []
        for name in unique_jobs:
            for container in parsed.get(name, []):
                needed.extend(referenced_configmaps([container]))
        if configmap not in needed:
            needed.append(configmap)
        snapshots = self._read_configmaps(namespace, list(dict.fromkeys(needed)))

        target = snapshots[configmap]
        if target.readable:
            result.key_present_before = deleted_key in (target.data or {})
            after = target.without_key(deleted_key)
        else:
            after = target
        after_snapshots = dict(snapshots)
        after_snapshots[configmap] = after

        for name, snap in snapshots.items():
            entry: dict[str, Any] = {"name": name}
            if snap.readable:
                entry["status"] = "not_found" if snap.missing else "ok"
            else:
                entry["status"] = "error"
                entry["error"] = snap.error
                result.partial = True
            result.configmap_reads.append(entry)

        # 3) 逐任务、逐容器比较删键前后
        for name in unique_jobs:
            containers = parsed.get(name)
            if containers is None:
                continue
            container_findings = self._compare_cronjob(
                containers, snapshots, after_snapshots, configmap, deleted_key
            )
            job_unknown: list[dict[str, Any]] = []
            for finding in container_findings:
                for item in finding["unknown"]:
                    entry = {
                        "cron_job": name,
                        "container": finding["container"],
                        "container_type": finding["container_type"],
                        **item,
                    }
                    job_unknown.append(entry)
                    result.unknown.append(entry)
            result.cronjobs.append(
                {
                    "cron_job": name,
                    "affected": any(c["affected"] for c in container_findings),
                    "containers": container_findings,
                    "unknown": job_unknown,
                }
            )
            for finding in container_findings:
                for blocker in finding["new_blockers"]:
                    result.blocked_containers.append(
                        {
                            "cron_job": name,
                            "container": finding["container"],
                            "container_type": finding["container_type"],
                            **blocker,
                        }
                    )

        # 保持 CronJob 明细与请求清单顺序一致
        order = {name: index for index, name in enumerate(unique_jobs)}
        result.cronjobs.sort(key=lambda item: order.get(item["cron_job"], 0))
        result.partial = result.partial or bool(result.unknown)
        return result

    # ------------------------------------------------------------------ #
    # 比较
    # ------------------------------------------------------------------ #
    def _compare_cronjob(
        self,
        containers: list[ParsedContainer],
        before: Mapping[str, ConfigMapData],
        after: Mapping[str, ConfigMapData],
        target_configmap: str,
        deleted_key: str,
    ) -> list[dict[str, Any]]:
        return [
            self._compare_container(
                container, before, after, target_configmap, deleted_key
            ).to_dict()
            for container in containers
        ]

    def _compare_container(
        self,
        container: ParsedContainer,
        before: Mapping[str, ConfigMapData],
        after: Mapping[str, ConfigMapData],
        target_configmap: str,
        deleted_key: str,
    ) -> _ContainerFindings:
        env: ContainerEnv = container.env
        finding = _ContainerFindings(
            container=container.name, container_type=container.container_type
        )
        affected_names = env.affected_names(target_configmap, deleted_key)

        # 3.1 启动阻塞：比较删键前后的“必需引用缺键”集合
        blockers_before = find_blockers(env, before)
        blockers_after = find_blockers(env, after)
        for key, blocker in blockers_after.items():
            if key in blockers_before:
                continue
            finding.new_blockers.append(dict(blocker))

        # 目标 ConfigMap 读不到时：仅当容器确有针对该键的必需引用，
        # 才无法判断删键后是否会产生新的启动阻塞。
        target_before = before.get(target_configmap)
        if (
            target_before is not None
            and not target_before.readable
            and env.has_required_target_ref(target_configmap, deleted_key)
        ):
            finding.unknown.append(
                {
                    "kind": "startup_blockers",
                    "config_map": target_configmap,
                    "key": deleted_key,
                    "reason": target_before.error
                    or f"无法读取 ConfigMap {target_configmap}，无法判断启动阻塞",
                }
            )

        if not affected_names:
            return finding

        # 3.2 变量来源变化：仅比较可能受该键影响的变量名
        for variable in sorted(affected_names):
            win_before = resolve_variable(env, variable, before)
            win_after = resolve_variable(env, variable, after)

            if not win_before.certain or not win_after.certain:
                finding.unknown.append(
                    {
                        "kind": "source",
                        "variable": variable,
                        "reason": win_before.reason
                        or win_after.reason
                        or "来源无法判断",
                    }
                )
                continue

            if win_before.blocked or win_after.blocked:
                # 必需引用缺键：变量没有最终来源，容器也不会启动。
                # 新增阻塞已单列；这里如实记录来源“消失/出现”。
                if win_before.source != win_after.source:
                    finding.source_changes.append(
                        self._change_entry(
                            variable,
                            win_before.source,
                            win_after.source,
                            blocked=True,
                        )
                    )
                continue

            if win_before.source == win_after.source:
                continue

            finding.source_changes.append(
                self._change_entry(variable, win_before.source, win_after.source)
            )

        return finding

    @staticmethod
    def _change_entry(
        variable: str,
        before: EnvSource | None,
        after: EnvSource | None,
        blocked: bool = False,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "variable": variable,
            "before": _source_dict(before),
            "after": _source_dict(after),
        }
        if blocked:
            entry["blocked"] = True
        return entry


def _source_dict(source: EnvSource | None) -> dict[str, Any] | None:
    if source is None:
        return None
    return source.as_dict()
