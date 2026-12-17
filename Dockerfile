FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 radar \
    && useradd --uid 10001 --gid radar --create-home --shell /usr/sbin/nologin radar \
    && install -d -o radar -g radar /app/data

COPY requirements.txt requirements-native.txt requirements-search.txt ./
ARG WITH_SEARCH=0
RUN case "$WITH_SEARCH" in \
        0) deps=requirements.txt ;; \
        1) deps=requirements-search.txt ;; \
        *) echo 'WITH_SEARCH must be 0 or 1' >&2; exit 2 ;; \
    esac \
    && python -m pip install --no-cache-dir -r "$deps" \
    && python -m pip check

COPY main.py ./
COPY app/ ./app/
COPY eval/datasets/ ./eval/datasets/
COPY web/ ./web/
USER radar
EXPOSE 8765
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8765/api/health', timeout=3).close()"]
CMD ["python", "-m", "uvicorn", "main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8765", "--workers", "1"]
