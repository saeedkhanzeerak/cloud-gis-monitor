# API and worker. The same image runs both: `gismon api` or `gismon worker`.
FROM python:3.13-slim AS build
WORKDIR /src
RUN python -m venv /app
COPY requirements.lock ./
RUN /app/bin/pip install --no-cache-dir --require-hashes -r requirements.lock
COPY pyproject.toml README.md ./
COPY src src
RUN /app/bin/pip install --no-cache-dir --no-deps .

FROM python:3.13-slim
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin gismon
COPY --from=build /app /app
COPY config /config
COPY edge/heartbeat.py /edge/heartbeat.py
ENV PATH=/app/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    GISMON_CONFIG_FILE=/config/monitor.yml
# A number, so that Kubernetes can verify "runAsNonRoot" without looking up the name.
USER 10001
EXPOSE 8000
ENTRYPOINT ["gismon"]
CMD ["api", "--host", "0.0.0.0"]
