"""FastAPI 入口：检修暂停接口。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query

from .config import get_settings
from .configmap_impact import ConfigMapImpactAnalyzer, CronJobNotFound
from .db import Database
from .k8s_client import K8sClient
from .schemas import (
    ConfigMapKeyImpactRequest,
    ConfigMapKeyImpactResponse,
    CronJobView,
    EndOrderRequest,
    OrderResponse,
    StartOrderRequest,
)
from .service import MaintenanceService, OrderConflict, OrderNotFound

settings = get_settings()
db = Database(settings.db_path)
k8s = K8sClient(
    base_url=settings.k8s_base_url,
    timeout=settings.k8s_timeout,
    token=settings.k8s_token,
    ca_file=settings.k8s_ca_file,
)
service = MaintenanceService(db, k8s)
impact_analyzer = ConfigMapImpactAnalyzer(k8s)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    k8s.close()
    db.close()


app = FastAPI(
    title="数据库检修 CronJob 暂停服务",
    version="1.0.0",
    description=(
        "值班员按检修单号提交同一命名空间的 CronJob 清单进行暂停，"
        "检修结束按原单号恢复。支持超时/重启后按原单号续作。"
    ),
    lifespan=lifespan,
)


@app.post("/orders/start", response_model=OrderResponse, tags=["工单"])
def start_order(req: StartOrderRequest) -> OrderResponse:
    """受理检修单并逐项暂停 CronJob；重复提交同一单号即续作/重试。"""
    try:
        return service.start_order(req.order_id, req.namespace, req.cron_jobs)
    except OrderConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/orders/end", response_model=OrderResponse, tags=["工单"])
def end_order(req: EndOrderRequest) -> OrderResponse:
    """按原单号结束检修单；最后一张单结束后恢复受理前的暂停状态。"""
    try:
        return service.end_order(req.order_id)
    except OrderNotFound as exc:
        raise HTTPException(status_code=404, detail=f"单号不存在：{exc}") from exc


@app.get("/orders/{order_id}", response_model=OrderResponse, tags=["工单"])
def get_order(order_id: str) -> OrderResponse:
    try:
        return service.get_order(order_id)
    except OrderNotFound as exc:
        raise HTTPException(status_code=404, detail=f"单号不存在：{exc}") from exc


@app.get("/orders", response_model=list[OrderResponse], tags=["工单"])
def list_orders() -> list[OrderResponse]:
    return service.list_orders()


@app.get("/cronjobs", response_model=list[CronJobView], tags=["CronJob 状态"])
def list_cronjobs() -> list[CronJobView]:
    """查看各 CronJob 的引用计数、基线与当前暂停状态。"""
    return [CronJobView(**row) for row in service.list_cronjobs()]


@app.post(
    "/configmap-impact",
    response_model=ConfigMapKeyImpactResponse,
    tags=["ConfigMap 只读分析"],
    summary="评估删除 ConfigMap data 键对 CronJob 启动的影响",
)
def configmap_impact(req: ConfigMapKeyImpactRequest) -> ConfigMapKeyImpactResponse:
    """只读接口：不修改任何集群对象。

    按容器比较删除指定 ConfigMap 的某个 data 键前后（该键存在时）的环境变量，
    报告新增的启动阻塞与变量直接来源变化；结果只含变量名、来源与键名，不含配置值。
    """
    return _run_impact(req.namespace, req.configmap, req.key, req.cron_jobs)


@app.get(
    "/configmap-impact",
    response_model=ConfigMapKeyImpactResponse,
    tags=["ConfigMap 只读分析"],
    summary="同上（查询参数形式，便于值班员用浏览器/curl 直接调用）",
)
def configmap_impact_get(
    namespace: str,
    configmap: str,
    key: str,
    cron_jobs: list[str] = Query(..., min_length=1),
) -> ConfigMapKeyImpactResponse:
    return _run_impact(namespace, configmap, key, cron_jobs)


def _run_impact(
    namespace: str, configmap: str, key: str, cron_jobs: list[str]
) -> ConfigMapKeyImpactResponse:
    try:
        result = impact_analyzer.analyze(namespace, configmap, key, cron_jobs)
    except CronJobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ConfigMapKeyImpactResponse(**result.to_dict())


@app.get("/healthz", tags=["运维"])
def healthz() -> dict[str, str]:
    return {"status": "ok"}
