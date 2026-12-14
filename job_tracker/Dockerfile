FROM python:3.12-slim

ARG APP_VERSION=0.1.0
LABEL org.opencontainers.image.title="job-tracker-scheduler" \
      org.opencontainers.image.description="Serverless 6-hour AI/GenAI job tracking, deduplication, and Google Workspace sync pipeline" \
      org.opencontainers.image.version="${APP_VERSION}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/src

WORKDIR /app

COPY requirements.txt ./requirements.txt
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 10001 jobtracker \
    && useradd --uid 10001 --gid jobtracker --no-create-home jobtracker \
    && mkdir -p /tmp/job_tracker_state \
    && chown -R jobtracker:jobtracker /app /tmp/job_tracker_state

COPY pyproject.toml ./pyproject.toml
COPY src ./src

USER jobtracker

ENTRYPOINT ["python", "-m", "job_tracker"]
