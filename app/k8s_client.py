"""Kubernetes CronJob / ConfigMap 客户端。

真实集群与本地替身共用同一接口；所有异常被归一化为两种业务异常：
- ``K8sRetryableError``：超时、连接失败、5xx/409，目标状态可能已生效或暂时不可读；
- ``K8sPermanentError``：确定性的失败（如 403），重试无意义。

读取类接口对 404 返回 ``None``，由调用方表达“对象不存在”这一确定结论；
PATCH 仍将 404 归一化为 ``K8sPermanentError``。
"""
from __future__ import annotations

from typing import Any

import httpx

_CRONJOB_API = (
    "/apis/batch/v1/namespaces/{namespace}/cronjobs/{name}"
)
_CONFIGMAP_API = (
    "/api/v1/namespaces/{namespace}/configmaps/{name}"
)


class K8sRetryableError(Exception):
    """请求失败但目标状态可能已生效（超时、连接错误、服务端错误）——必须可重试。"""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class K8sPermanentError(Exception):
    """确定性的失败（如 404 CronJob 不存在），重试无意义。"""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class K8sClient:
    def __init__(
        self,
        base_url: str,
        timeout: float,
        token: str | None = None,
        ca_file: str | None = None,
    ) -> None:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        verify = ca_file if ca_file else True
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=timeout,
            verify=verify,
        )

    # ------------------------------------------------------------------ #
    # 通用请求
    # ------------------------------------------------------------------ #
    def _get_object(self, url: str, what: str) -> dict[str, Any] | None:
        """GET 单个对象；404 返回 None，其余错误归一化为业务异常。"""
        try:
            resp = self._http.get(url)
        except httpx.HTTPError as exc:
            raise K8sRetryableError(f"GET {what} 失败：{exc!r}") from exc
        if resp.status_code == 404:
            return None
        if resp.status_code >= 500 or resp.status_code == 409:
            raise K8sRetryableError(
                f"GET {what} 返回 {resp.status_code}", resp.status_code
            )
        if resp.status_code >= 400:
            raise K8sPermanentError(
                f"GET {what} 返回 {resp.status_code}: {resp.text[:200]}",
                resp.status_code,
            )
        try:
            body = resp.json()
        except ValueError as exc:
            raise K8sRetryableError(f"GET {what} 返回非法 JSON：{exc!r}") from exc
        if not isinstance(body, dict):
            raise K8sRetryableError(f"GET {what} 返回非对象响应")
        return body

    # ------------------------------------------------------------------ #
    # CronJob
    # ------------------------------------------------------------------ #
    def get_cronjob(self, namespace: str, name: str) -> dict[str, Any] | None:
        """读取完整 CronJob 对象；不存在返回 None。"""
        url = _CRONJOB_API.format(namespace=namespace, name=name)
        return self._get_object(url, f"CronJob {namespace}/{name}")

    def get_suspend(self, namespace: str, name: str) -> bool:
        obj = self.get_cronjob(namespace, name)
        if obj is None:
            raise K8sPermanentError("CronJob 不存在（404）", 404)
        spec = obj.get("spec")
        return bool(spec.get("suspend", False)) if isinstance(spec, dict) else False

    def patch_suspend(self, namespace: str, name: str, suspend: bool) -> bool:
        """将 spec.suspend 改为目标值并返回集群中的最新值。

        注意：超时/连接错误时 PATCH 可能已经在服务端生效，
        调用方绝不能假定状态未改变，只能落盘为“处理中”待后续对账。
        """
        url = _CRONJOB_API.format(namespace=namespace, name=name)
        try:
            resp = self._http.patch(
                url,
                json={"spec": {"suspend": suspend}},
                headers={"Content-Type": "application/merge-patch+json"},
            )
        except httpx.TimeoutException as exc:
            raise K8sRetryableError(f"PATCH 响应超时（状态可能已生效）：{exc!r}") from exc
        except httpx.HTTPError as exc:
            raise K8sRetryableError(f"PATCH 请求失败：{exc!r}") from exc
        if resp.status_code == 404:
            raise K8sPermanentError("CronJob 不存在（404）", 404)
        if resp.status_code >= 500 or resp.status_code == 409:
            raise K8sRetryableError(f"PATCH 返回 {resp.status_code}", resp.status_code)
        if resp.status_code >= 400:
            raise K8sPermanentError(
                f"PATCH 返回 {resp.status_code}: {resp.text[:200]}",
                resp.status_code,
            )
        try:
            body = resp.json()
        except ValueError as exc:
            raise K8sRetryableError(f"PATCH 返回非法 JSON：{exc!r}") from exc
        spec = body.get("spec") if isinstance(body, dict) else None
        return bool(spec.get("suspend", False)) if isinstance(spec, dict) else False

    # ------------------------------------------------------------------ #
    # ConfigMap
    # ------------------------------------------------------------------ #
    def get_configmap(self, namespace: str, name: str) -> dict[str, str] | None:
        """读取 ConfigMap 的 ``data``；ConfigMap 不存在返回 None。

        只返回 ``data`` 中的键值，供环境变量合并使用；``binaryData`` 不在
        本服务的处理范围内，会被忽略。
        """
        url = _CONFIGMAP_API.format(namespace=namespace, name=name)
        body = self._get_object(url, f"ConfigMap {namespace}/{name}")
        if body is None:
            return None
        data = body.get("data") or {}
        if not isinstance(data, dict):
            raise K8sRetryableError(
                f"ConfigMap {namespace}/{name} 的 data 不是对象"
            )
        return {str(k): v for k, v in data.items()}

    def close(self) -> None:
        self._http.close()
