#   docker build -t watchstander/pricing-api:dev apps/pricing-api
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN groupadd --system app && useradd --system --gid app --home /app app
WORKDIR /app

COPY pyproject.toml ./
COPY pricing_api ./pricing_api
RUN pip install . && opentelemetry-bootstrap -a install

USER app
ENV PORT=8000 \
    OTEL_METRICS_EXPORTER=none \
    OTEL_TRACES_EXPORTER=otlp \
    OTEL_LOGS_EXPORTER=otlp \
    OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf \
    OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED=true
EXPOSE 8000
ENTRYPOINT ["opentelemetry-instrument", "python", "-m", "pricing_api"]
