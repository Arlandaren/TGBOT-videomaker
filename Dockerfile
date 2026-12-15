# syntax=docker/dockerfile:1
FROM node:20-bookworm-slim AS node
FROM cloudflare/cloudflared:2026.9.1 AS cloudflared
FROM python:3.12-slim-trixie

ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/data/hf \
    ALIGN_PYTHON=/opt/align/bin/python

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg ca-certificates libegl1 libgl1 libgomp1 \
        libnss3 libdbus-1-3 libatk1.0-0t64 libatk-bridge2.0-0t64 libcups2t64 libdrm2 \
        libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 \
        libasound2t64 libpango-1.0-0 libcairo2 libx11-6 libxext6 libxcb1 libexpat1 \
        fonts-liberation fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 reelbot \
    && useradd --uid 10001 --gid reelbot --create-home reelbot \
    && install -d -o reelbot -g reelbot /data/work /data/storage /data/hf /data/tunnel

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=cloudflared /usr/local/bin/cloudflared /usr/local/bin/cloudflared
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm

WORKDIR /app
COPY pyproject.toml ./
RUN --mount=type=cache,target=/root/.cache/pip \
    python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > /tmp/requirements.txt \
    && pip install -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

# CPU-окружение wav2vec2 намеренно отдельно от основного Python воркера.
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m venv /opt/align \
    && /opt/align/bin/pip install --index-url https://download.pytorch.org/whl/cpu \
        torch==2.15.0 torchaudio==2.11.1 \
    && /opt/align/bin/pip install transformers==5.27.0

COPY --chown=reelbot:reelbot render/package.json render/package-lock.json render/
RUN --mount=type=cache,target=/root/.npm cd render && npm ci --no-audit --no-fund \
    && chown -R reelbot:reelbot /app/render

COPY --chown=reelbot:reelbot render/ render/
COPY alembic.ini ./
COPY alembic/ alembic/
COPY assets/ assets/
COPY src/ src/

# Remotion writes its downloaded Chromium under the application root.
RUN install -d -o reelbot -g reelbot /app/.remotion
USER reelbot
RUN node render/render.mjs --ensure-browser && node render/render.mjs --bundle

CMD ["python", "-m", "src.bot.main"]
