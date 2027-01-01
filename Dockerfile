# syntax=docker/dockerfile:1.7
#
# velogrip-publisher: one image with the whole toolchain
#   ffmpeg · yt-dlp · whisper.cpp · Node + HyperFrames + headless Chrome · Claude Code CLI · Python pipeline
#
# Whisper models are NOT baked in: they live in the ./models volume
# (docker compose run --rm reels download-models).

ARG UBUNTU_IMAGE=ubuntu:24.04
ARG NODE_IMAGE=node:22-bookworm-slim

# ---------------------------------------------------------------- whisper.cpp
FROM ${UBUNTU_IMAGE} AS whisper
ARG WHISPER_CPP_VERSION=v1.9.6
# ON = optimise for the CPU that builds the image (build it on the VPS itself).
# Set OFF if you build on one machine and run on another.
ARG WHISPER_NATIVE=ON
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential cmake git ca-certificates libgomp1 \
 && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch "${WHISPER_CPP_VERSION}" https://github.com/ggml-org/whisper.cpp /src
WORKDIR /src
RUN cmake -B build -DCMAKE_BUILD_TYPE=Release \
      -DGGML_NATIVE="${WHISPER_NATIVE}" \
      -DBUILD_SHARED_LIBS=OFF \
      -DWHISPER_BUILD_TESTS=OFF \
      -DWHISPER_BUILD_SERVER=OFF \
 && cmake --build build -j"$(nproc)" --target whisper-cli \
 && install -m 0755 build/bin/whisper-cli /usr/local/bin/whisper-cli

# ---------------------------------------------------------------- node binary
FROM ${NODE_IMAGE} AS node

# ---------------------------------------------------------------- runtime
FROM ${UBUNTU_IMAGE}
ARG HYPERFRAMES_VERSION=0.10.40
ARG CLAUDE_CODE_VERSION=2.1.346

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH=/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    HYPERFRAMES_CACHE_DIR=/opt/hyperframes-cache \
    HYPERFRAMES_NO_TELEMETRY=1 \
    HYPERFRAMES_NO_UPDATE_CHECK=1 \
    HYPERFRAMES_SKIP_SKILLS=1 \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    VELOGRIP_VENDOR_DIR=/opt/velogrip/vendor \
    MODELS_DIR=/models \
    JOBS_DIR=/app/jobs

# ffmpeg, python, fonts, and the shared libraries chrome-headless-shell needs
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl tini unzip \
      ffmpeg libgomp1 \
      python3 python3-venv \
      fonts-dejavu-core fonts-noto-core fonts-noto-color-emoji \
      libnss3 libnspr4 libatk1.0-0t64 libatk-bridge2.0-0t64 libcups2t64 libdrm2 \
      libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libxext6 libx11-6 \
      libx11-xcb1 libxcb1 libxshmfence1 libgbm1 libpango-1.0-0 libcairo2 \
      libasound2t64 libdbus-1-3 libexpat1 libglib2.0-0t64 \
 && rm -rf /var/lib/apt/lists/*

# Node (>= 22.19, required by HyperFrames)
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && node -v && npm -v

# whisper.cpp
COPY --from=whisper /usr/local/bin/whisper-cli /usr/local/bin/whisper-cli

ARG APP_UID=1000
RUN userdel -r ubuntu 2>/dev/null || true \
 && groupadd --gid "${APP_UID}" app \
 && useradd --create-home --uid "${APP_UID}" --gid app --shell /bin/bash app

# HyperFrames + Claude Code CLI (pinned), and the pinned Chrome HyperFrames renders with
RUN npm install -g --omit=dev --no-fund --no-audit \
      "hyperframes@${HYPERFRAMES_VERSION}" \
      "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
 && npm cache clean --force \
 && hyperframes browser ensure \
 && chown -R app:app "${HYPERFRAMES_CACHE_DIR}"

# The small whisper model that tells which language each sentence is spoken in (Hebrew / Russian)
RUN mkdir -p /opt/velogrip/models \
 && curl -fsSL -o /opt/velogrip/models/ggml-base.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin \
 && echo "60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe  /opt/velogrip/models/ggml-base.bin" | sha256sum -c -

# Offline assets for compositions: GSAP + Hebrew/Latin font and Cyrillic (no CDN at render time)
COPY docker/vendor/package.json /opt/velogrip/vendor-src/package.json
RUN cd /opt/velogrip/vendor-src \
 && npm install --omit=dev --no-fund --no-audit \
 && mkdir -p "${VELOGRIP_VENDOR_DIR}/fonts" \
 && cp node_modules/gsap/dist/gsap.min.js "${VELOGRIP_VENDOR_DIR}/" \
 && cp node_modules/@fontsource/heebo/files/heebo-hebrew-*-normal.woff2 \
       node_modules/@fontsource/heebo/files/heebo-latin-*-normal.woff2 \
       node_modules/@fontsource/rubik/files/rubik-cyrillic-[89]00-normal.woff2 "${VELOGRIP_VENDOR_DIR}/fonts/" \
 && cd / && rm -rf /opt/velogrip/vendor-src /root/.npm

# Python: yt-dlp + pipeline deps
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv /opt/venv \
 && pip install --no-cache-dir -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt

# Unprivileged user (the entrypoint drops to it after fixing volume ownership).
# APP_UID = `id -u` of the VPS user, so jobs/, models/ and run/ on the host belong to them.
# (user is created earlier, before HyperFrames)

WORKDIR /app
COPY pipeline ./pipeline
COPY bot ./bot
COPY assets ./assets
COPY scripts ./scripts
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh scripts/*.sh \
 && mkdir -p /app/jobs /models && chown app:app /app/jobs /models

# Last, so a new commit only changes this tiny layer
ARG GIT_COMMIT=dev
ENV APP_VERSION=${GIT_COMMIT}

ENTRYPOINT ["tini", "--", "entrypoint.sh"]
CMD ["doctor"]
