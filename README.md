# 数据库检修 CronJob 暂停服务

数据库检修前，值班员用本服务按**检修单号**暂停同一命名空间下会访问该库的
Kubernetes CronJob；检修完成后凭**原单号**恢复。服务保证：

- 同一任务被多张未结束检修单引用时持续暂停，**最后一张单结束后才恢复**；
- 恢复目标是**第一张单受理前该任务的原始 `spec.suspend`（基线）**；
- 接口**逐项返回**处理结果，并明确列出 `retryable_jobs`（待重试任务）；
- 即使 Kubernetes 已更新暂停状态但响应超时，甚至服务进程重启，
  按原单号重新提交即可从断点续作，引用计数不会重复、基线不会丢失。

## 目录结构

```
app/                  FastAPI 检修暂停服务
  main.py             HTTP 路由（/orders/*、/cronjobs、/configmap-impact）
  service.py          工单状态机 + 引用计数 + 崩溃恢复（核心逻辑）
  k8s_client.py       Kubernetes CronJob / ConfigMap 客户端（错误归一化）
  configmap_impact.py 删键影响分析（只读；每份 ConfigMap 每轮只读一次）
  env_resolve.py      Kubernetes 容器环境变量合并规则（纯计算）
  db.py               SQLite 持久化（WAL）
  schemas.py          请求/响应模型与状态枚举
fake_k8s/             本地 Kubernetes API 替身（可复现“已生效但超时”）
  app.py              CronJob GET/PATCH、ConfigMap GET + 故障注入管理接口
  store.py            内存对象存储、故障规则、审计日志
tests/                46 个用例（生命周期 / 超时恢复 / 环境变量合并 / 删键分析）
scripts/
  run_local.sh        不用 Docker 的本地双进程启动
  e2e_check.py        三阶段端到端校验脚本（含两次重启）
demo.sh               docker compose 一键演示
docker-compose.yml    maintenance-api + fake-k8s 两个服务
Dockerfile
```

## 快速开始（docker compose）

```bash
docker compose up --build
# 检修服务:  http://localhost:8000  （Swagger 文档 /docs）
# K8s 替身:  http://localhost:8001
```

替身在启动时播种了三个 CronJob 与一份 ConfigMap（见 `docker-compose.yml`
的 `FAKE_K8S_SEED`）：

| 命名空间 | CronJob | 受理前 suspend | 环境变量 |
| --- | --- | --- | --- |
| db-maint | backup-job | false（运行） | `envFrom db-config` + 常量 `BACKUP_MODE` |
| db-maint | cleanup-job | false（运行） | `envFrom db-config`（前缀 `APP_`）+ 必需 `DB_PASSWORD` 引用 |
| db-maint | report-job | **true（本就暂停）** | `envFrom db-config` + 可选 `REPORT_LEVEL` 引用 |

`db-config` 的 data：`DB_HOST`、`DB_PORT`、`DB_PASSWORD`、`REPORT_LEVEL`。

另开终端运行完整演示（正常流程 + 超时续作 + 重叠工单 + 基线恢复 + 删键分析）：

```bash
./demo.sh
```

## 接口

### 1. 受理检修单（暂停）

```bash
curl -sS -X POST http://localhost:8000/orders/start \
  -H 'Content-Type: application/json' \
  -d '{
    "order_id": "WO-20261128-01",
    "namespace": "db-maint",
    "cron_jobs": ["backup-job", "cleanup-job"]
  }'
```

响应逐项给出每个任务的 `state`、`retryable`、`message`、当前 `suspend`，
并汇总 `retryable_jobs`。同一单号重复提交即为**续作/重试**（清单不一致会返回 409）。

### 2. 结束检修单（恢复）

```bash
curl -sS -X POST http://localhost:8000/orders/end \
  -H 'Content-Type: application/json' -d '{"order_id": "WO-20261128-01"}'
```

### 3. 查询

- `GET /orders/{order_id}`：工单与逐项状态
- `GET /orders`：全部工单
- `GET /cronjobs`：每个任务的基线、当前暂停态、引用计数

### 4. 评估删除 ConfigMap data 键的影响（只读）

删 `ConfigMap` 旧键前，值班员常需要知道“哪些定时任务得先改配置”。该接口
按容器比较删键前后的环境变量，报告**新增的启动阻塞**与**变量直接来源变化**。
它只读、不修改任何对象，也不会触碰工单数据库。

```bash
curl -sS -X POST http://localhost:8000/configmap-impact \
  -H 'Content-Type: application/json' -d '{
    "namespace": "db-maint",
    "configmap": "db-config",
    "key": "DB_PASSWORD",
    "cron_jobs": ["backup-job", "cleanup-job", "report-job"]
  }'
```

也支持等价的 GET 形式，方便浏览器/curl 快速调用：

```
GET /configmap-impact?namespace=db-maint&configmap=db-config&key=DB_PASSWORD\
&cron_jobs=backup-job&cron_jobs=cleanup-job
```

