# Standard Harbor Agent Environment Dockerfile
# Build context is environment/ (docker build -t clawhunt-p16811-env environment/).
# IMPORTANT: solution/ and tests/ are NEVER copied into the agent image to prevent answer leakage.
FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f

LABEL org.opencontainers.image.title="clawhunt-16811-rtb-adtech-migration"
LABEL org.opencontainers.image.licenses="Apache-2.0"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ADTECH_DB_PATH=/app/data/adtech.db \
    ADTECH_SECRET_SALT=harbor-adtech-synthetic-salt-v1

RUN groupadd --system app && useradd --system --gid app --create-home app
WORKDIR /app

COPY requirements.lock /app/environment/requirements.lock
RUN pip install --no-cache-dir -r /app/environment/requirements.lock

COPY seed_data.py /app/environment/seed_data.py
COPY workspace /app/workspace

RUN mkdir -p /app/data /logs/verifier && \
    python3 /app/environment/seed_data.py --db /app/data/adtech.db --seed 20261227 --manifest /app/data/seed_manifest.json && \
    chown -R app:app /app/data /app/workspace /logs/verifier

USER app
WORKDIR /app/workspace
EXPOSE 8000
CMD ["uvicorn", "adtech_service.app.main:app", "--host", "0.0.0.0", "--port", "8000"]
