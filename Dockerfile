# investbot: paper-trading bot (Kraken public API only, no keys) and its dashboard.
# Two images from one file, both built by docker compose:
#   target "bot"        the paper-trading bot (default service)
#   target "dashboard"  the Streamlit dashboard (adds streamlit + altair)

FROM python:3.13-slim AS build
WORKDIR /src
COPY pyproject.toml README.md constraints.txt ./
COPY src ./src
# constraints.txt pins the exact dependency versions the test suite ran with.
RUN pip wheel --no-cache-dir --constraint constraints.txt --wheel-dir /wheels ".[dashboard]"

FROM python:3.13-slim AS bot
ARG UID=1000
ARG GID=1000
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=UTC \
    INVESTBOT_CONFIG=/app/config/config.yaml

COPY --from=build /wheels /wheels
RUN pip install --no-index --find-links /wheels investbot \
 && rm -rf /wheels \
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

FROM bot AS dashboard
USER root
COPY --from=build /wheels /wheels
RUN pip install --no-index --find-links /wheels "investbot[dashboard]" && rm -rf /wheels
USER bot
# Streamlit writes a few files under $HOME; the root filesystem is read-only in compose.
ENV HOME=/tmp
EXPOSE 8501
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=5).status == 200 else 1)"]
CMD ["dashboard", "--address", "0.0.0.0", "--port", "8501"]
