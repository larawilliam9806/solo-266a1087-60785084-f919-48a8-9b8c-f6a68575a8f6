"""替身的内存存储与故障规则匹配。"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

from pydantic import BaseModel, Field


class CronJobObject(BaseModel):
    apiVersion: str = "batch/v1"
    kind: str = "CronJob"
    namespace: str
    name: str
    suspend: bool = False
    schedule: str = "*/5 * * * *"
    # Pod 模板（spec.jobTemplate.spec.template），可为空以保持与旧用例兼容
    pod_template: dict[str, Any] | None = None

    def to_k8s(self) -> dict[str, Any]:
        return {
            "apiVersion": self.apiVersion,
            "kind": self.kind,
            "metadata": {
                "name": self.name,
                "namespace": self.namespace,
                "resourceVersion": str(self.resource_version),
            },
            "spec": {
                "schedule": self.schedule,
                "suspend": self.suspend,
                "jobTemplate": {"spec": {"template": self.pod_template or {"spec": {"containers": []}}}},
            },
        }

    resource_version: int = 1


class ConfigMapObject(BaseModel):
    apiVersion: str = "v1"
    kind: str = "ConfigMap"
    namespace: str
    name: str
    data: dict[str, str] = Field(default_factory=dict)

    def to_k8s(self) -> dict[str, Any]:
        return {
            "apiVersion": self.apiVersion,
            "kind": self.kind,
            "metadata": {"name": self.name, "namespace": self.namespace},
            "data": self.data,
        }


class FaultRule(BaseModel):
    method: str = "PATCH"
    namespace: str | None = None
    name: str | None = None
    action: str = Field("delay", description="delay=先生效再挂起；drop=先生效再断连；error=返回500")
    delay: float = 30.0
    times: int = 1  # 命中多少次后自动失效；-1 表示永久
    id: str = ""


class AuditEntry(BaseModel):
    ts: float
    method: str
    path: str
    applied: bool  # 故障发生前状态是否已生效
    fault: str | None
    body: dict[str, Any] | None = None


class FakeK8sStore:
    def __init__(self) -> None:
        # key: (namespace, name) -> CronJobObject
        self.objects: dict[tuple[str, str], CronJobObject] = {}
        # key: (namespace, name) -> ConfigMapObject
        self.configmaps: dict[tuple[str, str], ConfigMapObject] = {}
        self.faults: list[FaultRule] = []
        self.audit: list[AuditEntry] = []
        # 每个 ConfigMap 被 GET 的次数，用于验证“同一轮最多读取一次”
        self.configmap_gets: dict[tuple[str, str], int] = {}
        # 不绑定事件循环：测试中多个 uvicorn 循环会复用同一模块级 store
        self.lock = threading.RLock()
        # 正在执行故障挂起/断连的请求数（供 drain 接口等待）
        self.inflight = 0

    def seed(
        self,
        namespace: str,
        name: str,
        suspend: bool,
        schedule: str = "*/5 * * * *",
        pod_template: dict[str, Any] | None = None,
    ) -> None:
        self.objects[(namespace, name)] = CronJobObject(
            namespace=namespace,
            name=name,
            suspend=suspend,
            schedule=schedule,
            pod_template=pod_template,
        )

    def seed_configmap(
        self, namespace: str, name: str, data: dict[str, str]
    ) -> None:
        self.configmaps[(namespace, name)] = ConfigMapObject(
            namespace=namespace, name=name, data=dict(data)
        )

    def get(self, namespace: str, name: str) -> CronJobObject | None:
        return self.objects.get((namespace, name))

    def get_configmap(self, namespace: str, name: str) -> ConfigMapObject | None:
        return self.configmaps.get((namespace, name))

    def match_fault(self, method: str, namespace: str, name: str) -> FaultRule | None:
        for rule in self.faults:
            if rule.method.upper() != method.upper():
                continue
            if rule.namespace and rule.namespace != namespace:
                continue
            if rule.name and rule.name != name:
                continue
            if rule.times == 0:
                continue
            return rule
        return None

    def consume(self, rule: FaultRule) -> None:
        if rule.times > 0:
            rule.times -= 1
        self.faults = [r for r in self.faults if r.times != 0]

    def log(self, method: str, path: str, applied: bool, fault: str | None,
            body: dict[str, Any] | None = None) -> None:
        self.audit.append(
            AuditEntry(
                ts=time.time(), method=method, path=path, applied=applied,
                fault=fault, body=body,
            )
        )

    def reset(self) -> None:
        self.objects.clear()
        self.configmaps.clear()
        self.faults.clear()
        self.audit.clear()
        self.configmap_gets.clear()


def parse_header_fault(header_value: str | None) -> FaultRule | None:
    """解析 X-Fake-K8s-Fault 请求头，如 {"action":"delay","delay":30}。"""
    if not header_value:
        return None
    try:
        data = json.loads(header_value)
    except json.JSONDecodeError:
        return None
    return FaultRule(**data)
