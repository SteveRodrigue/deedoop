# deedoop: dedupe your hoard, safely.
# SC9: the base image is pinned by digest and Python packages by hash
# (requirements.lock, made with `make lock`). Dependabot proposes updates.
FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS build
WORKDIR /src
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes --prefix=/install -r requirements.lock
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY deedoop ./deedoop
RUN pip install --no-cache-dir --no-deps --prefix=/install .

# What the app needs at run time, shared by the test stage and the image.
FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS base
# ExifTool reads photo and video metadata; ffmpeg (with ffprobe) reads video and
# audio for milestone 7. `upgrade` pulls in Debian security
# fixes newer than the pinned base image (Trivy fails the build without them).
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && apt-get install -y --no-install-recommends libimage-exiftool-perl ffmpeg \
 && rm -rf /var/lib/apt/lists/*
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp

# Lint and tests on the same system as the image. `make ci` builds this
# stage; a plain `docker build .` skips it.
FROM base AS test
WORKDIR /src
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY deedoop ./deedoop
RUN pip install --no-cache-dir -e '.[dev]'
COPY tests ./tests
# The Unraid template tests read these (test stage only; the image does not get them).
COPY Dockerfile ./
COPY unraid ./unraid
COPY docs/install-unraid.md ./docs/
# The scan card's stage table links to this guide (tests/test_stage_table.py checks it and its pictures).
COPY docs/scan-stages.md ./docs/
COPY docs/images/scan-stages-dark.png docs/images/scan-slots.png ./docs/images/
# The release script and its fragments (tests/test_release.py checks them).
COPY scripts/release.py ./scripts/
COPY changelog.d ./changelog.d
# Not root, like the image, so permission tests behave as they do on Unraid.
RUN chown -R 99:100 /src
USER 99:100
RUN ruff check --no-cache . && pytest -q -p no:cacheprovider

FROM base
LABEL org.opencontainers.image.title="deedoop" \
      org.opencontainers.image.description="Duplicate finder for Unraid: dedupe your hoard, safely." \
      org.opencontainers.image.source="https://github.com/SteveRodrigue/deedoop" \
      org.opencontainers.image.licenses="Apache-2.0"
COPY --from=build /install /usr/local
# No package manager at run time: nothing can be installed into a running container.
RUN pip uninstall -y -q pip setuptools wheel 2>/dev/null; rm -rf /usr/local/lib/python3.*/ensurepip \
 && mkdir -p /config && chown 99:100 /config
# Which build this is, shown in the footer: scripts/ci.sh passes the commit and the date.
ARG DEEDOOP_COMMIT=""
ARG DEEDOOP_BUILD_DATE=""
ENV DEEDOOP_COMMIT=$DEEDOOP_COMMIT \
    DEEDOOP_BUILD_DATE=$DEEDOOP_BUILD_DATE
ENV DEEDOOP_CONFIG=/config \
    DEEDOOP_MNT=/mnt \
    DEEDOOP_PORT=8080
# Unraid's nobody:users. Override with --user if your files belong to someone else.
USER 99:100
VOLUME ["/config"]
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD ["python", "-m", "deedoop", "healthcheck"]
ENTRYPOINT ["python", "-m", "deedoop"]
