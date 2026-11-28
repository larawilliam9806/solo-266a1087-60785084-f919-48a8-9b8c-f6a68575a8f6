"""替身 FastAPI 应用：实现 batch/v1 CronJob 与 v1 ConfigMap 的 GET/PATCH 及管理接口。"""
from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from .store import FakeK8sStore, FaultRule, parse_header_fault

store = FakeK8sStore()


def _seed_cronjobs(items: list[dict[str, Any]]) -> None:
    for item in items:
        store.seed(
            item["namespace"],
            item["name"],
            bool(item.get("suspend", False)),
            item.get("schedule", "*/5 * * * *"),
            item.get("template") or item.get("pod_template"),
        )


@asynccontextmanager
async def lifespan(_: FastAPI):
    # 支持通过环境变量播种初始对象，例如：
    # FAKE_K8S_SEED='{"cronjobs":[...],"configmaps":[...]}'
    # 也兼容旧的纯 CronJob 列表写法。
    raw = os.getenv("FAKE_K8S_SEED")
    if raw:
        payload = json.loads(raw)
        if isinstance(payload, list):
            _seed_cronjobs(payload)
        else:
            _seed_cronjobs(payload.get("cronjobs", []))
            for item in payload.get("configmaps", []):
                store.seed_configmap(
                    item["namespace"], item["name"], item.get("data", {})
                )
    yield


app = FastAPI(title="fake-k8s", version="1.0.0", lifespan=lifespan)


async def _apply_fault(rule: FaultRule) -> Response | None:
    """执行故障动作。调用前业务状态必须已经生效。"""
    store.inflight += 1
    try:
        # 规则在动作前消费：即使客户端超时断连，重试也不会被同一规则反复命中
        store.consume(rule)
        if rule.action == "error":
            return JSONResponse(status_code=500, content={"message": "fake-k8s injected 500"})
        if rule.action == "drop":
            # 模拟 TCP 连接被对端重置，客户端表现为连接错误
            await asyncio.sleep(min(rule.delay, 0.2))
            raise ConnectionResetError("fake-k8s injected connection reset")
        # delay：挂起超过客户端超时时间，客户端收到 ReadTimeout，
        # 但此时 PATCH 已在内存生效
        try:
            await asyncio.sleep(rule.delay)
        except asyncio.CancelledError:
            # 客户端断开（超时）正是预期场景，吞掉取消异常
            return None
        return None
    finally:
        store.inflight -= 1


@app.api_route(
    "/apis/batch/v1/namespaces/{namespace}/cronjobs/{name}",
    methods=["GET", "PATCH", "PUT"],
)
async def cronjob_object(namespace: str, name: str, request: Request) -> Response:
    # 第一步（持锁）：完成对象读取与状态变更，保证“先生效”
    with store.lock:
        obj = store.get(namespace, name)
        if obj is None:
            store.log(request.method, request.url.path, applied=False, fault=None)
            return JSONResponse(
                status_code=404,
                content={
                    "kind": "Status",
                    "status": "Failure",
                    "reason": "NotFound",
                    "message": f'cronjobs.batch "{name}" not found',
                    "code": 404,
                },
            )

        rule = parse_header_fault(request.headers.get("x-fake-k8s-fault"))
        if rule is None:
            rule = store.match_fault(request.method, namespace, name)

        if request.method in ("PATCH", "PUT"):
            body = await request.json()
            spec = body.get("spec") or {}
            if "suspend" in spec:
                obj.suspend = bool(spec["suspend"])
            if "schedule" in spec:
                obj.schedule = str(spec["schedule"])
            obj.resource_version += 1
            store.log(request.method, request.url.path, applied=True,
                      fault=rule.action if rule else None, body=body)
        else:
            store.log(request.method, request.url.path, applied=True,
                      fault=rule.action if rule else None)
        snapshot = obj.to_k8s()

    # 第二步（锁外）：故障挂起/断连。残留的 delay 协程不会阻塞后续请求
    if rule is not None:
        fault_resp = await _apply_fault(rule)
        if fault_resp is not None:
            return fault_resp
    return JSONResponse(snapshot)


