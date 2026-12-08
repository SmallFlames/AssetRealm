#!/bin/bash
# 容器入口：合成密钥 → 修/验库结构 → 交给 supervisord 拉起 API 与排程两只进程。
# 这里保持 root：supervisord 要用它自己的身份打开 /dev/stdout 建日志转发管道，
# 而容器 stdout 是 root 0600 的管道，降权后就打不开了（EACCES: making dispatchers）。
# 降权下放到 supervisord 的 program 段（user=appuser），业务进程仍然是非 root。
set -euo pipefail

SECRETS=/data/secrets.env

mkdir -p /data /app/logs
chown -R appuser:appuser /data /app/logs

python -m app.boot --secrets "$SECRETS"

set -a
# shellcheck disable=SC1090
. "$SECRETS"
set +a

# 库没准备好时这里会打中文原因并以非零码退出，容器状态在 docker compose ps 里一眼可见
python -m app.boot

chown -R appuser:appuser /data /app/logs

exec supervisord -c /app/supervisord.conf