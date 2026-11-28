#!/usr/bin/env bash
# 不使用 Docker 的本地启动方式（需要本机 Python 3.11 并已安装 requirements.txt）。
set -euo pipefail
cd "$(dirname "$0")"

export FAKE_K8S_SEED='{
  "cronjobs": [
    {"namespace": "db-maint", "name": "backup-job", "suspend": false,
     "template": {"spec": {"containers": [{
       "name": "backup",
       "envFrom": [{"configMapRef": {"name": "db-config"}}],
       "env": [{"name": "BACKUP_MODE", "value": "incremental"}]
     }]}}},
    {"namespace": "db-maint", "name": "cleanup-job", "suspend": false,
     "template": {"spec": {"containers": [{
       "name": "cleanup",
       "envFrom": [{"prefix": "APP_", "configMapRef": {"name": "db-config"}}],
       "env": [{"name": "DB_ADMIN_PASSWORD",
                "valueFrom": {"configMapKeyRef": {"name": "db-config", "key": "DB_PASSWORD"}}}]
     }]}}},
    {"namespace": "db-maint", "name": "report-job", "suspend": true,
     "template": {"spec": {"containers": [{
       "name": "report",
       "envFrom": [{"configMapRef": {"name": "db-config"}}],
       "env": [{"name": "REPORT_LEVEL",
                "valueFrom": {"configMapKeyRef": {"name": "db-config", "key": "REPORT_LEVEL", "optional": true}}}]
     }]}}}
  ],
  "configmaps": [
    {"namespace": "db-maint", "name": "db-config",
     "data": {"DB_HOST": "db.internal", "DB_PORT": "5432",
              "DB_PASSWORD": "s3cr3t", "REPORT_LEVEL": "info"}}
  ]
}'

python3 -m uvicorn fake_k8s.app:app --host 127.0.0.1 --port 8001 &
FAKE_PID=$!

K8S_BASE_URL=http://127.0.0.1:8001 \
K8S_TIMEOUT=2.0 \
DB_PATH=./data/maintenance.db \
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000 &
API_PID=$!

trap 'kill $FAKE_PID $API_PID 2>/dev/null || true' EXIT
wait
