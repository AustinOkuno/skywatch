FROM public.ecr.aws/docker/library/python:3.13-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY pyproject.toml ./
COPY skywatch ./skywatch
RUN pip install --no-cache-dir ".[ml]"

COPY tests/fixtures ./tests/fixtures
COPY examples ./examples

# Run unprivileged. The app only writes to RECORD_DIR (when set): /app/recordings
# is created owned by the app user for that.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin skywatch \
  && mkdir -p /app/recordings && chown skywatch /app/recordings
USER 10001

EXPOSE 8000
# Liveness only (/healthz); readiness with DB/writer/source checks is /readyz.
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"]
# /ws/live is server-push only: cap inbound frames at the protocol layer too.
CMD ["uvicorn", "skywatch.api.app:app", "--host", "0.0.0.0", "--port", "8000", \
     "--ws-max-size", "16384", "--no-server-header"]