响应要点（**不包含任何配置值**，只含变量名、来源和键名）：

```jsonc
{
  "namespace": "db-maint",
  "configmap": "db-config",
  "deleted_key": "DB_PASSWORD",
  "key_present_before": true,       // 该键删前是否存在
  "has_impact": true,
  "partial": false,                 // true=存在读取失败/无法判断项
  "blocked_containers": [           // 删键后新增的启动阻塞（扁平汇总）
    {
      "cron_job": "cleanup-job", "container": "cleanup",
      "container_type": "containers", "variable": "DB_ADMIN_PASSWORD",
      "kind": "configMapKeyRef", "config_map": "db-config", "key": "DB_PASSWORD"
    }
  ],
  "cronjobs": [                     // 按 CronJob -> 容器逐层给出
    {
      "cron_job": "cleanup-job", "affected": true, "unknown": [],
      "containers": [{
        "container": "cleanup", "container_type": "containers", "affected": true,
        "new_blockers": [ /* 同上 */ ],
        "source_changes": [
          {"variable": "APP_DB_PASSWORD",
           "before": {"kind": "envFrom", "config_map": "db-config", "key": "DB_PASSWORD", "prefix": "APP_"},
           "after": null},
          {"variable": "DB_ADMIN_PASSWORD",
           "before": {"kind": "configMapKeyRef", "config_map": "db-config", "key": "DB_PASSWORD"},
           "after": null, "blocked": true}
        ],
        "unknown": []
      }]
    }
  ],
  "unknown": [ /* 无法判断的条目及原因 */ ],
  "configmap_reads": [{"name": "db-config", "status": "ok"}]
}
```

#### 分析口径

- **范围**：`CronJob.spec.jobTemplate.spec.template.spec` 下的
  `containers` 与 `initContainers`，逐容器比较；
- **只处理三种来源**：常量 `env[].value`、`envFrom.configMapRef`（含 `prefix`）、
  `env[].valueFrom.configMapKeyRef`。`secretKeyRef`/`fieldRef` 等不在范围内；
- **优先级**：显式 `env` 恒高于 `envFrom`；`envFrom` 后声明的覆盖先声明的；
  显式 `env` 同名时后声明的覆盖先声明的；
- **缺键**：必需 `configMapKeyRef`（`optional: false`，默认）缺键 → 容器无法启动；
  可选引用缺键 → 该引用不注入变量，继续按更低优先级来源判断；`envFrom`
  引用整份 ConfigMap，缺某键只是不注入该键；
- **未知**：ConfigMap 读取超时/上游报错时，已确定的结论照常返回；受该读取
  失败影响、无法判断的容器/变量标为 `unknown`，并将 `partial` 置为 `true`。

#### 读取策略

- 同一轮分析中**每份 ConfigMap 最多读取一次**；删键后的视图是在内存中把
  目标键去掉（`ConfigMapData.without_key`），不发起第二次读取；
- 受影响的变量名由模板结构直接推出（目标 ConfigMap 的 `envFrom` 前缀 + 键，
  以及指向该键的显式引用），不会因为读取失败而漏报变量名。

#### 模拟配置读取失败

本地替身可按方法/对象注入 ConfigMap 读取故障（`delay`/`error`/`drop`）：

```bash
# 下一次读取 db-config 时挂起 5 秒（客户端 2 秒超时）→ 分析返回 partial=true
curl -sS -X POST http://localhost:8001/__admin__/faults \
  -H 'Content-Type: application/json' \
  -d '{"method":"GET","namespace":"db-maint","name":"db-config",
       "action":"delay","delay":5,"times":1}'

# 查看某 ConfigMap 自上次 reset 起被读取的次数（验证“每轮只读一次”）
curl -sS http://localhost:8001/__admin__/configmaps/db-maint/db-config/gets
```

#### 用环境变量给替身播种模板与 ConfigMap

`FAKE_K8S_SEED` 支持 `{"cronjobs":[...],"configmaps":[...]}` 结构（旧的纯
CronJob 列表写法仍然兼容），CronJob 项可带 `template`（即
`spec.jobTemplate.spec.template`）：

```json
{
  "cronjobs": [{
    "namespace": "db-maint", "name": "backup-job", "suspend": false,
    "template": {"spec": {"containers": [{
      "name": "backup",
      "envFrom": [{"configMapRef": {"name": "db-config"}}]
    }]}}
  }],
  "configmaps": [
    {"namespace": "db-maint", "name": "db-config", "data": {"DB_HOST": "db.internal"}}
  ]
}
```

也可运行时调用 `POST /__admin__/seed` 播种同样结构。

### 任务项状态机

```
开始: PENDING_START ──> SUSPENDING ──> SUSPENDED（终态）
                         └─ 超时/5xx ─> 保持 SUSPENDING（retryable=true，重试先 GET 对账）
                       GET 404/PATCH 404 ─> NOT_FOUND（不可重试终态）
结束: SUSPENDED ──> RESUMING ──> RELEASED（终态）
                     └─ 超时/5xx ─> 保持 RESUMING（retryable=true）
```

