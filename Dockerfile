# 德新科技 收益分配系统 · 生产镜像
# 基础镜像与同机 jxyplus 一致（python:3.12-slim），复用本地已有的基础层。
FROM python:3.12-slim

WORKDIR /app

# TZ 必须显式设置：镜像默认 UTC，而 settings.py 的 TIME_ZONE 只管显示，
# 不设会让 datetime.now() 落库时间早 8 小时、代登录会话一建立即被判过期。
# （同机 jxyplus 的 Dockerfile.backend 出于同一原因设了 TZ=Asia/Shanghai）
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=https://mirrors.cloud.tencent.com/pypi/simple \
    PIP_DEFAULT_TIMEOUT=120 \
    TZ=Asia/Shanghai

# 依赖先装，利用构建缓存：requirements.txt 不变时这一层可复用
COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

# 源码（.dockerignore 已排除 .venv/.env/db.sqlite3/logs/staticfiles 等）
COPY . .

# 静态文件由 whitenoise 提供，收集到 STATIC_ROOT
RUN python manage.py collectstatic --noinput -v0

# 以非 root 用户运行
RUN useradd --system --create-home --shell /usr/sbin/nologin hrs \
    && mkdir -p /app/data /app/logs \
    && chown -R hrs:hrs /app
USER hrs

EXPOSE 8000

# waitress 8 线程；数据库走 /app/data 挂载卷（见 docker-compose.yml）
CMD ["waitress-serve", "--listen=0.0.0.0:8000", "--threads=8", "config.wsgi:application"]
