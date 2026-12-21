FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Europe/Berlin
RUN apt-get update && apt-get install -y --no-install-recommends tzdata sqlite3 curl ca-certificates procps \
 && rm -rf /var/lib/apt/lists/*
RUN useradd -u 10001 -m -s /usr/sbin/nologin desk
WORKDIR /workspace/desk
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=desk:desk . .
RUN mkdir -p /workspace/desk/data /workspace/desk/logs && chown -R desk:desk /workspace/desk/data /workspace/desk/logs \
 && chmod +x /workspace/desk/docker-entrypoint.sh
USER desk
EXPOSE 8788
ENTRYPOINT ["/workspace/desk/docker-entrypoint.sh"]
