# investbot: paper-trading bot (Kraken public API only, no keys).
# Build:  docker compose build
# Run:    docker compose up -d

FROM python:3.13-slim AS build
WORKDIR /src
COPY pyproject.toml README.md constraints.txt ./
COPY src ./src
# constraints.txt pins the exact dependency versions the test suite ran with.
RUN pip wheel --no-cache-dir --constraint constraints.txt --wheel-dir /wheels .

FROM python:3.13-slim
ARG UID=1000
ARG GID=1000
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=UTC \
    INVESTBOT_CONFIG=/app/config/config.yaml

COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels \
 && groupadd --gid "${GID}" bot \
 && useradd --uid "${UID}" --gid "${GID}" --create-home --shell /usr/sbin/nologin bot \
 && mkdir -p /app/data /app/config \
 && chown -R bot:bot /app

WORKDIR /app
USER bot

# data/ (market data, ledger, risk state, logs, reports) must persist: mount a volume.
VOLUME ["/app/data"]

HEALTHCHECK --interval=60s --timeout=15s --start-period=180s --retries=3 \
  CMD ["investbot", "healthcheck"]

ENTRYPOINT ["investbot"]
CMD ["paper"]
