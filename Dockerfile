# Version of the bgutil PO token provider server. Keep it equal to the bgutil-ytdlp-pot-provider
# plugin pinned in requirements.txt (CI checks that they match).
ARG BGUTIL_VERSION=2.0.2

# The provider's official image (Node.js flavour), used only as a source of files to copy below.
FROM brainicism/bgutil-ytdlp-pot-provider:${BGUTIL_VERSION}-node AS pot-provider

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    POT_PROVIDER_URL=http://127.0.0.1:4416

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libopus0 \
    && rm -rf /var/lib/apt/lists/*

# JS runtime required by yt-dlp for YouTube
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# YouTube PO token provider: an HTTP server on 127.0.0.1:4416 that docker-entrypoint.sh starts
# before the bot. It runs on Node.js (the exact binary its image was built with; the server needs
# Node >= 22 or deno, and Node uses less memory than deno, which matters on a 512 MB dyno).
COPY --from=pot-provider /usr/local/bin/node /usr/local/bin/node
COPY --from=pot-provider /app /opt/bgutil-pot

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

RUN useradd --create-home --shell /usr/sbin/nologin bot \
    && chown -R bot:bot /app
USER bot

# Runs the provider in the background, then the bot (python -m noteblock). A CMD rather than an
# ENTRYPOINT so it also runs where only the CMD is used (Heroku).
CMD ["sh", "/app/docker-entrypoint.sh"]
