# One image for all Python services; the service is picked by the command in docker-compose.yml.
FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 10001 app
WORKDIR /app

# dependencies first: a change of the code does not reinstall them
COPY pyproject.toml constraints.txt ./
RUN python -c "import tomllib; p = tomllib.load(open('pyproject.toml', 'rb'))['project']; o = p['optional-dependencies']; print('\n'.join(p['dependencies'] + o['api'] + o['pipeline'] + o['agent']))" > /tmp/requirements.txt \
    && pip install -c constraints.txt -r /tmp/requirements.txt && rm /tmp/requirements.txt

COPY packages ./packages
COPY services ./services
COPY infra/migrations ./infra/migrations
COPY evaluation ./evaluation
ENV PYTHONPATH=/app/packages/common:/app/packages/contracts:/app/packages/sports:/app/services/api:/app/services/cv-pipeline:/app/services/agent
RUN python -m compileall -q packages services
USER app
