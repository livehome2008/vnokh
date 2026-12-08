# VNOKH API 镜像
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# 依赖层（利用构建缓存）
COPY pyproject.toml ./
RUN pip install --no-cache-dir -e .[dev]

# 代码层
COPY src ./src
COPY tests ./tests
COPY config ./config

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/healthz').status==200 else 1)"

CMD ["uvicorn", "vnokh.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