@app.get("/api/v1/namespaces/{namespace}/configmaps/{name}")
async def configmap_object(namespace: str, name: str, request: Request) -> Response:
    """读取 ConfigMap；支持 delay/error/drop 故障注入以模拟配置读取失败。"""
    with store.lock:
        key = (namespace, name)
        store.configmap_gets[key] = store.configmap_gets.get(key, 0) + 1
        obj = store.get_configmap(namespace, name)

        rule = parse_header_fault(request.headers.get("x-fake-k8s-fault"))
        if rule is None:
            rule = store.match_fault(request.method, namespace, name)

        if obj is None:
            store.log(request.method, request.url.path, applied=False,
                      fault=rule.action if rule else None)
            return JSONResponse(
                status_code=404,
                content={
                    "kind": "Status",
                    "status": "Failure",
                    "reason": "NotFound",
                    "message": f'configmaps "{name}" not found',
                    "code": 404,
                },
            )
        store.log(request.method, request.url.path, applied=True,
                  fault=rule.action if rule else None)
        snapshot = obj.to_k8s()

    if rule is not None:
        fault_resp = await _apply_fault(rule)
        if fault_resp is not None:
            return fault_resp
    return JSONResponse(snapshot)


# ---------------------------------------------------------------------- #
# 管理接口：种子数据、故障注入、审计日志、状态查看
# ---------------------------------------------------------------------- #
@app.post("/__admin__/seed")
async def seed(request: Request) -> dict[str, str]:
    body = await request.json()
    _seed_cronjobs(body.get("cronjobs", []))
    for item in body.get("configmaps", []):
        store.seed_configmap(item["namespace"], item["name"], item.get("data", {}))
    return {"status": "seeded"}


@app.post("/__admin__/faults")
async def add_fault(rule: FaultRule) -> dict[str, Any]:
    if not rule.id:
        rule.id = f"fault-{len(store.faults) + 1}"
    store.faults.append(rule)
    return {"status": "added", "rule": rule.model_dump()}


@app.delete("/__admin__/faults")
async def clear_faults() -> dict[str, str]:
    store.faults.clear()
    return {"status": "cleared"}


@app.get("/__admin__/faults")
async def list_faults() -> list[dict[str, Any]]:
    return [r.model_dump() for r in store.faults]


@app.get("/__admin__/requests")
async def list_requests() -> list[dict[str, Any]]:
    return [a.model_dump() for a in store.audit]


@app.get("/__admin__/objects")
async def list_objects() -> list[dict[str, Any]]:
    return [obj.to_k8s() for obj in store.objects.values()]


@app.get("/__admin__/configmaps")
async def list_configmaps() -> list[dict[str, Any]]:
    return [obj.to_k8s() for obj in store.configmaps.values()]


@app.get("/__admin__/configmaps/{namespace}/{name}/gets")
async def configmap_get_count(namespace: str, name: str) -> dict[str, Any]:
    """某 ConfigMap 自上次 reset 起被 GET 的次数（验证每轮最多读一次）。"""
    return {
        "namespace": namespace,
        "name": name,
        "gets": store.configmap_gets.get((namespace, name), 0),
    }


@app.get("/__admin__/state/{namespace}/{name}")
async def get_state(namespace: str, name: str) -> dict[str, Any]:
    obj = store.get(namespace, name)
    if obj is None:
        return JSONResponse(status_code=404, content={"message": "not found"})
    return obj.to_k8s()


@app.get("/__admin__/configmap-state/{namespace}/{name}")
async def get_configmap_state(namespace: str, name: str) -> dict[str, Any]:
    obj = store.get_configmap(namespace, name)
    if obj is None:
        return JSONResponse(status_code=404, content={"message": "not found"})
    return obj.to_k8s()


@app.post("/__admin__/reset")
async def reset() -> dict[str, str]:
    store.reset()
    return {"status": "reset"}


@app.post("/__admin__/drain")
async def drain() -> dict[str, Any]:
    """等待所有故障挂起协程结束（最多 10 秒），用于测试间清理。"""
    for _ in range(200):
        if store.inflight == 0:
            return {"status": "drained"}
        await asyncio.sleep(0.05)
    return {"status": "timeout", "inflight": store.inflight}


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}
