FROM python:3.12-slim-bookworm

# 国内镜像源：pip 走清华（npm 在前端那只有自己的一行）
ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
    TZ=Asia/Shanghai \
    API_HOST=0.0.0.0 \
    API_PORT=8000

WORKDIR /app

# iputils-ping / net-tools：scan.py 直接 shell 出 ping 与 arp
# ca-certificates：httpx 连 PVE
# tzdata：slim 不带 /usr/share/zoneinfo，缺它 TZ 是空设、日志时间戳会按 UTC 走
RUN sed -i 's|http://deb.debian.org|https://mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        iputils-ping net-tools ca-certificates tzdata \
    && ln -snf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
    && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt ./
# supervisor 只管进程，不进 requirements（那是应用依赖）
RUN pip install --no-cache-dir -r requirements.txt supervisor

# app/ 与 sql/ 的相对位置不能动：db.py 读 ../sql/01_schema.sql，logger.py 写 ../logs
COPY backend/app ./app
COPY backend/sql ./sql
COPY mail_templates ./mail_templates
COPY brand/AssetRealm_ZB_transparent.png ./brand/AssetRealm_ZB_transparent.png
COPY backend/supervisord.conf ./supervisord.conf
COPY backend/docker-entrypoint.sh ./docker-entrypoint.sh

# 从 Windows 打包过来时这两个文件可能是 CRLF，shebang 带 ^M 会在容器里直接 exec 失败
RUN useradd -m -u 10001 appuser \
    && sed -i 's/\r$//' /app/docker-entrypoint.sh /app/supervisord.conf \
    && mkdir -p /app/logs /data \
    && chmod +x /app/docker-entrypoint.sh \
    && chown -R appuser:appuser /app /data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"

ENTRYPOINT ["/app/docker-entrypoint.sh"]
