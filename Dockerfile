# Multi-channel Meta Muse Gateway (Telegram On-Demand + WeChat iLink Bridge)
# Secrets and runtime state MUST be mounted as external volumes (/config, /data);
# never bake bot tokens, WeChat credentials, or cookies into the image.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/gadget-gateway:/app

WORKDIR /app

# Deterministic non-root UID/GID (10001:10001) so host 0600 config volumes match cleanly
RUN groupadd --gid 10001 musebridge \
 && useradd --uid 10001 --gid 10001 --home-dir /data --no-create-home --shell /usr/sbin/nologin musebridge \
 && mkdir -p /data /config \
 && chown -R 10001:10001 /data

COPY wechat-bridge/requirements.txt /app/wechat-bridge/requirements.txt
RUN pip install --no-cache-dir -r /app/wechat-bridge/requirements.txt

COPY gadget-gateway/ /app/gadget-gateway/
COPY wechat-bridge/ /app/wechat-bridge/
COPY custom-connectors/ /app/custom-connectors/

USER 10001:10001

VOLUME ["/data", "/config"]

# Default entrypoint runs the Telegram on-demand gateway.
# Override command in docker-compose.yml to run wechat-bridge/service.py or login.py.
CMD ["python3", "/app/gadget-gateway/tg_muse_ondemand_gateway.py", "--config", "/config/tg-gateway.json"]
