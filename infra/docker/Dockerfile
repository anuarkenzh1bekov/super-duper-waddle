# One image for all Python services; the service is picked by the command in docker-compose.yml.
# Not verified by a build in this environment (no docker).
FROM python:3.13-slim AS base
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY pyproject.toml constraints.txt ./
COPY packages ./packages
COPY services ./services
ARG EXTRAS=all
RUN pip install -c constraints.txt ".[${EXTRAS}]"
COPY infra/migrations ./infra/migrations
USER app
