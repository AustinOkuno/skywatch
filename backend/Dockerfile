FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY pyproject.toml ./
COPY skywatch ./skywatch
RUN pip install --no-cache-dir ".[ml]"

COPY tests/fixtures ./tests/fixtures
COPY examples ./examples

EXPOSE 8000
CMD ["uvicorn", "skywatch.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
