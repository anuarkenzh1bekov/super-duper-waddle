# One image for all Python services; the service is picked by the command in docker-compose.yml.
FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
# 7.1 with its security fixes. Debian keeps only the newest build of a version, so an exact number would soon not be found.
RUN apt-get update && apt-get install -y --no-install-recommends "ffmpeg=7:7.1.*" && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 10001 app
WORKDIR /app

# dependencies first: a change of the code does not reinstall them
COPY requirements/image.txt ./requirements.txt
RUN pip install --require-hashes -r requirements.txt

COPY packages ./packages
COPY services ./services
COPY infra/migrations ./infra/migrations
COPY evaluation ./evaluation
ENV PYTHONPATH=/app/packages/common:/app/packages/contracts:/app/packages/sports:/app/services/api:/app/services/cv-pipeline:/app/services/agent
RUN python -m compileall -q packages services
USER app