## “已生效但响应超时”是怎么被正确处理的

Kubernetes 的 PATCH 超时存在一种危险情况：**服务端对象已经更新，只是响应没回来**。
本服务的处理原则：

1. **先落盘再调用**：下发 PATCH 前，基线 `baseline_suspend` 和 `SUSPENDING`
   状态已写入 SQLite；PATCH 返回前绝不增加引用计数；
2. 超时后任务保持 `SUSPENDING/RESUMING` 并标记 `retryable=true`，
   不假定成功也不假定失败；
3. 重试（或重启后凭原单号续作）时**先 GET 对账**：发现目标状态已生效则补登记
   引用并结项，不会重复 PATCH、不会重复计数；
4. 结束流程同理，且引用计数与每个任务项的 `ref_counted` 标志都持久化，
   任何时刻崩溃都不会产生悬挂引用。

## Kubernetes API 替身（fake-k8s）

替身实现了 `GET/PATCH /apis/batch/v1/namespaces/{ns}/cronjobs/{name}`。
故障注入的关键顺序是**先把 PATCH 合并进对象（状态生效），再挂起/断连**，
从而真实复现“集群已更新但客户端超时”：

```bash
# backup-job 的下一次 PATCH：先生效，再挂起 10 秒（客户端 2 秒超时）
curl -sS -X POST http://localhost:8001/__admin__/faults \
  -H 'Content-Type: application/json' \
  -d '{"method":"PATCH","namespace":"db-maint","name":"backup-job",
       "action":"delay","delay":10,"times":1}'
```

- `action`：`delay`（挂读到超时）、`drop`（生效后重置连接）、`error`（返回 500）；
- `times`：命中次数，`-1` 为永久；规则在动作执行前消费，重试不会被反复命中；
- 也可在单次请求上加头 `X-Fake-K8s-Fault: {"action":"delay","delay":10}`；
- `GET /__admin__/requests`：审计日志，每条记录 `applied`（故障前是否已生效）；
- `GET /__admin__/objects`、`GET /__admin__/state/{ns}/{name}`：查看替身中的对象；
- `GET /__admin__/configmaps`、`GET /__admin__/configmap-state/{ns}/{name}`：
  查看 ConfigMap；`GET /__admin__/configmaps/{ns}/{name}/gets` 返回其被读取次数；
- `POST /__admin__/seed`（支持 `{"cronjobs":[...],"configmaps":[...]}`）、
  `POST /__admin__/reset`、`POST /__admin__/drain`。

## 重启恢复的验证方式

单元测试中用“新建 Database + 新 K8sClient 指向同一 SQLite 文件”模拟进程重启；
真实进程级验证：

```bash
pip install -r requirements.txt
./scripts/run_local.sh                      # 终端 A：启动两个服务
API=http://127.0.0.1:8000 FAKE=http://127.0.0.1:8001 \
  python3 scripts/e2e_check.py 1            # 终端 B：注入故障并受理（出现待重试）
# 杀掉 8000 端口的 uvicorn 后重新执行 run_local.sh 中的 API 启动命令
python3 scripts/e2e_check.py 2              # 重启后续作 + 结束侧再注入一次故障
# 再次重启 API
python3 scripts/e2e_check.py 3              # 原单号结束，校验基线恢复
```

## 运行测试

```bash
pip install -r requirements.txt
python3 -m pytest tests/ -q
```

46 个用例覆盖：完整生命周期、本就暂停任务的基线保持、多单引用计数、
404 不可重试、幂等续作、409 冲突、GET/PATCH 超时与 500、连接中断、
重启后续作、引用不重复计数、HTTP 层状态码与响应结构；环境变量合并语义
（优先级/前缀/可选与必需缺键/不支持的来源）；删键影响分析（来源消失、
新增启动阻塞、每份 ConfigMap 只读一次、读取超时降级为 unknown、只读性校验）。

## 接入真实集群

通过环境变量切换目标（无需改代码），推荐用 RBAC 限制 ServiceAccount 仅拥有
CronJob 与 ConfigMap 的只读/必要权限（本服务对 ConfigMap 只做 `get`）：

| 变量 | 说明 | 默认 |
| --- | --- | --- |
| `K8S_BASE_URL` | apiserver 地址，如 `https://kubernetes.default.svc` | `http://fake-k8s:8001` |
| `K8S_TOKEN` | ServiceAccount 令牌 | 空 |
| `K8S_CA_FILE` | 集群 CA 证书路径 | 空（TLS 验证） |
| `K8S_TIMEOUT` | 单次请求超时秒数（含 ConfigMap 读取） | `2.0` |
| `DB_PATH` | SQLite 文件路径（建议挂载持久卷） | `/data/maintenance.db` |

> 部署形态说明：服务按单副本设计，工单处理在进程内串行化并配合 SQLite 事务；
> 多副本部署需更换为带行锁/事务的外部数据库。
