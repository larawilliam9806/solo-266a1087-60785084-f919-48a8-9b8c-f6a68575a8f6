"""请求/响应数据模型。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

# ---- 任务项状态机 -------------------------------------------------------
# 开始（暂停）流程：
#   PENDING_START -> SUSPENDING -> SUSPENDED(终态)
#                     \-> START_FAILED(可重试)
# 结束（恢复）流程：
#   SUSPENDED -> RESUMING -> RELEASED(终态)
#                \-> END_FAILED(可重试)
# CronJob 在集群中消失时进入不可重试终态。
ItemState = Literal[
    "PENDING_START",
    "SUSPENDING",
    "SUSPENDED",
    "START_FAILED",
    "RESUMING",
    "RELEASED",
    "END_FAILED",
    "NOT_FOUND",
]

# 工单阶段：开始中 -> 暂停中 -> 结束中 -> 已完成
OrderPhase = Literal["STARTING", "ACTIVE", "ENDING", "COMPLETED"]


class StartOrderRequest(BaseModel):
    order_id: str = Field(..., min_length=1, description="检修单号，全局唯一")
    namespace: str = Field(..., min_length=1)
    cron_jobs: list[str] = Field(..., min_length=1, description="同一命名空间下的 CronJob 名称清单")


class EndOrderRequest(BaseModel):
    order_id: str = Field(..., min_length=1)


class ItemResult(BaseModel):
    cron_job: str
    state: ItemState
    retryable: bool
    message: str
    suspend: bool | None = Field(None, description="当前已知的集群 suspend 值（未知时为 null）")


class OrderResponse(BaseModel):
    order_id: str
    namespace: str
    phase: OrderPhase
    retryable_jobs: list[str] = Field(
        default_factory=list, description="本次处理后仍待重试的任务清单"
    )
    items: list[ItemResult]


class CronJobView(BaseModel):
    namespace: str
    name: str
    suspend: bool | None
    ref_count: int
    baseline_suspend: bool


# ---- 删键影响分析（只读） ------------------------------------------------
class ConfigMapKeyImpactRequest(BaseModel):
    """请求：命名空间 + ConfigMap 名 + 待删 data 键 + CronJob 清单。"""

    model_config = ConfigDict(populate_by_name=True)

    namespace: str = Field(..., min_length=1)
    configmap: str = Field(
        ...,
        min_length=1,
        validation_alias=AliasChoices("configmap", "config_map", "configMap", "name"),
        description="待删键所在的 ConfigMap 名称",
    )
    key: str = Field(
        ...,
        min_length=1,
        validation_alias=AliasChoices("key", "data_key", "deleted_key"),
        description="计划删除的 data 键",
    )
    cron_jobs: list[str] = Field(
        ...,
        min_length=1,
        validation_alias=AliasChoices("cron_jobs", "cronjobs", "cron_job_names"),
        description="需要检查的 CronJob 清单（同一命名空间）",
    )


class EnvSourceView(BaseModel):
    """变量的直接来源；不包含任何配置值。"""

    kind: Literal["literal", "envFrom", "configMapKeyRef"]
    config_map: str | None = None
    key: str | None = None
    prefix: str | None = None


class SourceChangeView(BaseModel):
    variable: str
    before: EnvSourceView | None = Field(
        None, description="删键前的最终来源；null 表示没有来源/启动被阻塞"
    )
    after: EnvSourceView | None = Field(
        None, description="删键后的最终来源；null 表示没有来源/启动被阻塞"
    )
    blocked: bool = Field(
        False, description="是否因必需键引用缺键导致该变量无最终来源"
    )


class BlockerView(BaseModel):
    kind: Literal["configMapKeyRef"]
    variable: str
    config_map: str
    key: str | None
    optional: bool = False


class ContainerImpactView(BaseModel):
    container: str
    container_type: Literal["containers", "initContainers"]
    affected: bool
    new_blockers: list[BlockerView]
    source_changes: list[SourceChangeView]
    unknown: list[dict[str, Any]] = Field(default_factory=list)


class CronJobImpactView(BaseModel):
    cron_job: str
    affected: bool
    containers: list[ContainerImpactView]
    unknown: list[dict[str, Any]] = Field(default_factory=list)


class ConfigMapReadView(BaseModel):
    name: str
    status: Literal["ok", "not_found", "error"]
    error: str | None = None


class ConfigMapKeyImpactResponse(BaseModel):
    namespace: str
    configmap: str
    deleted_key: str
    key_present_before: bool | None = Field(
        None, description="删键前该键是否存在；ConfigMap 读取失败时为 null"
    )
    has_impact: bool
    partial: bool = Field(
        False, description="存在读取失败/无法判断项；已确定的结论仍然有效"
    )
    blocked_containers: list[dict[str, Any]]
    cronjobs: list[CronJobImpactView]
    unknown: list[dict[str, Any]]
    configmap_reads: list[ConfigMapReadView]
